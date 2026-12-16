import asyncio
import logging
import os
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from dotharness.code_host import (
    ChangeRequest,
    ChangeRequestState,
    CodeHost,
    CodeHostError,
    RepositoryRef,
    ReviewState,
    UnsupportedCapabilityError,
)
from dotharness.code_host.prompts import render_prompt
from dotharness.lock import acquire_lock
from dotharness.pr_review.backend import Backend
from dotharness.pr_review.config import HarnessConfig, QuintAvailability, check_quint_availability
from dotharness.pr_review.conventions import base_ref_resolves, discover_convention_docs, load_convention_text
from dotharness.pr_review.runners import quint_review
from dotharness.pr_review.runners.common import (
    QUINT_REVIEW_MARKER,
    FatalGitError,
    IdentifiedGitFailure,
    backend_env,
    build_conventions_review_prompt,
    build_early_comment_context,
    build_file_review_section,
    build_summary_prompt,
    build_test_layer_section,
    build_traceability_review_prompt,
    check_pr_level_pass_comment_status,
    failure_summary,
    get_change_request,
    get_changed_files,
    get_pr_base_branch,
    get_pr_description,
    get_pr_head_sha,
    get_vibe_heal_context,
    git_detach_and_record,
    git_fetch_and_checkout,
    git_restore,
    has_inline_review_comments,
    has_pr_level_pass_comment,
    has_review_summary_comment,
    host_current_user,
    open_host,
    post_no_linked_ticket_comment,
    pr_from_url,
    preserve_reviewer_request,
    repo_identity_check,
    reraise_git_failure_if_clean,
    resolve_linked_tickets,
    run_pr_level_pass,
    skipped_prs_message,
)
from dotharness.pr_review.runners.common.pass_state import (
    CONVENTIONS_PASS,
    DESIGN_PASS,
    REGRET_PASS,
    TRACEABILITY_PASS,
    get_pass_flagged_locations,
    has_pass_comment,
)
from dotharness.pr_review.runners.phase_backend import build_backend, start_phase
from dotharness.pr_review.runners.regret_review import (
    RecordingBackend,
    RegretCandidate,
    build_regret_comment_body,
    build_regret_judgment_prompt,
    find_introducing_prs,
    find_regret_candidates,
    parse_regret_judgment,
    post_regret_comment,
)
from dotharness.pr_review.runners.self_review import (
    _build_diff_sections,
    _cached_file_diff,
    build_design_pass_prompt,
    run_test_layer_pass,
)

logger = logging.getLogger(__name__)

_PR_ERROR_LOG = "PR #%d: error"


class ReviewRequestedError(RuntimeError):
    """The cycle skipped at least one PR because of a git failure (exit status 1)."""


async def run(config: HarnessConfig, pr_url: str | None = None) -> None:
    with acquire_lock(config.lock_key):
        failed = await _run_locked(config, pr_url)
    if failed:
        # Raised after the lock is released; an Exception subclass (not SystemExit) so
        # `run all` records the runner as failed and carries on, like AutoApproveError.
        raise ReviewRequestedError(skipped_prs_message("review-requested", failed))


async def _run_locked(config: HarnessConfig, pr_url: str | None) -> list[int]:
    """Process the PRs; return the numbers of PRs skipped because of a git failure."""
    failed: list[int] = []
    resolution = start_phase(config, "review")
    scaffold = await open_host(config)
    host, repo, env = scaffold.host, scaffold.repo, scaffold.env
    current_user = await host_current_user(host)

    prs = await _select_prs(host, repo, current_user, pr_url)

    knowledge_dir = Path(config.harness.knowledge_dir) / "pr-review"
    extra_knowledge = _read_extra_knowledge(config)
    backend = Backend(
        resolution.backend.value,
        config.harness.backend_timeout_seconds,
        config.harness.path_prepend,
        await backend_env(config, host, env),
        identity_check=repo_identity_check(config, host, repo),
        model=resolution.model,
        target_language=config.target_language,
    )
    wdir = str(config.repo.working_dir)
    quint_gate = _QuintGate(config, host, repo, env)

    for pr in prs:
        pr_number = pr.number
        files_summary_done, pr_level_done = await _passes_done(pr, config, host, repo, current_user)
        pr_level_done, quint = await quint_gate.resolve(pr_level_done)
        if files_summary_done and pr_level_done.all_done:
            # The correctness pipeline and all (independently tracked) PR-level passes
            # already succeeded for this PR revision — nothing left to do.
            continue
        try:
            await _process_pr(
                pr,
                config,
                host,
                repo,
                knowledge_dir,
                extra_knowledge,
                backend,
                wdir,
                env,
                current_user,
                not files_summary_done,
                pr_level_done,
                quint,
            )
        except FatalGitError as exc:
            failed.append(pr_number)
            logger.error("PR #%d skipped: git failure: %s", pr_number, failure_summary(exc), exc_info=True)
            if not isinstance(exc, IdentifiedGitFailure):
                break
        except Exception:
            logger.exception(_PR_ERROR_LOG, pr_number)
    return failed


async def _get_prs(host: CodeHost, repo: RepositoryRef, login: str) -> list[ChangeRequest]:
    """Open PRs with a review requested from ``login``, sorted by number; [] when the read failed.

    One list call returns every field this runner reads (including the author the regret pass's
    ``config.regret_review.authors`` gate matches on; an authorless PR is non-matching, fail-closed).
    An unsupported capability follows the policy of ``(review_requested, ChangeRequests.list)``
    (unlisted: stop).
    """
    if not login:
        logger.warning("No login for the acting user; treating as no review-requested PRs")
        return []
    try:
        prs = await host.change_requests.list(repo, state=ChangeRequestState.OPEN, requested_reviewer=login)
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as exc:
        logger.warning("Could not list review-requested PRs for %s: %s", await host.repository.display_name(repo), exc)
        return []
    return sorted(prs, key=lambda p: p.number)


async def _has_user_approved(host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str) -> bool:
    """Whether current_user has an approving review on the PR (every review is read). A failed read counts as
    not approved."""
    try:
        reviews = await host.change_requests.reviews(repo, pr_number)
    except UnsupportedCapabilityError:
        raise
    except CodeHostError:
        return False
    return any(
        r.state is ReviewState.APPROVED and r.author is not None and r.author.login == current_user for r in reviews
    )


async def _should_skip_pr(pr: ChangeRequest, host: CodeHost, repo: RepositoryRef, current_user: str) -> bool:
    pr_number = pr.number
    if await _has_user_approved(host, repo, pr_number, current_user):
        logger.info("PR #%d already approved by self, skipping", pr_number)
        return True
    if await has_review_summary_comment(host, repo, pr_number, current_user):
        logger.info("PR #%d already has review summary comment, skipping", pr_number)
        return True
    if await has_inline_review_comments(host, repo, pr_number, current_user):
        logger.info("PR #%d has partial inline review comments, skipping", pr_number)
        return True
    return False


@dataclass(frozen=True)
class PrLevelPassesDone:
    """Whether each independently tracked PR-level pass already posted its marker for this revision."""

    design: bool
    traceability: bool
    regret: bool
    # "Marker posted, disabled, or no convention doc to review" (see _passes_done). Defaults to
    # True so a pass-less construction keeps meaning "nothing left for this pass".
    conventions: bool = True
    # "Marker posted, or Quint is inactive / unavailable this cycle". Same default reasoning as conventions.
    quint: bool = True

    @property
    def all_done(self) -> bool:
        return self.design and self.traceability and self.regret and self.conventions and self.quint


async def _select_prs(
    host: CodeHost, repo: RepositoryRef, current_user: str, pr_url: str | None
) -> list[ChangeRequest]:
    if pr_url:
        change_request = await pr_from_url(host, repo, pr_url)
        return [] if change_request is None else [change_request]
    return [p for p in await _get_prs(host, repo, current_user) if p.head_reference]


def _read_extra_knowledge(config: HarnessConfig) -> str | None:
    knowledge_file = config.harness.review_knowledge_file
    if knowledge_file and knowledge_file.exists():
        return knowledge_file.read_text(encoding="utf-8")
    return None


async def _passes_done(
    pr: ChangeRequest, config: HarnessConfig, host: CodeHost, repo: RepositoryRef, current_user: str
) -> tuple[bool, PrLevelPassesDone]:
    """Whether the files/summary pass is done, and which PR-level passes already posted their marker."""
    pr_number = pr.number
    files_summary_done = await _should_skip_pr(pr, host, repo, current_user)
    design_done = await has_pass_comment(host, repo, DESIGN_PASS, pr_number, current_user)
    traceability_done = await has_pass_comment(host, repo, TRACEABILITY_PASS, pr_number, current_user)
    # The regret pass is the only config-gated PR-level pass here (off by default);
    # when disabled, regret_done is True so the gate and the call in _process_pr are
    # both unchanged, and no extra marker check runs.
    regret_done = (
        await has_pass_comment(host, repo, REGRET_PASS, pr_number, current_user)
        if config.regret_review.enabled
        else True
    )
    # The convention pass is config-gated like regret (on by default). Disabled: True, no marker check.
    # Otherwise the marker comment is the only idempotency signal; when it is absent, a cheap
    # file-only discovery on the base branch decides whether there is anything to review at all, so a
    # PR whose repo has no convention doc counts as complete and is not requeued every cycle (R-2).
    conventions_done = (
        await _conventions_done(pr, config, host, repo, current_user) if config.convention_docs.enabled else True
    )
    # Quint is config-gated like regret: inactive means True with no marker lookup (G4). The marker comment is the
    # only "done" signal (FR-8.2); there is no state key in this runner.
    quint_done = (
        await has_pr_level_pass_comment(host, repo, QUINT_REVIEW_MARKER, pr_number, current_user)
        if config.quint.enabled
        else True
    )
    return files_summary_done, PrLevelPassesDone(
        design=design_done,
        traceability=traceability_done,
        regret=regret_done,
        conventions=conventions_done,
        quint=quint_done,
    )


@dataclass(frozen=True)
class _QuintCycle:
    """What the Quint pass needs for this cycle; built only when Quint is enabled, available and a PR needs it."""

    availability: QuintAvailability
    backend_for: quint_review.BackendFor
    variables: Mapping[str, str]


class _QuintGate:
    """Resolves, at most once per cycle and only when a PR is still missing its Quint marker, whether the pass can
    run. Unavailable (FR-2.1) is logged once and treated as done for the gate, so the PR is not checked out each
    cycle just for a skipped pass; no comment, no state. Inactive never gets here: nothing is read or built."""

    def __init__(self, config: HarnessConfig, host: CodeHost, repo: RepositoryRef, env: dict) -> None:
        self._config, self._host, self._repo, self._env = config, host, repo, env
        self._resolved = False
        self._cycle: _QuintCycle | None = None

    async def resolve(self, done: PrLevelPassesDone) -> tuple[PrLevelPassesDone, _QuintCycle | None]:
        if done.quint or not self._config.quint.enabled:
            return done, None
        if not self._resolved:
            self._resolved = True
            self._cycle = await self._build()
        if self._cycle is None:
            return replace(done, quint=True), None
        return done, self._cycle

    async def _build(self) -> _QuintCycle | None:
        config, host, repo, env = self._config, self._host, self._repo, self._env
        try:
            availability = await asyncio.to_thread(check_quint_availability, config.quint)
            if not availability.active:
                quint_review.log_skipped_unavailable(availability.reason or "quint unavailable")
                return None
            variables = await host.discussion.prompt_variables()
            credentials = await backend_env(config, host, env)
        except Exception:
            logger.exception("quint review: could not prepare the pass; skipping it this cycle")
            return None
        identity_check = repo_identity_check(config, host, repo)

        def backend_for(phase: str) -> Backend:
            return build_backend(config, phase, credentials, identity_check=identity_check)

        return _QuintCycle(availability, backend_for, variables)


async def _conventions_done(
    pr: ChangeRequest, config: HarnessConfig, host: CodeHost, repo: RepositoryRef, current_user: str
) -> bool:
    pr_number = pr.number
    if await has_pass_comment(host, repo, CONVENTIONS_PASS, pr_number, current_user):
        return True
    try:
        base_branch = await get_pr_base_branch(host, repo, pr_number)
        wdir = str(config.repo.working_dir)
        docs = await discover_convention_docs(wdir, base_branch, config.repo.extra_convention_docs)
        # discover_convention_docs returns [] for an unresolved base ref too; that is "unknown", not "no docs".
        # The pass itself fetches before discovering, so leave it pending. max_chars is validated >= 1 at
        # config load, so reduce_conventions can only empty a non-empty list for oversized docs (no requeue loop
        # from a zero cap).
        if not docs and not await base_ref_resolves(wdir, base_branch):
            logger.debug("PR #%d: base ref %s not resolvable locally; conventions pass pending", pr_number, base_branch)
            return False
    except FatalGitError:
        raise
    except Exception:
        logger.exception("PR #%d: convention doc discovery failed; leaving the conventions pass pending", pr_number)
        return False
    return not docs


async def _process_pr(
    pr: ChangeRequest,
    config: HarnessConfig,
    host: CodeHost,
    repo: RepositoryRef,
    knowledge_dir: Path,
    extra_knowledge: str | None,
    backend: Backend,
    wdir: str,
    env: dict,
    current_user: str,
    run_files_summary: bool,
    pr_level_done: PrLevelPassesDone,
    quint: _QuintCycle | None = None,
) -> None:
    pr_number = pr.number
    logger.info("PR #%d: starting", pr_number)
    original_sha = await git_detach_and_record(wdir, env)
    try:
        # The user still reviews and approves the PR themselves — this runner's job is
        # only to post automated findings, not to conclude the review on their behalf.
        # A pass here can still submit a formal review as a side effect (or race a
        # concurrent runner, e.g. review_prs's vibe_heal post, that does), which would
        # clear the current user from the PR's requested-reviewers list and hide it from
        # this and every other runner's review-requested search — restore it
        # regardless of outcome, mirroring every other "non-concluding" runner.
        async with preserve_reviewer_request(host, repo, pr_number, current_user):
            await git_fetch_and_checkout(pr.head_reference, wdir, env)
            # Gathered once and shared by all four passes below (mirrors self_review.py's
            # _gather_pr_context/_cached_file_diff) so a PR needing both the correctness
            # pipeline and a PR-level pass in the same cycle doesn't refetch PR metadata or
            # re-diff every changed file for each pass.
            ctx = await _gather_pr_context(pr, config, host, repo, wdir, env)
            await _run_isolated_passes(
                pr,
                config,
                knowledge_dir,
                extra_knowledge,
                backend,
                wdir,
                env,
                current_user,
                run_files_summary,
                pr_level_done,
                ctx,
                quint,
            )
    except FatalGitError as exc:
        await reraise_git_failure_if_clean(exc, wdir, env, original_sha)
    except Exception:
        logger.exception(_PR_ERROR_LOG, pr_number)
    finally:
        await git_restore(original_sha, pr.head_reference, wdir, env)


async def _run_isolated_passes(
    pr: ChangeRequest,
    config: HarnessConfig,
    knowledge_dir: Path,
    extra_knowledge: str | None,
    backend: Backend,
    wdir: str,
    env: dict,
    current_user: str,
    run_files_summary: bool,
    pr_level_done: PrLevelPassesDone,
    ctx: dict,
    quint: _QuintCycle | None = None,
) -> None:
    """The older passes share one try (a raise in one skips the rest of them, unchanged); the
    conventions pass has its own boundary, so it runs even after an earlier pass raised and its own
    failure never reaches the others. FatalGitError propagates from both."""
    pr_number = pr.number
    try:
        if run_files_summary:
            # Only post the summary when every file review succeeded: the summary comment
            # is what _should_skip_pr treats as "done", so posting it after a partial
            # failure would permanently suppress the retry of the failed files.
            if await _run_file_reviews(pr, config, knowledge_dir, extra_knowledge, backend, wdir, env, ctx):
                await _run_summary_review(pr, config, knowledge_dir, extra_knowledge, backend, wdir, ctx)
            else:
                logger.warning("PR #%d: file review(s) failed, skipping summary so the next run retries", pr_number)
        # Independent of the correctness pipeline by design: this pass's own fate
        # (and its own noop-if-already-posted check inside _run_design_review) is
        # decoupled from files/summary's, so neither one's retry forces the other's.
        # traceability and regret (when enabled) extend the same decoupling, each
        # with its own noop-if-already-posted check.
        await _run_design_review(
            pr,
            config,
            knowledge_dir,
            extra_knowledge,
            backend,
            wdir,
            env,
            current_user,
            pr_level_done.design,
            ctx,
        )
        await _run_traceability_review(
            pr,
            config,
            knowledge_dir,
            extra_knowledge,
            backend,
            wdir,
            env,
            current_user,
            pr_level_done.traceability,
            ctx,
        )
        if config.regret_review.enabled:
            await _run_regret_review(
                pr,
                config,
                knowledge_dir,
                extra_knowledge,
                backend,
                wdir,
                env,
                current_user,
                pr_level_done.regret,
                ctx,
            )
    except FatalGitError:
        raise
    except Exception:
        logger.exception(_PR_ERROR_LOG, pr_number)
    if config.convention_docs.enabled:
        try:
            await _run_conventions_review(
                pr, config, knowledge_dir, backend, wdir, env, current_user, pr_level_done.conventions, ctx
            )
        except FatalGitError:
            raise
        except Exception:
            logger.exception("PR #%d: conventions review error", pr_number)
    if quint is not None and not pr_level_done.quint:
        await _run_quint_pass(pr_number, config, ctx, wdir, env, current_user, quint)


async def _run_quint_pass(
    number: int, config: HarnessConfig, ctx: dict, wdir: str, env: dict, current_user: str, quint: _QuintCycle
) -> None:
    """Own error boundary: FatalGitError propagates, anything else is logged and the pass retries next cycle."""
    try:
        await _quint_call(number, config, ctx, wdir, env, current_user, quint)
    except FatalGitError:
        raise
    except Exception:
        logger.exception("PR #%d: quint review error", number)


async def _quint_call(
    number: int, config: HarnessConfig, ctx: dict, wdir: str, env: dict, current_user: str, quint: _QuintCycle
) -> None:
    """The one call into quint_review. Done-ness is the marker comment (posted by the module for a result, a skip or
    the D-15 failure); anything else leaves the PR unmarked and the pass retries next cycle. No state is written."""
    host, repo = ctx["host"], ctx["repo"]

    async def post_comment(body: str) -> None:
        await host.discussion.post_comment(repo, number, body)

    await quint_review.run_quint_pass(
        config.quint,
        quint.backend_for,
        quint_review.PassArgs(
            knowledge_dir=Path(config.harness.knowledge_dir) / "pr-review",
            pr_number=number,
            changed_files=ctx["files"],
            pr_context=f"PR #{number} quint review",
            clone_dir=wdir,
            skills_dir=cast(Path, quint.availability.skills_dir),
            java_available=quint.availability.java_available,
            path_exists=quint_review.git_path_exists(wdir, env),
            post_comment=post_comment,
            has_comment=lambda: check_pr_level_pass_comment_status(
                host, repo, QUINT_REVIEW_MARKER, number, current_user
            ),
            host_variables=quint.variables,
            pr_title=_change_request(ctx, number).title,
            base_branch=ctx["base_branch"],
        ),
        quint_review.QuintHooks(binary=quint.availability.binary),
    )


async def _gather_pr_context(
    pr: ChangeRequest, config: HarnessConfig, host: CodeHost, repo: RepositoryRef, wdir: str, env: dict
) -> dict:
    pr_number = pr.number
    vibe_heal_context = get_vibe_heal_context(config.repo.subdirs, wdir, pr.head_reference)
    pr_description = await get_pr_description(host, repo, pr_number)
    base_branch = await get_pr_base_branch(host, repo, pr_number)
    commit_sha = await get_pr_head_sha(host, repo, pr_number)
    files = await get_changed_files(base_branch, wdir, env, expected_sha=commit_sha)
    return {
        "host": host,
        "repo": repo,
        "change_request": await get_change_request(host, repo, pr_number),
        "vibe_heal_context": vibe_heal_context,
        "pr_description": pr_description,
        "base_branch": base_branch,
        "commit_sha": commit_sha,
        "files": files,
        "diff_cache": {},
    }


def _change_request(ctx: dict, pr_number: int) -> ChangeRequest:
    """The change request read when the PR context was gathered; a prompt that names it cannot be built without."""
    change_request = ctx["change_request"]
    if change_request is None:
        raise RuntimeError(f"PR #{pr_number}: the change request could not be read")  # noqa: TRY003
    return change_request


async def _run_file_reviews(
    pr: ChangeRequest,
    config: HarnessConfig,
    knowledge_dir: Path,
    extra_knowledge: str | None,
    backend: Backend,
    wdir: str,
    env: dict,
    ctx: dict,
) -> bool:
    pr_number = pr.number
    file_instructions = render_prompt(
        (knowledge_dir / "review-file.md").read_text(encoding="utf-8"), await ctx["host"].discussion.prompt_variables()
    )
    files = ctx["files"]
    commit_sha = ctx["commit_sha"]
    pr_description = ctx["pr_description"]
    vibe_heal_context = ctx["vibe_heal_context"]

    all_ok = True
    for file in files:
        diff = await _cached_file_diff(ctx, file, wdir, env)
        abs_path = os.path.join(wdir, file)
        file_section = build_file_review_section(file, diff, abs_path)
        prompt = _build_file_prompt(
            file_instructions,
            extra_knowledge,
            file_section,
            pr,
            config.repo.name,
            commit_sha,
            pr_description,
            vibe_heal_context,
        )
        try:
            result = await backend.run(prompt, cwd=wdir, context=f"PR #{pr_number} file {file}")
            if result.returncode != 0:
                logger.error("PR #%d file %s: backend exited %d", pr_number, file, result.returncode)
                all_ok = False
        except subprocess.TimeoutExpired:
            logger.exception("PR #%d file %s: backend timed out", pr_number, file)
            all_ok = False
    return all_ok


def _build_file_prompt(
    file_instructions: str,
    extra_knowledge: str | None,
    file_section: str,
    pr: ChangeRequest,
    repo_name: str,
    commit_sha: str,
    pr_description: str | None,
    vibe_heal_context: str | None,
) -> str:
    return (
        file_instructions
        + (f"\n\n## Additional Review Guide\n{extra_knowledge}" if extra_knowledge else "")
        + file_section
        + f"\n\nPR URL: {pr.url}\nPR number: {pr.number}\n"
        + f"Repo: {repo_name}\nCommit: {commit_sha}"
        + (f"\n\n{pr_description}" if pr_description else "")
        + (f"\n\n## Static Analysis\n{vibe_heal_context}" if vibe_heal_context else "")
    )


async def _run_design_review(
    pr: ChangeRequest,
    config: HarnessConfig,
    knowledge_dir: Path,
    extra_knowledge: str | None,
    backend: Backend,
    wdir: str,
    env: dict,
    current_user: str,
    design_done: bool,
    ctx: dict,
) -> bool:
    """No persisted state exists for this runner, so has_pass_comment with DESIGN_PASS (checked
    once by the caller and passed in as design_done) is the *only* idempotency signal
    (unlike self_review.py, which treats the equivalent check as defense-in-depth on top
    of its own persisted design_reviewed_prs state). If a marked comment from a previous
    attempt is already present, this is a noop: the backend isn't invoked again, and the
    pass counts as already succeeded — this is what lets the design pass's own retry
    stay decoupled from the file/summary pipeline's. A backend exit of 0 is not itself
    proof the marker comment was posted, so success is re-verified against the same check
    before returning True; a false positive here would make the design pass never retry.

    design_done only tells us the pass never fully completed; it can't tell a from-scratch
    retry apart from a retry after a crash that already posted some inline findings. That's
    why get_pass_flagged_locations (DESIGN_PASS) is fetched below on every invocation (not
    gated by design_done) and fed into the prompt — see design-review-requirements.md
    §7.1 for the partial-failure duplicate-inline-comment gap this closes.

    Orchestration itself (noop check → build prompt → run backend → re-verify marker) is
    shared with _run_traceability_review below, and with self_review.py's equivalent pair,
    via common.run_pr_level_pass; only the pieces below (instructions file, flagged-
    locations getter, prompt builder) are specific to the design pass."""
    pr_number = pr.number

    test_layer_enabled = config.test_layer_review.enabled

    async def test_layer_pre_pass() -> str | None:
        # Own backend pass right before the design prompt is built (best effort; no marker/state/
        # comment of its own: the design comment is the record that it ran).
        variables = await ctx["host"].discussion.prompt_variables()
        return await run_test_layer_pass(
            render_prompt((knowledge_dir / "review-test-layers.md").read_text(encoding="utf-8"), variables),
            extra_knowledge,
            pr_number,
            config,
            ctx,
            backend,
            wdir,
            current_user,
            env,
        )

    async def build_prompt(test_layer_summary: str | None = None) -> str:
        variables = await ctx["host"].discussion.prompt_variables()
        design_instructions = render_prompt((knowledge_dir / "review-design.md").read_text(encoding="utf-8"), variables)
        return await build_design_pass_prompt(
            design_instructions + build_test_layer_section(test_layer_enabled, test_layer_summary),
            extra_knowledge,
            pr_number,
            config,
            ctx,
            wdir,
            current_user,
            env,
        )

    return bool(
        await run_pr_level_pass(
            pr_number,
            backend,
            wdir,
            is_done=design_done,
            pre_pass=test_layer_pre_pass if test_layer_enabled else None,
            build_prompt=build_prompt,
            has_comment_fn=lambda: has_pass_comment(ctx["host"], ctx["repo"], DESIGN_PASS, pr_number, current_user),
            label="design review",
        )
    )


async def _run_traceability_review(
    pr: ChangeRequest,
    config: HarnessConfig,
    knowledge_dir: Path,
    extra_knowledge: str | None,
    backend: Backend,
    wdir: str,
    env: dict,
    current_user: str,
    traceability_done: bool,
    ctx: dict,
) -> bool:
    """Mirrors _run_design_review exactly (requirement-traceability-requirements.md §7.5):
    no persisted state exists in this runner, so has_pass_comment with TRACEABILITY_PASS (checked
    once by the caller and passed in as traceability_done) is the only idempotency signal.

    One difference from the design pass: when resolve_linked_tickets finds no ticket via
    either mechanism, the "no linked ticket found" outcome is posted directly (§7.3) — no
    backend invocation, since there's nothing for a model to judge — and that comment
    posting itself (not a marker re-check) is what determines success here. That short-
    circuit is threaded into common.run_pr_level_pass's `short_circuit` hook; a resolved
    ticket list is stashed in `resolved` for build_prompt to pick up once short_circuit
    itself declines to handle the pass (returns None, meaning "a ticket was found, proceed
    normally")."""
    pr_number = pr.number
    repo_name = config.repo.name
    comment_cache: dict = {}
    resolved: dict = {}

    async def short_circuit() -> bool | None:
        tickets = await resolve_linked_tickets(ctx["host"], ctx["repo"], _change_request(ctx, pr_number), comment_cache)
        if tickets is None:
            logger.info("PR #%d: linked ticket lookup was inconclusive (API failure) — will retry next run", pr_number)
            return False
        if not tickets:
            if await post_no_linked_ticket_comment(ctx["host"], ctx["repo"], pr_number):
                return True
            logger.error("PR #%d: failed to post 'no linked ticket found' comment", pr_number)
            return False
        resolved["tickets"] = tickets
        return None

    async def build_prompt() -> str:
        traceability_instructions = render_prompt(
            (knowledge_dir / "review-traceability.md").read_text(encoding="utf-8"),
            await ctx["host"].discussion.prompt_variables(),
        )
        diff_sections = await _build_diff_sections(ctx, wdir, env)
        prior_flagged_locations = await get_pass_flagged_locations(
            ctx["host"], ctx["repo"], TRACEABILITY_PASS, pr_number, current_user
        )
        change_request = _change_request(ctx, pr_number)
        early_comment_context = await build_early_comment_context(
            ctx["host"], ctx["repo"], pr_number, change_request.created_at, comment_cache
        )
        return build_traceability_review_prompt(
            traceability_instructions,
            extra_knowledge,
            diff_sections,
            change_request,
            pr_number,
            repo_name,
            ctx["commit_sha"],
            ctx["pr_description"],
            ctx["vibe_heal_context"],
            prior_flagged_locations,
            resolved["tickets"],
            early_comment_context,
        )

    return bool(
        await run_pr_level_pass(
            pr_number,
            backend,
            wdir,
            is_done=traceability_done,
            build_prompt=build_prompt,
            has_comment_fn=lambda: has_pass_comment(
                ctx["host"], ctx["repo"], TRACEABILITY_PASS, pr_number, current_user
            ),
            label="traceability review",
            short_circuit=short_circuit,
        )
    )


async def _run_regret_review(
    pr: ChangeRequest,
    config: HarnessConfig,
    knowledge_dir: Path,
    extra_knowledge: str | None,
    backend: Backend,
    wdir: str,
    env: dict,
    current_user: str,
    regret_done: bool,
    ctx: dict,
) -> bool:
    """No persisted state exists for this runner, so has_pass_comment with REGRET_PASS (checked
    once by the caller and passed in as regret_done) is the *only* idempotency signal
    (unlike self_review.py, which treats the equivalent check as defense-in-depth on top
    of its own persisted regret_reviewed_prs state). If a marked comment from a previous
    attempt is already present, this is a noop: the candidate pipeline and the backend
    aren't invoked again, and the pass counts as already succeeded — this is what lets
    the regret pass's own retry stay decoupled from the others.

    Unlike the other passes in this runner, the backend posts nothing here (review-
    regret.md): it replies with one verdict line per candidate, and this wrapper parses
    those lines (regret_review.parse_regret_judgment) and posts the regret comment
    itself when any verdict is YES (regret_review.build_regret_comment_body). The
    backend object is therefore wrapped in regret_review.RecordingBackend, since
    common.run_pr_level_pass — whose orchestration (noop check → build prompt → run
    backend → re-verify) is reused unchanged — keeps no copy of the reply. The
    re-verification after a post uses the plain-bool has_pass_comment (REGRET_PASS) rather
    than the tri-state check_pass_comment_status that self_review.py uses: with no
    persisted state there is nothing to protect from an inconclusive check.

    The candidate-finding pipeline (find_introducing_prs → find_regret_candidates) runs as
    run_pr_level_pass's short_circuit hook. When it comes up empty, the pass makes no
    backend call and posts nothing (regret-review-requirements.md §7.2 step 4). In this
    stateless runner that outcome counts as complete (the hook returns True, unlike
    self_review.py's equivalent, which returns False and leaves the pass unmarked in its
    persisted state): nothing is persisted here, so a later PR
    update that changes the blamed lines still gets a fresh candidate search when the PR
    is next processed, while blocking the gate on the structurally empty case — the
    common one — would leave the PR on the review-requested queue, re-running this pass's
    bounded git/host sequence, every cycle. A backend or post failure, by contrast, still
    returns False, so the PR stays queued for a retry."""
    pr_number = pr.number
    repo_name = config.repo.name
    candidates: list[RegretCandidate] = []
    reply: dict[str, str] = {}

    async def short_circuit() -> bool | None:
        budget_start = time.monotonic()
        introducing_hunks = await find_introducing_prs(
            ctx["host"], ctx["repo"], _change_request(ctx, pr_number), config, wdir, env, budget_start
        )
        found = await find_regret_candidates(
            introducing_hunks,
            config,
            wdir,
            env,
            budget_start,
            script_path=await ctx["host"].discussion.comments_script(),
        )
        if not found:
            logger.debug("PR #%d: no regret candidates — nothing to judge this run", pr_number)
            return True
        candidates.extend(found)
        return None

    async def build_prompt() -> str:
        regret_instructions = render_prompt(
            (knowledge_dir / "review-regret.md").read_text(encoding="utf-8"),
            await ctx["host"].discussion.prompt_variables(),
        )
        diff_sections = await _build_diff_sections(ctx, wdir, env)
        return build_regret_judgment_prompt(
            regret_instructions,
            extra_knowledge,
            candidates,
            diff_sections,
            _change_request(ctx, pr_number),
            pr_number,
            repo_name,
            ctx["commit_sha"],
            ctx["pr_description"],
            ctx["vibe_heal_context"],
        )

    async def has_comment_fn() -> bool:
        findings = parse_regret_judgment(reply["reply"], candidates)
        if not findings:
            logger.info("PR #%d: regret review found no confirmed regret — nothing to post", pr_number)
            return True
        if not await post_regret_comment(ctx["host"], ctx["repo"], pr_number, build_regret_comment_body(findings)):
            logger.error("PR #%d: failed to post the regret comment — will retry next run", pr_number)
            return False
        return await has_pass_comment(ctx["host"], ctx["repo"], REGRET_PASS, pr_number, current_user)

    return bool(
        await run_pr_level_pass(
            pr_number,
            cast(Backend, RecordingBackend(backend, reply)),
            wdir,
            is_done=regret_done,
            build_prompt=build_prompt,
            has_comment_fn=has_comment_fn,
            label="regret review",
            short_circuit=short_circuit,
        )
    )


async def _run_conventions_review(
    pr: ChangeRequest,
    config: HarnessConfig,
    knowledge_dir: Path,
    backend: Backend,
    wdir: str,
    env: dict,
    current_user: str,
    conventions_done: bool,
    ctx: dict,
) -> bool:
    """Convention/reuse pass. No persisted state exists for this runner, so the marker comment
    (checked once by the caller and passed in as conventions_done) is the only idempotency signal.

    Discovery runs as run_pr_level_pass's short_circuit hook: the docs are read from the PR's
    base branch (ctx["base_branch"], never the PR head) and fitted to [convention_docs].max_chars.
    When none is found the pass makes no backend call, posts no marker and counts as complete
    (returns True). Otherwise exactly one backend call runs, and success is re-verified against
    the marker comment afterwards."""
    pr_number = pr.number
    convention_text = ""

    async def short_circuit() -> bool | None:
        nonlocal convention_text
        text = await load_convention_text(
            wdir,
            ctx["base_branch"],
            config.repo.extra_convention_docs,
            config.convention_docs.max_chars,
            ctx["files"],
        )
        if text is None:
            logger.debug("PR #%d: no convention doc found — conventions review skipped", pr_number)
            return True
        convention_text = text
        return None

    async def build_prompt() -> str:
        variables = await ctx["host"].discussion.prompt_variables()
        conventions_instructions = render_prompt(
            (knowledge_dir / "review-conventions.md").read_text(encoding="utf-8"), variables
        )
        diff_sections = await _build_diff_sections(ctx, wdir, env)
        prior_flagged_locations = await get_pass_flagged_locations(
            ctx["host"], ctx["repo"], CONVENTIONS_PASS, pr_number, current_user
        )
        return build_conventions_review_prompt(
            conventions_instructions,
            convention_text,
            diff_sections,
            _change_request(ctx, pr_number),
            pr_number,
            config.repo.name,
            ctx["commit_sha"],
            ctx["pr_description"],
            ctx["vibe_heal_context"],
            prior_flagged_locations,
        )

    return bool(
        await run_pr_level_pass(
            pr_number,
            backend,
            wdir,
            is_done=conventions_done,
            build_prompt=build_prompt,
            has_comment_fn=lambda: has_pass_comment(
                ctx["host"], ctx["repo"], CONVENTIONS_PASS, pr_number, current_user
            ),
            label="conventions review",
            short_circuit=short_circuit,
        )
    )


async def _run_summary_review(
    pr: ChangeRequest,
    config: HarnessConfig,
    knowledge_dir: Path,
    extra_knowledge: str | None,
    backend: Backend,
    wdir: str,
    ctx: dict,
) -> bool:
    pr_number = pr.number
    summary_instructions = render_prompt(
        (knowledge_dir / "review-summary.md").read_text(encoding="utf-8"),
        await ctx["host"].discussion.prompt_variables(),
    )
    summary_prompt = build_summary_prompt(
        summary_instructions,
        extra_knowledge,
        pr.url,
        pr_number,
        config.repo.name,
        ctx["files"],
        ctx["pr_description"],
        ctx["vibe_heal_context"],
    )
    try:
        result = await backend.run(summary_prompt, cwd=wdir, context=f"PR #{pr_number} summary")
        if result.returncode != 0:
            logger.error("PR #%d: summary backend exited %d", pr_number, result.returncode)
            return False
    except subprocess.TimeoutExpired:
        logger.exception("PR #%d: summary backend timed out", pr_number)
        return False
    else:
        return True
