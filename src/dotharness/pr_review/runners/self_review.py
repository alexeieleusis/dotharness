import asyncio
import logging
import os
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from dotharness.code_host import (
    ChangeRequest,
    ChangeRequestState,
    CodeHost,
    CodeHostError,
    RepositoryRef,
    UnsupportedCapabilityError,
)
from dotharness.code_host.prompts import render_prompt
from dotharness.lock import acquire_lock
from dotharness.pr_review import state
from dotharness.pr_review.backend import Backend
from dotharness.pr_review.config import HarnessConfig, QuintAvailability, check_quint_availability
from dotharness.pr_review.conventions import discover_convention_docs, load_convention_text
from dotharness.pr_review.runners import quint_review
from dotharness.pr_review.runners.common import (
    QUINT_REVIEW_MARKER,
    TEST_LAYER_FAILED,
    FatalGitError,
    LinkedTicket,
    build_conventions_review_prompt,
    build_design_review_prompt,
    build_early_comment_context,
    build_file_review_section,
    build_summary_prompt,
    build_test_layer_section,
    build_traceability_review_prompt,
    check_pr_level_pass_comment_status,
    check_review_summary_comment_status,
    get_change_request,
    get_changed_files,
    get_file_diff,
    get_pr_base_branch,
    get_pr_description,
    get_pr_head_sha,
    get_vibe_heal_context,
    git_clean_working_dir,
    git_detach_and_record,
    git_fetch_and_checkout,
    git_restore,
    has_test_and_non_test_files,
    host_current_user,
    open_host,
    parse_test_layer_reply,
    post_no_linked_ticket_comment,
    preserve_reviewer_request,
    repo_identity_check,
    resolve_linked_tickets,
    run_pr_level_pass,
)
from dotharness.pr_review.runners.common.pass_state import (
    CONVENTIONS_PASS,
    DESIGN_PASS,
    REGRET_PASS,
    TRACEABILITY_PASS,
    check_pass_comment_status,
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
    is_complete_judgment_response,
    parse_regret_judgment,
    post_regret_comment,
)

logger = logging.getLogger(__name__)


async def run(config: HarnessConfig) -> None:
    with acquire_lock(config.lock_key):
        await _run_locked(config)


def _get_extra_knowledge(config) -> str | None:
    if config.harness.review_knowledge_file and config.harness.review_knowledge_file.exists():
        return config.harness.review_knowledge_file.read_text(encoding="utf-8")
    return None


async def _agent_credentials(host: CodeHost, env: dict) -> dict[str, str]:
    names = await host.session.agent_environment_names()
    credentials = {name: env[name] for name in names if env.get(name)}
    if names and not credentials:
        raise RuntimeError("the host credential is not set in the subprocess environment")  # noqa: TRY003
    return credentials


async def _build_backend(config, host: CodeHost, repo: RepositoryRef, env: dict) -> Backend:
    credentials = await _agent_credentials(host, env)
    resolution = config.harness.resolve("self_review")
    return Backend(
        resolution.backend.value,
        config.harness.backend_timeout_seconds,
        config.harness.path_prepend,
        {**config.harness.env, **credentials},
        identity_check=repo_identity_check(config, host, repo),
        model=resolution.model,
        target_language=config.target_language,
    )


async def _should_skip_pr(
    number: int, host: CodeHost, repo: RepositoryRef, current_user: str, reviewed: set
) -> bool | None:
    """Returns True to skip (confirmed done), False to process, or None if the comment
    check was inconclusive (API failure) and the caller should defer judgment."""
    if number in reviewed:
        return True
    return await check_review_summary_comment_status(host, repo, number, current_user)


async def _conventions_outstanding(
    number: int, config: HarnessConfig, host: CodeHost, repo: RepositoryRef, current_user: str
) -> bool:
    """Cheap, checkout-free probe, so a repo with no convention doc does not keep every PR "outstanding"
    for the convention pass. An existing marker stays outstanding (the pass records it without a backend
    call); otherwise the base branch decides. A discovery failure leaves the pass pending."""
    if await has_pass_comment(host, repo, CONVENTIONS_PASS, number, current_user):
        return True
    try:
        base_branch = await get_pr_base_branch(host, repo, number)
        docs = await discover_convention_docs(
            str(config.repo.working_dir), base_branch, config.repo.extra_convention_docs
        )
    except FatalGitError:
        raise
    except Exception:
        logger.exception("PR #%d: convention doc discovery failed; leaving the conventions pass pending", number)
        return True
    return bool(docs)


async def _gather_pr_context(
    pr: ChangeRequest, number: int, config, host: CodeHost, repo: RepositoryRef, wdir: str, env: dict
) -> dict:
    try:
        await git_fetch_and_checkout(pr.head_reference, wdir, env)
    except FatalGitError:
        await git_clean_working_dir(wdir, env)
        raise
    vibe_heal_context = get_vibe_heal_context(config.repo.subdirs, wdir, pr.head_reference)
    pr_description = await get_pr_description(host, repo, number)
    base_branch = await get_pr_base_branch(host, repo, number)
    commit_sha = await get_pr_head_sha(host, repo, number)
    files = await get_changed_files(base_branch, wdir, env, expected_sha=commit_sha)
    return {
        "host": host,
        "repo": repo,
        "change_request": await get_change_request(host, repo, number),
        "vibe_heal_context": vibe_heal_context,
        "pr_description": pr_description,
        "base_branch": base_branch,
        "commit_sha": commit_sha,
        "files": files,
        "diff_cache": {},
    }


def _change_request(ctx: dict, number: int) -> ChangeRequest:
    """The change request read when the PR context was gathered; a prompt that names it cannot be built without."""
    change_request = ctx["change_request"]
    if change_request is None:
        raise RuntimeError(f"PR #{number}: the change request could not be read")  # noqa: TRY003
    return change_request


async def _cached_file_diff(ctx: dict, file: str, wdir: str, env: dict) -> str:
    """The file+summary pass and the design pass both need every changed file's diff;
    caching on ctx means a PR processed by both in the same cycle only runs `git diff`
    once per file instead of twice. Shared with review_requested.py, whose passes use
    the identical ctx shape."""
    if file not in ctx["diff_cache"]:
        ctx["diff_cache"][file] = await get_file_diff(file, ctx["base_branch"], wdir, env)
    return ctx["diff_cache"][file]


async def _build_diff_sections(ctx: dict, wdir: str, env: dict) -> str:
    """Per-file diff sections for every changed file, shared by the PR-level pass
    prompts. Also imported by review_requested.py, whose passes build the same
    sections, so a change here never has to be made twice."""
    return "".join([
        build_file_review_section(file, await _cached_file_diff(ctx, file, wdir, env), os.path.join(wdir, file))
        for file in ctx["files"]
    ])


def _build_file_review_prompt(
    file: str,
    diff: str,
    abs_path: str,
    file_instructions: str,
    extra_knowledge: str | None,
    pr: ChangeRequest,
    number: int,
    config,
    commit_sha: str,
    pr_description: str | None,
    vibe_heal_context: str | None,
) -> str:
    file_section = build_file_review_section(file, diff, abs_path)
    return (
        file_instructions
        + (f"\n\n## Additional Review Guide\n{extra_knowledge}" if extra_knowledge else "")
        + file_section
        + f"\n\nPR URL: {pr.url}\nPR number: {number}\n"
        + f"Repo: {config.repo.name}\nCommit: {commit_sha}"
        + (f"\n\n{pr_description}" if pr_description else "")
        + (f"\n\n## Static Analysis\n{vibe_heal_context}" if vibe_heal_context else "")
    )


async def _review_file(
    prompt: str,
    backend: Backend,
    wdir: str,
    number: int,
    file: str,
) -> bool:
    try:
        result = await backend.run(prompt, cwd=wdir, context=f"PR #{number} file {file}")
        if result.returncode != 0:
            logger.error("PR #%d file %s: backend exited %d", number, file, result.returncode)
            return True
    except subprocess.TimeoutExpired:
        logger.exception("PR #%d file %s: backend timed out", number, file)
        return True
    return False


async def _review_files(
    ctx: dict,
    wdir: str,
    env: dict,
    backend: Backend,
    file_instructions: str,
    extra_knowledge: str | None,
    pr: ChangeRequest,
    number: int,
    config,
    partial_files: set[str],
    repo_slug: str,
) -> tuple[bool, set[str]]:
    files = ctx["files"]
    commit_sha = ctx["commit_sha"]
    pr_description = ctx["pr_description"]
    vibe_heal_context = ctx["vibe_heal_context"]
    any_failure = False
    for file in files:
        if file in partial_files:
            logger.info("PR #%d: file %s already reviewed in a prior run — skipping", number, file)
            continue
        diff = await _cached_file_diff(ctx, file, wdir, env)
        abs_path = os.path.join(wdir, file)
        prompt = _build_file_review_prompt(
            file,
            diff,
            abs_path,
            file_instructions,
            extra_knowledge,
            pr,
            number,
            config,
            commit_sha,
            pr_description,
            vibe_heal_context,
        )
        if await _review_file(prompt, backend, wdir, number, file):
            any_failure = True
        else:
            partial_files.add(file)
            state.set_partial_reviewed_files(repo_slug, number, list(partial_files))
    return any_failure, partial_files


async def run_test_layer_pass(
    test_layer_instructions: str,
    extra_knowledge: str | None,
    number: int,
    config,
    ctx: dict,
    backend: Backend,
    wdir: str,
    current_user: str,
    env: dict,
) -> str | None:
    """Own backend pass, run right before the design backend call inside the design review step
    (shared by self_review.py and review_requested.py). It has no marker, state or PR-level comment
    of its own: its inline findings carry the design marker and its reply (the summary text, or
    NONE) is captured and handed to the design prompt, whose single '# Design Review' comment is the
    record that the pass executed. Best effort: no backend call when the changed files lack a test
    file or a non-test file, and a backend failure is logged and yields TEST_LAYER_FAILED so the design pass
    still runs, told via TEST_LAYER_FAILED that the pass could not run (not that it found nothing)."""
    if not has_test_and_non_test_files(ctx["files"]):
        logger.info("PR #%d: test layer review skipped — changed files lack a test file or a non-test file", number)
        return None
    prompt = await build_design_pass_prompt(
        test_layer_instructions, extra_knowledge, number, config, ctx, wdir, current_user, env
    )
    reply: dict[str, str] = {}
    try:
        result = await cast(Backend, RecordingBackend(backend, reply)).run(
            prompt, cwd=wdir, context=f"PR #{number} test layer review"
        )
    except subprocess.TimeoutExpired:
        logger.exception("PR #%d: test layer review backend timed out — continuing without it", number)
        return TEST_LAYER_FAILED
    if result.returncode != 0:
        logger.error("PR #%d: test layer review backend exited %d — continuing without it", number, result.returncode)
        return TEST_LAYER_FAILED
    return parse_test_layer_reply(reply.get("reply", ""))


async def build_design_pass_prompt(
    instructions: str,
    extra_knowledge: str | None,
    number: int,
    config,
    ctx: dict,
    wdir: str,
    current_user: str,
    env: dict,
) -> str:
    """Shared diff-section + prompt assembly for the design pass and the test-layer pass
    (self_review.py and review_requested.py): same diff, metadata and already-flagged
    locations, different instructions. Pure: no backend call."""
    diff_sections = await _build_diff_sections(ctx, wdir, env)
    prior_flagged_locations = await get_pass_flagged_locations(
        ctx["host"], ctx["repo"], DESIGN_PASS, number, current_user
    )
    return build_design_review_prompt(
        instructions,
        extra_knowledge,
        diff_sections,
        _change_request(ctx, number),
        number,
        config.repo.name,
        ctx["commit_sha"],
        ctx["pr_description"],
        ctx["vibe_heal_context"],
        prior_flagged_locations,
    )


async def _run_design_review(
    design_instructions: str,
    test_layer_instructions: str,
    extra_knowledge: str | None,
    number: int,
    config,
    ctx: dict,
    backend: Backend,
    wdir: str,
    current_user: str,
    env: dict,
) -> None:
    """Tracked independently of reviewed_prs/partial_reviews (state.design_reviewed_prs)
    so this pass's own retry never forces, or is forced by, the per-file review's
    retry-from-scratch behavior. The upfront comment check is an optimization to skip a
    redundant backend run; the comment check after the backend run is the one that
    actually gates state.add_design_reviewed_pr, since a returncode of 0 only means the
    backend exited cleanly, not that it actually posted — review_requested.py, which has
    no persisted state at all, relies on the equivalent check as its *only* signal.

    Orchestration itself (noop check → build prompt → run backend → re-verify marker) is
    shared with _run_traceability_review below, and with review_requested.py's equivalent
    pair, via common.run_pr_level_pass; this wrapper only adds the persisted-state
    mutation run_pr_level_pass has no reason to know about.

    When test_layer_instructions is non-empty, run_test_layer_pass runs as run_pr_level_pass's
    explicit `pre_pass` step just before the design prompt is built (only when the design pass
    itself runs: it has no separate completion record) and its summary is injected into the
    design prompt."""
    is_done = await has_pass_comment(ctx["host"], ctx["repo"], DESIGN_PASS, number, current_user)
    result = await run_pr_level_pass(
        number,
        backend,
        wdir,
        is_done=is_done,
        # test_layer_instructions is empty when [test_layer_review] is disabled: no pass, prompt unchanged.
        pre_pass=(
            (
                lambda: run_test_layer_pass(
                    test_layer_instructions, extra_knowledge, number, config, ctx, backend, wdir, current_user, env
                )
            )
            if test_layer_instructions
            else None
        ),
        build_prompt=lambda summary=None: build_design_pass_prompt(
            design_instructions + build_test_layer_section(bool(test_layer_instructions), summary),
            extra_knowledge,
            number,
            config,
            ctx,
            wdir,
            current_user,
            env,
        ),
        has_comment_fn=lambda: check_pass_comment_status(ctx["host"], ctx["repo"], DESIGN_PASS, number, current_user),
        label="design review",
    )
    if result:
        state.add_design_reviewed_pr(config.repo_slug, number)


async def _run_conventions_review(
    conventions_instructions: str,
    number: int,
    config,
    ctx: dict,
    backend: Backend,
    wdir: str,
    current_user: str,
    env: dict,
) -> None:
    """Tracked independently of every other pass (state.conventions_reviewed_prs), mirroring
    _run_design_review. The convention docs are read from the PR's base branch (never the PR
    head) by common.load_convention_text, then fitted to [convention_docs].max_chars.

    When no doc is found the pass makes no backend call, posts nothing and does not record the PR
    (the next cycle re-checks, which is file-only and cheap, so a doc added later is picked up);
    that is not a failure and logs at debug level only. An existing marker comment records the
    pass as done without a backend call. Otherwise exactly one backend call runs, and the PR is
    recorded only when the marker comment is confirmed afterwards."""
    is_done = await has_pass_comment(ctx["host"], ctx["repo"], CONVENTIONS_PASS, number, current_user)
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
            logger.debug("PR #%d: no convention doc found — conventions review skipped this run", number)
            return False
        convention_text = text
        return None

    async def build_prompt() -> str:
        diff_sections = await _build_diff_sections(ctx, wdir, env)
        prior_flagged_locations = await get_pass_flagged_locations(
            ctx["host"], ctx["repo"], CONVENTIONS_PASS, number, current_user
        )
        return build_conventions_review_prompt(
            conventions_instructions,
            convention_text,
            diff_sections,
            _change_request(ctx, number),
            number,
            config.repo.name,
            ctx["commit_sha"],
            ctx["pr_description"],
            ctx["vibe_heal_context"],
            prior_flagged_locations,
        )

    result = await run_pr_level_pass(
        number,
        backend,
        wdir,
        is_done=is_done,
        build_prompt=build_prompt,
        has_comment_fn=lambda: check_pass_comment_status(
            ctx["host"], ctx["repo"], CONVENTIONS_PASS, number, current_user
        ),
        label="conventions review",
        short_circuit=short_circuit,
    )
    if result:
        state.add_conventions_reviewed_pr(config.repo_slug, number)


@dataclass(frozen=True)
class _QuintCycle:
    """What the Quint pass needs for this cycle; built only when Quint is enabled and available."""

    availability: QuintAvailability
    backend_for: quint_review.BackendFor
    variables: Mapping[str, str]


async def _run_quint_pass(
    number: int, config: HarnessConfig, ctx: dict, wdir: str, current_user: str, env: dict, quint: _QuintCycle | None
) -> None:
    """The one call into quint_review; a no-op when ``quint`` is None (not requested for this PR). The PR is marked
    (state.quint_reviewed_prs) only when the pass reports it finished: a result, a skip or the D-15 failure comment
    is posted. Everything else retries next cycle. Own error handling: an exception here never reaches other passes."""
    if quint is None:
        return
    try:
        await _quint_call(number, config, ctx, wdir, current_user, env, quint)
    except Exception:
        logger.exception("PR #%d: quint review error", number)


async def _quint_call(
    number: int, config: HarnessConfig, ctx: dict, wdir: str, current_user: str, env: dict, quint: _QuintCycle
) -> None:
    host, repo = ctx["host"], ctx["repo"]

    async def post_comment(body: str) -> None:
        await host.discussion.post_comment(repo, number, body)

    result = await quint_review.run_quint_pass(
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
    if result.marked:
        state.add_quint_reviewed_pr(config.repo_slug, number)


async def _build_traceability_prompt(
    traceability_instructions: str,
    extra_knowledge: str | None,
    number: int,
    config,
    ctx: dict,
    wdir: str,
    current_user: str,
    env: dict,
    tickets: list[LinkedTicket],
    comment_cache: dict,
) -> str:
    diff_sections = await _build_diff_sections(ctx, wdir, env)
    prior_flagged_locations = await get_pass_flagged_locations(
        ctx["host"], ctx["repo"], TRACEABILITY_PASS, number, current_user
    )
    change_request = _change_request(ctx, number)
    early_comment_context = await build_early_comment_context(
        ctx["host"], ctx["repo"], number, change_request.created_at, comment_cache
    )
    return build_traceability_review_prompt(
        traceability_instructions,
        extra_knowledge,
        diff_sections,
        change_request,
        number,
        config.repo.name,
        ctx["commit_sha"],
        ctx["pr_description"],
        ctx["vibe_heal_context"],
        prior_flagged_locations,
        tickets,
        early_comment_context,
    )


async def _run_traceability_review(
    traceability_instructions: str,
    extra_knowledge: str | None,
    number: int,
    config,
    ctx: dict,
    backend: Backend,
    wdir: str,
    current_user: str,
    env: dict,
) -> None:
    """Tracked independently of reviewed_prs/partial_reviews/design_reviewed_prs
    (state.traceability_reviewed_prs), mirroring _run_design_review exactly
    (requirement-traceability-requirements.md §7.4). If no linked ticket can be resolved,
    the "no ticket" outcome is posted directly (no backend invocation — there's nothing
    for a model to judge) and is terminal (§7.3/§11.1): it is never retried, even if a
    ticket link is added to the PR later.

    That short-circuit is threaded into common.run_pr_level_pass's `short_circuit` hook;
    a resolved ticket list is stashed in `resolved` for build_prompt to pick up once
    short_circuit itself declines to handle the pass (returns None, meaning "a ticket was
    found, proceed normally")."""
    is_done = await has_pass_comment(ctx["host"], ctx["repo"], TRACEABILITY_PASS, number, current_user)
    comment_cache: dict = {}
    resolved: dict = {}

    async def short_circuit() -> bool | None:
        tickets = await resolve_linked_tickets(ctx["host"], ctx["repo"], _change_request(ctx, number), comment_cache)
        if tickets is None:
            logger.info("PR #%d: linked ticket lookup was inconclusive (API failure) — will retry next run", number)
            return False
        if not tickets:
            if await post_no_linked_ticket_comment(ctx["host"], ctx["repo"], number):
                return True
            logger.error("PR #%d: failed to post 'no linked ticket found' comment — will retry next run", number)
            return False
        resolved["tickets"] = tickets
        return None

    result = await run_pr_level_pass(
        number,
        backend,
        wdir,
        is_done=is_done,
        build_prompt=lambda: _build_traceability_prompt(
            traceability_instructions,
            extra_knowledge,
            number,
            config,
            ctx,
            wdir,
            current_user,
            env,
            resolved["tickets"],
            comment_cache,
        ),
        has_comment_fn=lambda: check_pass_comment_status(
            ctx["host"], ctx["repo"], TRACEABILITY_PASS, number, current_user
        ),
        label="traceability review",
        short_circuit=short_circuit,
    )
    if result:
        state.add_traceability_reviewed_pr(config.repo_slug, number)


async def _run_regret_review(
    regret_instructions: str,
    extra_knowledge: str | None,
    number: int,
    config,
    ctx: dict,
    backend: Backend,
    wdir: str,
    current_user: str,
    env: dict,
) -> None:
    """Tracked independently of reviewed_prs/partial_reviews/design_reviewed_prs/
    traceability_reviewed_prs (state.regret_reviewed_prs), mirroring _run_design_review
    (regret-review-requirements.md §7.3): this pass's own retry never forces, or is
    forced by, any other pass's retry. The upfront comment check is an optimization to
    skip a redundant run; on a rerun, a PR that already carries a regret comment makes
    zero git or host calls for this pass beyond that check itself.

    Unlike the other passes, the backend posts nothing here (review-regret.md): it
    replies with one verdict line per candidate, and this wrapper parses those lines
    (regret_review.parse_regret_judgment) and posts the regret comment itself when any
    verdict is YES (regret_review.build_regret_comment_body). The backend object is
    therefore wrapped in a reply recorder, since common.run_pr_level_pass — whose
    orchestration (noop check → build prompt → run backend → re-verify) is reused
    unchanged — keeps no copy of the reply. A run whose verdict lines confirm no regret
    at all still counts as complete: there is nothing to post, and the PR is marked
    done like any other success. A reply that does not carry a complete set of verdict
    lines (garbage, truncated, or prose with no CANDIDATE lines) is not a confirmed
    outcome: has_comment_fn returns None for it, run_pr_level_pass treats that as
    inconclusive, and the PR is left unmarked so the next cycle re-judges it instead of
    persisting a permanent "no regret" from an unconfirmed reply.

    When the candidate-finding pipeline (find_introducing_prs →
    find_regret_candidates) comes up empty, the pass makes no backend call and posts
    nothing (regret-review-requirements.md §7.2 step 4). Unlike traceability's
    "no linked ticket" outcome, that skip is not terminal: the PR is not marked
    regret-reviewed, so a later PR update that changes the blamed lines gets a fresh
    candidate search on the next run."""
    is_done = await has_pass_comment(ctx["host"], ctx["repo"], REGRET_PASS, number, current_user)
    candidates: list[RegretCandidate] = []
    reply: dict[str, str] = {}

    async def short_circuit() -> bool | None:
        budget_start = time.monotonic()
        introducing_hunks = await find_introducing_prs(
            ctx["host"], ctx["repo"], _change_request(ctx, number), config, wdir, env, budget_start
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
            logger.debug("PR #%d: no regret candidates — nothing to judge this run", number)
            return False
        candidates.extend(found)
        return None

    async def build_prompt() -> str:
        diff_sections = await _build_diff_sections(ctx, wdir, env)
        return build_regret_judgment_prompt(
            regret_instructions,
            extra_knowledge,
            candidates,
            diff_sections,
            _change_request(ctx, number),
            number,
            config.repo.name,
            ctx["commit_sha"],
            ctx["pr_description"],
            ctx["vibe_heal_context"],
        )

    async def has_comment_fn() -> bool | None:
        if not is_complete_judgment_response(reply["reply"], candidates):
            logger.warning(
                "PR #%d: regret review reply was not a complete judgment — no parseable verdict "
                "line for every candidate, so nothing was actually confirmed. Treating as "
                "inconclusive (will retry next cycle) rather than a confirmed miss.",
                number,
            )
            return None
        findings = parse_regret_judgment(reply["reply"], candidates)
        if not findings:
            logger.info("PR #%d: regret review found no confirmed regret — nothing to post", number)
            return True
        if not await post_regret_comment(ctx["host"], ctx["repo"], number, build_regret_comment_body(findings)):
            logger.error("PR #%d: failed to post the regret comment — will retry next run", number)
            return False
        return await check_pass_comment_status(ctx["host"], ctx["repo"], REGRET_PASS, number, current_user)

    result = await run_pr_level_pass(
        number,
        cast(Backend, RecordingBackend(backend, reply)),
        wdir,
        is_done=is_done,
        build_prompt=build_prompt,
        has_comment_fn=has_comment_fn,
        label="regret review",
        short_circuit=short_circuit,
    )
    if result:
        state.add_regret_reviewed_pr(config.repo_slug, number)


async def _run_summary(
    cycle: "_CycleContext",
    pr: ChangeRequest,
    number: int,
    files: list[str],
    pr_description: str | None,
    vibe_heal_context: str | None,
) -> bool:
    config = cycle.config
    backend = cycle.backend
    wdir = cycle.wdir
    summary_prompt = build_summary_prompt(
        cycle.summary_instructions,
        cycle.extra_knowledge,
        pr.url,
        number,
        config.repo.name,
        files,
        pr_description,
        vibe_heal_context,
    )
    try:
        result = await backend.run(summary_prompt, cwd=wdir, context=f"PR #{number} summary")
        if result.returncode != 0:
            logger.error("PR #%d: summary backend exited %d", number, result.returncode)
            return True
    except subprocess.TimeoutExpired:
        logger.exception("PR #%d: summary backend timed out", number)
        return True
    comment_status = await check_review_summary_comment_status(cycle.host, cycle.repo, number, cycle.current_user)
    if comment_status is None:
        logger.warning(
            "PR #%d: could not confirm summary comment status (comment check failed) — "
            "treating as unconfirmed rather than assuming it's missing",
            number,
        )
        return True
    if not comment_status:
        logger.error(
            "PR #%d: summary backend exited 0 but no summary comment found on GitHub — treating as failure",
            number,
        )
        return True
    logger.info("PR #%d: summary comment confirmed", number)
    return False


@dataclass
class _CycleContext:
    """Fields that stay constant across every PR processed in a single `_run_locked` pass."""

    config: HarnessConfig
    wdir: str
    env: dict
    backend: Backend
    file_instructions: str
    summary_instructions: str
    design_instructions: str
    test_layer_instructions: str
    traceability_instructions: str
    regret_instructions: str
    conventions_instructions: str
    extra_knowledge: str | None
    reviewed: set
    original_sha: str
    current_user: str
    host: CodeHost
    repo: RepositoryRef
    quint: _QuintCycle | None = None


@dataclass
class _PassFlags:
    """Which review passes to run for a single PR this cycle."""

    files_summary: bool
    design: bool
    traceability: bool
    regret: bool
    conventions: bool
    quint: bool = False


def _record_reviewed(config: HarnessConfig, reviewed: set[int], number: int) -> None:
    """Mark PR ``number`` fully reviewed: add it to ``reviewed`` and persist, dropping its partial-review progress."""
    reviewed.add(number)
    sr_state = state.read_self_review_state(config.repo_slug)
    sr_state["partial_reviews"].pop(str(number), None)
    state.write_self_review_state(config.repo_slug, list(reviewed), sr_state["partial_reviews"])


async def _process_single_pr(
    pr: ChangeRequest,
    number: int,
    cycle: _CycleContext,
    partial_files: set[str],
    flags: _PassFlags,
) -> None:
    config = cycle.config
    wdir = cycle.wdir
    env = cycle.env
    backend = cycle.backend
    extra_knowledge = cycle.extra_knowledge
    reviewed = cycle.reviewed
    current_user = cycle.current_user
    try:
        # A PR can be assigned to the user (not just authored by them — see
        # _list_my_prs), in which case GitHub *does* allow the assignor to also
        # request their review, unlike the author-can't-review-own-PR case this
        # runner otherwise relies on. Guard the same way as every other
        # "non-concluding" runner: a review submitted here as a side effect (or by a
        # concurrent runner racing this PR) shouldn't silently drop the user from the
        # requested-reviewers list.
        async with preserve_reviewer_request(cycle.host, cycle.repo, number, current_user):
            ctx = await _gather_pr_context(pr, number, config, cycle.host, cycle.repo, wdir, env)
            if flags.files_summary:
                file_failure, partial_files = await _review_files(
                    ctx,
                    wdir,
                    env,
                    backend,
                    cycle.file_instructions,
                    extra_knowledge,
                    pr,
                    number,
                    config,
                    partial_files,
                    config.repo_slug,
                )
                summary_failure = await _run_summary(
                    cycle,
                    pr,
                    number,
                    ctx["files"],
                    ctx["pr_description"],
                    ctx["vibe_heal_context"],
                )
                if not file_failure and not summary_failure:
                    _record_reviewed(config, reviewed, number)
                elif not file_failure:
                    state.set_partial_reviewed_files(config.repo_slug, number, list(partial_files))
            if flags.design:
                await _run_design_review(
                    cycle.design_instructions,
                    cycle.test_layer_instructions,
                    extra_knowledge,
                    number,
                    config,
                    ctx,
                    backend,
                    wdir,
                    current_user,
                    env,
                )
            if flags.traceability:
                await _run_traceability_review(
                    cycle.traceability_instructions,
                    extra_knowledge,
                    number,
                    config,
                    ctx,
                    backend,
                    wdir,
                    current_user,
                    env,
                )
            if flags.regret:
                await _run_regret_review(
                    cycle.regret_instructions,
                    extra_knowledge,
                    number,
                    config,
                    ctx,
                    backend,
                    wdir,
                    current_user,
                    env,
                )
            if flags.conventions:
                # Own error handling: an exception here is logged and never reaches the other passes.
                try:
                    await _run_conventions_review(
                        cycle.conventions_instructions, number, config, ctx, backend, wdir, current_user, env
                    )
                except Exception:
                    logger.exception("PR #%d: conventions review error", number)
            await _run_quint_pass(number, config, ctx, wdir, current_user, env, cycle.quint if flags.quint else None)
    except Exception:
        logger.exception("PR #%d: error", number)
    finally:
        await git_restore(cycle.original_sha, pr.head_reference, wdir, env)


def _render_optional_prompt(path: Path, variables: Mapping[str, str], enabled: bool) -> str:
    """Render the prompt at ``path`` when ``enabled``; otherwise an empty string."""
    return render_prompt(path.read_text(encoding="utf-8"), variables) if enabled else ""


async def _resolve_files_summary(
    number: int,
    config: HarnessConfig,
    host: CodeHost,
    repo: RepositoryRef,
    current_user: str,
    reviewed: set[int],
) -> bool:
    """Decide whether the file/summary passes run for PR ``number``.

    Records already-reviewed PRs in ``reviewed`` and persisted state as a side effect.
    """
    skip = await _should_skip_pr(number, host, repo, current_user, reviewed)
    if skip is None:
        logger.warning(
            "PR #%d: could not confirm review status (comment check failed) — "
            "skipping file/summary review this cycle without marking reviewed",
            number,
        )
    elif skip and number not in reviewed:
        _record_reviewed(config, reviewed, number)
    return skip is False


async def _quint_cycle(
    config: HarnessConfig,
    host: CodeHost,
    repo: RepositoryRef,
    env: dict,
    variables: Mapping[str, str],
    outstanding: set[int],
) -> _QuintCycle | None:
    """None when Quint is disabled, nothing is outstanding, or it is unavailable (logged once, no state change:
    FR-2.1). Disabled touches nothing: no availability check, no submodule sync, no credential read."""
    if not config.quint.enabled or not outstanding:
        return None
    availability = await asyncio.to_thread(check_quint_availability, config.quint)
    if not availability.active:
        quint_review.log_skipped_unavailable(availability.reason or "quint unavailable")
        return None
    credentials = await _agent_credentials(host, env)
    identity_check = repo_identity_check(config, host, repo)

    def backend_for(phase: str) -> Backend:
        return build_backend(config, phase, {**config.harness.env, **credentials}, identity_check=identity_check)

    return _QuintCycle(availability, backend_for, variables)


async def _run_locked(config: HarnessConfig) -> None:
    start_phase(config, "self_review")
    scaffold = await open_host(config)
    host, repo, env = scaffold.host, scaffold.repo, scaffold.env
    current_user = await host_current_user(host)

    prs = await _list_my_prs(host, repo, current_user)
    if prs is None:
        logger.warning("Failed to fetch open PRs; skipping this cycle without touching self_review state")
        return
    pruned_state = state.prune_self_review_state(config.repo_slug, {p.number for p in prs})
    reviewed = set(pruned_state["reviewed_prs"])
    design_reviewed = set(pruned_state["design_reviewed_prs"])
    traceability_reviewed = set(pruned_state["traceability_reviewed_prs"])
    regret_reviewed = set(pruned_state["regret_reviewed_prs"])
    conventions_reviewed = set(pruned_state["conventions_reviewed_prs"])

    quint_reviewed = set(pruned_state.get("quint_reviewed_prs", [])) if config.quint.enabled else set()

    knowledge_dir = Path(config.harness.knowledge_dir) / "pr-review"
    variables = await host.discussion.prompt_variables()
    file_instructions = render_prompt((knowledge_dir / "review-file.md").read_text(encoding="utf-8"), variables)
    summary_instructions = render_prompt((knowledge_dir / "review-summary.md").read_text(encoding="utf-8"), variables)
    design_instructions = render_prompt((knowledge_dir / "review-design.md").read_text(encoding="utf-8"), variables)
    traceability_instructions = render_prompt(
        (knowledge_dir / "review-traceability.md").read_text(encoding="utf-8"), variables
    )
    test_layer_instructions = _render_optional_prompt(
        knowledge_dir / "review-test-layers.md", variables, config.test_layer_review.enabled
    )
    regret_instructions = _render_optional_prompt(
        knowledge_dir / "review-regret.md", variables, config.regret_review.enabled
    )
    conventions_instructions = _render_optional_prompt(
        knowledge_dir / "review-conventions.md", variables, config.convention_docs.enabled
    )
    extra_knowledge = _get_extra_knowledge(config)
    backend = await _build_backend(config, host, repo, env)
    wdir = str(config.repo.working_dir)
    original_sha = await git_detach_and_record(wdir, env)
    quint_cycle = await _quint_cycle(config, host, repo, env, variables, {p.number for p in prs} - quint_reviewed)
    cycle = _CycleContext(
        config=config,
        wdir=wdir,
        env=env,
        backend=backend,
        file_instructions=file_instructions,
        summary_instructions=summary_instructions,
        design_instructions=design_instructions,
        test_layer_instructions=test_layer_instructions,
        traceability_instructions=traceability_instructions,
        regret_instructions=regret_instructions,
        conventions_instructions=conventions_instructions,
        extra_knowledge=extra_knowledge,
        reviewed=reviewed,
        original_sha=original_sha,
        current_user=current_user,
        host=host,
        repo=repo,
        quint=quint_cycle,
    )

    for pr in prs:
        number = pr.number
        run_design = number not in design_reviewed
        run_traceability = number not in traceability_reviewed
        run_regret = config.regret_review.enabled and number not in regret_reviewed
        run_conventions = config.convention_docs.enabled and number not in conventions_reviewed
        if run_conventions and not await _conventions_outstanding(number, config, host, repo, current_user):
            run_conventions = False
        run_quint = quint_cycle is not None and number not in quint_reviewed
        run_files_summary = await _resolve_files_summary(number, config, host, repo, current_user, reviewed)

        if not (run_files_summary or run_design or run_traceability or run_regret or run_conventions or run_quint):
            continue

        logger.info("PR #%d: starting", number)
        partial_files = set(state.get_partial_reviewed_files(config.repo_slug, number))
        await _process_single_pr(
            pr,
            number,
            cycle,
            partial_files,
            _PassFlags(run_files_summary, run_design, run_traceability, run_regret, run_conventions, run_quint),
        )


async def _list_prs_by_flag(
    host: CodeHost, repo: RepositoryRef, login: str, filter_name: str
) -> list[ChangeRequest] | None:
    """Open PRs filtered by ``filter_name`` ("author" or "assignee") = ``login``.

    Returns None (rather than []) on fetch failure, so callers can distinguish "the list
    request failed" from "confirmed zero open PRs" instead of treating a transient API
    hiccup as an authoritative empty set. An unsupported capability follows the policy of
    ``(self_review, ChangeRequests.list)`` (unlisted: stop).
    """
    try:
        return list(await host.change_requests.list(repo, state=ChangeRequestState.OPEN, **{filter_name: login}))
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as e:
        logger.warning("_list_my_prs: could not list PRs by %s: %s", filter_name, e)
        return None


async def _list_my_prs(host: CodeHost, repo: RepositoryRef, login: str) -> list[ChangeRequest] | None:
    """PRs the user is responsible for self-reviewing: authored by them, or assigned to
    them (e.g. a bot-authored PR opened on their behalf), deduplicated by number. Returns
    None if either underlying query fails (see _list_prs_by_flag), or if the acting user's
    login is unknown (an empty filter would list every PR), rather than treating a
    partial result from only one of the two as the authoritative set."""
    if not login:
        logger.warning("_list_my_prs: no login for the acting user")
        return None
    by_number: dict[int, ChangeRequest] = {}
    for filter_name in ("author", "assignee"):
        prs = await _list_prs_by_flag(host, repo, login, filter_name)
        if prs is None:
            return None
        for pr in prs:
            by_number.setdefault(pr.number, pr)
    return sorted(by_number.values(), key=lambda p: p.number)
