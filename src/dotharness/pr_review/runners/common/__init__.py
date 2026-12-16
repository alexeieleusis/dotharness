import logging
import os
import subprocess
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from dotharness.code_host import (
    ChangeRequest,
    ChangeRequestState,
    CodeHost,
    CodeHostError,
    Comment,
    ConfigurationError,
    HostSelection,
    RepositoryRef,
    ReviewThread,
    UnsupportedCapabilityError,
    create_code_host,
)
from dotharness.pr_review.backend import Backend
from dotharness.pr_review.config import HarnessConfig
from dotharness.pr_review.runners.common.comment_cache import (
    PR_COMMENTS_SCRIPT_PATH,
    TIMEOUT_FETCH_COMMENTS,
    fetch_pr_comments,
    find_last_reply_if_marked,
    find_reply_with_marker,
    merge_thread_state,
)
from dotharness.pr_review.runners.common.env_file import env_file_args, env_file_error, resolve_env_file
from dotharness.pr_review.runners.common.git_diff import get_changed_files, get_file_diff, get_head_sha, is_ancestor
from dotharness.pr_review.runners.common.git_errors import (
    FatalGitError,
    IdentifiedGitFailure,
    failure_summary,
    record_git_failure,
    skipped_prs_message,
)
from dotharness.pr_review.runners.common.git_ops import (
    _first_line,
    _git_clean_working_dir_impl,
    _preserve_unpushed_commits,
    _rebase_in_progress,
    git_abort_rebase,
    git_clean_if_dirty,
    git_clean_working_dir,
    git_detach_and_record,
    git_fetch_and_checkout,
    git_is_dirty,
    git_restore,
    reraise_git_failure_if_clean,
)
from dotharness.pr_review.runners.common.markers import (
    _PR_LEVEL_PASS_MARKERS,
    CONVENTIONS_REVIEW_MARKER,
    DESIGN_REVIEW_MARKER,
    FOCUSED_REVIEW_MARKER,
    INLINE_REVIEW_MARKER,
    REGRET_REVIEW_MARKER,
    TRACEABILITY_REVIEW_MARKER,
    is_design_review_comment,
    is_inline_review_comment,
    is_review_summary_comment,
    is_traceability_review_comment,
)
from dotharness.pr_review.runners.common.policy import (
    _CR_GET,
    _T,
    UNSUPPORTED_CAPABILITY_POLICY,
    Site,
    UnsupportedPolicy,
    call_or,
    call_with_policy,
    unsupported_policy,
)
from dotharness.pr_review.runners.common.process import TIMEOUT_GIT, log_called_process_output, run_cmd
from dotharness.pr_review.runners.common.traceability import (
    TRACEABILITY_COMMENT_WINDOW_SECONDS,
    build_early_comment_context,
    post_no_linked_ticket_comment,
    resolve_linked_tickets,
)
from dotharness.pr_review.runners.common.vibe_heal import (
    _read_sonar_project_key,
    _read_vibe_heal_review,
    get_vibe_heal_context,
)
from dotharness.pr_review.runners.linked_ticket_parse import LINEAR_LINKBACK_MARKER
from dotharness.pr_review.runners.review_sections import (
    TEST_LAYER_FAILED,
    LinkedTicket,
    _build_pr_metadata_trailer,
    _build_prior_findings_section,
    build_conventions_review_prompt,
    build_design_review_prompt,
    build_file_review_section,
    build_summary_prompt,
    build_test_layer_section,
    build_traceability_review_prompt,
    count_diff_lines,
    has_test_and_non_test_files,
    is_test_file_path,
    parse_test_layer_reply,
)
from dotharness.repo_guard import IdentityCheck, assert_repo_identity
from dotharness.subprocess_runner import run  # noqa: F401  (patch seam: ``common.run``)

# Names re-exported from the modules this one was split into; callers and tests still import them from here.
__all__ = [
    "CONVENTIONS_REVIEW_MARKER",
    "DESIGN_REVIEW_MARKER",
    "FOCUSED_REVIEW_MARKER",
    "INLINE_REVIEW_MARKER",
    "LINEAR_LINKBACK_MARKER",
    "PR_COMMENTS_SCRIPT_PATH",
    "REGRET_REVIEW_MARKER",
    "TEST_LAYER_FAILED",
    "TIMEOUT_FETCH_COMMENTS",
    "TIMEOUT_GIT",
    "TRACEABILITY_COMMENT_WINDOW_SECONDS",
    "TRACEABILITY_REVIEW_MARKER",
    "UNSUPPORTED_CAPABILITY_POLICY",
    "_CR_GET",
    "_PR_LEVEL_PASS_MARKERS",
    "_T",
    "FatalGitError",
    "IdentifiedGitFailure",
    "LinkedTicket",
    "Site",
    "UnsupportedPolicy",
    "_build_pr_metadata_trailer",
    "_build_prior_findings_section",
    "_first_line",
    "_git_clean_working_dir_impl",
    "_preserve_unpushed_commits",
    "_read_sonar_project_key",
    "_read_vibe_heal_review",
    "_rebase_in_progress",
    "build_conventions_review_prompt",
    "build_design_review_prompt",
    "build_early_comment_context",
    "build_file_review_section",
    "build_summary_prompt",
    "build_test_layer_section",
    "build_traceability_review_prompt",
    "call_or",
    "call_with_policy",
    "count_diff_lines",
    "env_file_args",
    "env_file_error",
    "failure_summary",
    "fetch_pr_comments",
    "find_last_reply_if_marked",
    "find_reply_with_marker",
    "get_changed_files",
    "get_file_diff",
    "get_head_sha",
    "get_vibe_heal_context",
    "git_abort_rebase",
    "git_clean_if_dirty",
    "git_clean_working_dir",
    "git_detach_and_record",
    "git_fetch_and_checkout",
    "git_is_dirty",
    "git_restore",
    "has_test_and_non_test_files",
    "is_ancestor",
    "is_design_review_comment",
    "is_inline_review_comment",
    "is_review_summary_comment",
    "is_test_file_path",
    "is_traceability_review_comment",
    "log_called_process_output",
    "merge_thread_state",
    "parse_test_layer_reply",
    "post_no_linked_ticket_comment",
    "record_git_failure",
    "reraise_git_failure_if_clean",
    "resolve_env_file",
    "resolve_linked_tickets",
    "run_cmd",
    "skipped_prs_message",
    "unsupported_policy",
]

logger = logging.getLogger(__name__)

# -- Repository identity check -------------------------------------------------------------------------------


def repo_identity_check(config: HarnessConfig, host: CodeHost, repo: RepositoryRef) -> IdentityCheck:
    """The check that a backend's working directory is the clone of ``config.repo.name`` (R-GUARD-2).

    The decision "does this origin URL name ``repo``" is the active host's (``Repository.origin_matches``).
    """

    async def matcher(origin_url: str) -> bool:
        return await host.repository.origin_matches(repo, origin_url)

    async def check(working_dir: str | Path) -> None:
        await assert_repo_identity(working_dir, matcher, config.repo.name)

    return check


# -- Host scaffold, environment and identity -----------------------------------------------------------------


@dataclass(frozen=True)
class HostScaffold:
    """What every ``_run_locked`` builds once: the host, the resolved repository and the child-process environment."""

    host: CodeHost
    repo: RepositoryRef
    env: dict[str, str]


def host_selection(config: HarnessConfig) -> HostSelection:
    """The ``HostSelection`` for ``config``: host name, options and ``host_token_cmd`` (``None`` when unset; the host
    then applies its own default)."""
    return HostSelection(
        setting="host",
        name=config.harness.host,
        options=config.harness.host_options,
        token_cmd=config.harness.host_token_cmd,
        working_directory=config.repo.working_dir if config.repo.working_dir.is_dir() else None,
        disclaimer=config.harness.disclaimer,
    )


def build_agent_base_env(path_prepend: list[str], env_vars: dict[str, str]) -> dict[str, str]:
    """``os.environ`` with ``path_prepend`` ahead of ``PATH`` and ``[harness] env`` applied; no credential yet.

    Pass the result to ``Session.agent_environment``, which adds the credential variables (and lets them win).
    """
    base = os.environ.copy()
    if path_prepend:
        base["PATH"] = ":".join(path_prepend) + ":" + base.get("PATH", "")
    base.update(env_vars)
    return base


async def agent_env(host: CodeHost, config: HarnessConfig) -> dict[str, str]:
    """Child-process environment for git and agents: base environment plus the host's credential variables.

    Raises ``TokenCommandError``, ``AuthenticationError`` or ``CodeHostTimeoutError`` when the credential cannot be
    resolved; a runner lets them stop the command (nonzero exit, as the old ``RuntimeError`` did).
    """
    base = build_agent_base_env(config.harness.path_prepend, config.harness.env)
    return dict(await host.session.agent_environment(base))


async def backend_env(config: HarnessConfig, host: CodeHost, env: Mapping[str, str]) -> dict[str, str]:
    """``[harness] env`` plus the host's credential variables from the scaffold env, each only when non-empty.

    The names come from ``Session.agent_environment_names``. An absent or empty scaffold value must not overwrite a
    variable the user configured in ``[harness.env]``.
    """
    merged = dict(config.harness.env)
    for name in await host.session.agent_environment_names():
        if value := env.get(name):
            merged[name] = value
    return merged


async def open_host(config: HarnessConfig) -> HostScaffold:
    """Steps (1) to (4) of the runner scaffold, once per command: selection, host, repository, environment.

    A ``ConfigurationError`` from the factory or from ``Repository.resolve`` prints its message to stderr and exits
    with code 1 (the startup message). Credential failures propagate (see ``agent_env``).
    """
    try:
        host = create_code_host(host_selection(config))
        repo = await host.repository.resolve(config.repo.name)
    except ConfigurationError as e:
        sys.stderr.write(f"{e}\n")
        sys.exit(1)
    return HostScaffold(host=host, repo=repo, env=await agent_env(host, config))


async def local_identity_check(config: HarnessConfig) -> IdentityCheck | None:
    """The identity check for a flow that has no open host (local review); None unless the repository name was given.

    Creates the host and resolves the repository like ``open_host`` (a ``ConfigurationError`` prints its message to
    stderr and exits with code 1; credential failures propagate), then builds the host-aware check.
    """
    if not config.repo.name_provided:
        return None
    try:
        host = create_code_host(host_selection(config))
        repo = await host.repository.resolve(config.repo.name)
    except ConfigurationError as e:
        sys.stderr.write(f"{e}\n")
        sys.exit(1)
    return repo_identity_check(config, host, repo)


async def host_prompt_variables(config: HarnessConfig) -> Mapping[str, str]:
    """The prompt variables of the selected host, for a flow that has no open host (it runs no host command)."""
    try:
        host = create_code_host(host_selection(config))
    except ConfigurationError as e:
        sys.stderr.write(f"{e}\n")
        sys.exit(1)
    return await host.discussion.prompt_variables()


async def host_token(host: CodeHost) -> str:
    """The host credential's token. Raises ``TokenCommandError``, ``AuthenticationError``, ``CodeHostTimeoutError``.

    The 30 s limit lives in the host's declaration. Callers must not log the result.
    """
    return (await host.session.credential()).token


async def is_change_request_open(host: CodeHost, repo: RepositoryRef, number: int) -> bool:
    """True when change request ``number`` is open right now. Fails closed: any ``CodeHostError`` gives False."""
    try:
        return await host.change_requests.state(repo, number) is ChangeRequestState.OPEN
    except CodeHostError:
        return False


async def host_current_user(host: CodeHost) -> str:
    """Login of the acting user. Fails open: any ``CodeHostError`` (including ``AuthenticationError``) is logged
    and gives ``""``. The log line is where a revoked token shows; it carries the error's text, which never holds
    the token or the token command."""
    try:
        return await host.session.current_user()
    except CodeHostError as e:
        logger.error("get_current_user: the host could not resolve a login: %s", e)  # noqa: TRY400
        return ""


# The plain change-request reads below use ``Site.CHANGE_REQUEST_READ``. It has no policy row, so an unsupported
# capability stops.


# -- Change-request reads ------------------------------------------------------------------------------------


async def get_change_request(host: CodeHost, repo: RepositoryRef, number: int) -> ChangeRequest | None:
    """Change request ``number``, or None (logged) when the host could not read it.

    ``UnsupportedCapabilityError`` follows the policy of ``(change_request_read, ChangeRequests.get)`` and stops.
    """
    return await call_or(
        Site.CHANGE_REQUEST_READ,
        _CR_GET,
        lambda: host.change_requests.get(repo, number),
        None,
        on_error=lambda e: logger.error("Failed to fetch PR #%d: %s", number, e),
    )


async def pr_from_url(host: CodeHost, repo: RepositoryRef, url: str) -> ChangeRequest | None:
    """The change request a ``.../<number>`` URL names, or None (logged) when the read failed."""
    number = int(url.rstrip("/").split("/")[-1])
    return await get_change_request(host, repo, number)


# -- Reviewer-request preservation ---------------------------------------------------------------------------


async def get_requested_reviewers(host: CodeHost, repo: RepositoryRef, number: int) -> list[str]:
    """Logins of the requested reviewers. A failed read gives ``[]``; an unsupported capability follows the
    ``reviewer_request`` policy (warn)."""

    async def read() -> list[str]:
        return [u.login for u in (await host.change_requests.get(repo, number)).requested_reviewers]

    return await call_or(Site.REVIEWER_REQUEST, _CR_GET, read, [])


async def was_review_requested(host: CodeHost, repo: RepositoryRef, number: int, login: str) -> bool:
    """Whether `login` was already a requested reviewer before processing started.

    Submitting a review via the host's API clears the submitter from a change request's
    requested-reviewers list, which would hide it from any runner's
    "review requested of me" search. Callers check this up front and re-add
    the reviewer with add_reviewer() afterward so the PR stays visible — none of
    these runners ever remove the reviewer themselves; only the human's own
    submitted review (or the host's own bookkeeping around it) does that."""
    return login in await get_requested_reviewers(host, repo, number)


async def add_reviewer(host: CodeHost, repo: RepositoryRef, number: int, login: str) -> None:
    """Request ``login`` as a reviewer. A failure is logged and swallowed: ``preserve_reviewer_request`` calls this
    from a ``finally``. A timeout (``write=True``) is never retried. An unsupported capability follows the
    ``reviewer_request`` policy (warn)."""
    try:
        await call_with_policy(
            Site.REVIEWER_REQUEST,
            "ChangeRequests.request_reviewer",
            lambda: host.change_requests.request_reviewer(repo, number, login),
            None,
        )
    except CodeHostError as e:
        # The display text is resolved defensively: a raise here would escape this handler and replace the
        # in-flight exception of the caller's `finally` without being logged.
        try:
            repo_text = await host.repository.display_name(repo)
        except CodeHostError:
            repo_text = repr(repo)
        # preserve_reviewer_request calls this from a `finally`, so a failure here has
        # nowhere else to surface — without this log line, the reviewer silently stays
        # dropped from the PR with no trace it was ever supposed to be restored.
        logger.error(  # noqa: TRY400
            "add_reviewer: failed to re-add %s as a reviewer on PR #%d (%s): %s",
            login,
            number,
            repo_text,
            e,
        )


@asynccontextmanager
async def preserve_reviewer_request(
    host: CodeHost, repo: RepositoryRef, pr_number: int, login: str
) -> AsyncGenerator[None]:
    """Wrap a PR-processing block that might submit a GitHub review as a side effect
    (e.g. replying to comments via the backend, or vibe_heal posting a static-analysis
    review), re-adding `login` as a requested reviewer afterward if it held that status
    beforehand — regardless of whether the wrapped block succeeds, fails, or raises,
    since none of these runners decide on their own that a human's review is "done".
    None of them ever remove the reviewer themselves: the human is expected to review
    and approve (or GitHub itself clears the request once they submit that review), so
    the runners' only job here is to undo their own side effects, not to conclude
    anything. review_prs, focused_review, address_comments, and review_requested all
    wrap their per-PR work in this.

    A falsy `login` (e.g. address_comments's get_current_user lookup failing) skips the
    check entirely rather than querying GitHub with an empty login, which could never match
    a real requested reviewer anyway."""
    was_requested = bool(login) and await was_review_requested(host, repo, pr_number, login)
    try:
        yield
    finally:
        if was_requested:
            await add_reviewer(host, repo, pr_number, login)


# -- Pass-completion state (marker predicates, has_*/check_*_status, flagged locations) ----------------------


def _is_author(comment: Comment, login: str) -> bool:
    return comment.author is not None and comment.author.login == login


async def _read_or_none(read: Callable[[], Awaitable[_T]], what: str, pr_number: int) -> _T | None:
    """Result of a host read, or None (logged) when the host could not answer, so a failed read stays distinct
    from an empty result. An unsupported capability stops (no policy row, default "stop")."""
    try:
        return await read()
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as e:
        logger.warning("PR #%d: reading %s failed: %s", pr_number, what, e)
        return None


async def _matching_comments(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str, predicate: Callable[[str], bool]
) -> list[Comment] | None:
    """Returns the current_user's change-request-level comments matching predicate (possibly empty), or None
    if the host call itself failed (e.g. rate limit, transient 5xx) and the result is inconclusive."""
    comments = await _read_or_none(lambda: host.discussion.comments(repo, pr_number), "comments", pr_number)
    if comments is None:
        return None
    return [c for c in comments if _is_author(c, current_user) and predicate(c.body or "")]


async def _matching_inline_comments(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str, predicate: Callable[[str], bool]
) -> list[tuple[Comment, ReviewThread]] | None:
    """The current_user's inline review comments matching predicate, each with its thread (possibly empty),
    or None if the host call itself failed."""
    threads = await _read_or_none(lambda: host.discussion.review_threads(repo, pr_number), "review threads", pr_number)
    if threads is None:
        return None
    return [(c, t) for t in threads for c in t.comments if _is_author(c, current_user) and predicate(c.body or "")]


async def has_review_summary_comment(host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str) -> bool:
    return bool(await check_review_summary_comment_status(host, repo, pr_number, current_user))


async def check_review_summary_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_review_summary_comment: None means the check itself was
    inconclusive (API failure), as opposed to a confirmed absence of the comment."""
    matches = await _matching_comments(host, repo, pr_number, current_user, is_review_summary_comment)
    return None if matches is None else bool(matches)


async def has_inline_review_comments(host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str) -> bool:
    return bool(await _matching_inline_comments(host, repo, pr_number, current_user, is_inline_review_comment))


async def has_pr_level_pass_comment(
    host: CodeHost, repo: RepositoryRef, marker: str, pr_number: int, current_user: str
) -> bool:
    """Shared by every PR-level pass (design review, requirement-traceability review,
    ...) whose completion signal is "did I already post an issue-level PR comment
    containing this marker" — extracted per requirement-traceability-requirements.md §7.6,
    closing the reuse pointer design-review-requirements.md §11.5 left here. A PR-level
    pass always posts exactly one PR-level comment per successful run (findings, or a
    "nothing to report" quiet path), so checking issue-level comments alone is enough —
    no need to also check the inline review comments the way
    has_inline_review_comments does."""
    return bool(await check_pr_level_pass_comment_status(host, repo, marker, pr_number, current_user))


async def check_pr_level_pass_comment_status(
    host: CodeHost, repo: RepositoryRef, marker: str, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_pr_level_pass_comment: None means the check itself was
    inconclusive (API failure), as opposed to a confirmed absence of the comment."""
    matches = await _matching_comments(host, repo, pr_number, current_user, lambda body: marker in body)
    return None if matches is None else bool(matches)


async def has_design_review_comment(host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str) -> bool:
    """This is the design pass's *only* idempotency signal in review-requested (no
    persisted state there); self-review uses it only as defense-in-depth alongside its
    own persisted design_reviewed_prs state."""
    return await has_pr_level_pass_comment(host, repo, DESIGN_REVIEW_MARKER, pr_number, current_user)


async def check_design_review_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_design_review_comment: None means the check itself was
    inconclusive (API failure), as opposed to a confirmed absence of the comment."""
    return await check_pr_level_pass_comment_status(host, repo, DESIGN_REVIEW_MARKER, pr_number, current_user)


async def has_traceability_review_comment(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool:
    """Mirrors has_design_review_comment exactly (see requirement-traceability-requirements.md
    §7.4/§7.5): review-requested's only idempotency signal for this pass; self-review's
    defense-in-depth check alongside its own persisted traceability_reviewed_prs state.
    Also covers the "no linked ticket found" outcome, which is terminal (§7.3/§11.1) —
    any comment carrying this marker, including that one, counts as done."""
    return await has_pr_level_pass_comment(host, repo, TRACEABILITY_REVIEW_MARKER, pr_number, current_user)


async def check_traceability_review_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_traceability_review_comment: None means the check itself
    was inconclusive (API failure), as opposed to a confirmed absence of the comment."""
    return await check_pr_level_pass_comment_status(host, repo, TRACEABILITY_REVIEW_MARKER, pr_number, current_user)


async def has_regret_review_comment(host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str) -> bool:
    """Mirrors has_design_review_comment / has_traceability_review_comment exactly
    (regret-review-requirements.md §7.4/§7.6): review-requested's only idempotency signal
    for this pass (no persisted state there); self-review's defense-in-depth check
    alongside its own persisted regret_reviewed_prs state (§7.3)."""
    return await has_pr_level_pass_comment(host, repo, REGRET_REVIEW_MARKER, pr_number, current_user)


async def check_regret_review_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_regret_review_comment: None means the check itself was
    inconclusive (API failure), as opposed to a confirmed absence of the comment."""
    return await check_pr_level_pass_comment_status(host, repo, REGRET_REVIEW_MARKER, pr_number, current_user)


async def has_conventions_review_comment(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool:
    """True when the current user already posted this PR's conventions-review marker comment."""
    return await has_pr_level_pass_comment(host, repo, CONVENTIONS_REVIEW_MARKER, pr_number, current_user)


async def check_conventions_review_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_conventions_review_comment: None means the check itself was
    inconclusive (API failure), as opposed to a confirmed absence of the comment."""
    return await check_pr_level_pass_comment_status(host, repo, CONVENTIONS_REVIEW_MARKER, pr_number, current_user)


async def get_pr_level_flagged_locations(
    host: CodeHost, repo: RepositoryRef, marker: str, pr_number: int, current_user: str
) -> list[tuple[str, int]]:
    """Shared by every PR-level pass's flagged-locations fetch (design review,
    requirement-traceability review, ...), mirroring has_pr_level_pass_comment's
    extraction (requirement-traceability-requirements.md §7.6). (path, line) pairs
    already flagged by a prior inline comment containing marker on this PR. Reads the
    inline review threads directly and is meant to be called on every invocation, not
    just when deciding whether to skip the pass: a pass posts inline findings and the
    closing PR-level comment as separate calls, so a crash in between leaves the
    PR-level marker comment absent while inline comments already exist. Feeding those
    locations back into the prompt lets a retry avoid re-flagging them. Returns an empty
    list on an inconclusive API failure, rather than blocking the run — worst case a
    retry re-flags an already-posted location instead of the whole pass silently never
    running."""
    matches = await _matching_inline_comments(host, repo, pr_number, current_user, lambda body: marker in body)
    if not matches:
        return []
    return [(t.anchor.path, t.anchor.line) for _c, t in matches if t.anchor is not None and t.anchor.path]


async def get_design_review_flagged_locations(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> list[tuple[str, int]]:
    return await get_pr_level_flagged_locations(host, repo, DESIGN_REVIEW_MARKER, pr_number, current_user)


async def get_conventions_review_flagged_locations(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> list[tuple[str, int]]:
    return await get_pr_level_flagged_locations(host, repo, CONVENTIONS_REVIEW_MARKER, pr_number, current_user)


async def get_traceability_review_flagged_locations(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> list[tuple[str, int]]:
    return await get_pr_level_flagged_locations(host, repo, TRACEABILITY_REVIEW_MARKER, pr_number, current_user)


# -- PR-level pass skeleton ----------------------------------------------------------------------------------


async def run_pr_level_pass(
    pr_number: int,
    backend: Backend,
    wdir: str,
    is_done: bool,
    build_prompt: Callable[..., Awaitable[str]],
    has_comment_fn: Callable[[], Awaitable[bool | None]],
    label: str,
    short_circuit: Callable[[], Awaitable[bool | None]] | None = None,
    pre_pass: Callable[[], Awaitable[str | None]] | None = None,
) -> bool | None:
    """Shared orchestration skeleton for every PR-level pass (design review, requirement-
    traceability review, ...): noop-if-already-done → optional short-circuit (e.g.
    traceability's "no linked ticket" outcome, which needs no backend invocation) →
    build prompt → run backend → re-verify the completion marker actually landed. Both
    runners' `_run_design_review`/`_run_traceability_review` were structurally identical
    copies of this skeleton (only the instructions file, flagged-locations getter, prompt
    builder, and traceability's ticket short-circuit differed) — extracted here so a 5th
    PR-level pass (dotharness#4) doesn't have to copy it a 5th time.

    `has_comment_fn` may return None for an inconclusive check (API failure) as opposed to
    a confirmed absence — that distinction is preserved in this function's own return value
    (None vs False) rather than collapsed, since self_review.py's callers must not persist
    "done" state on an inconclusive check the same way they must not on a confirmed miss,
    but still want to log the two cases differently. review_requested.py's checkers never
    return None (no persisted state to protect there), so that branch is simply never hit
    for its callers.

    `pre_pass` is an optional explicit step that runs after the noop/short-circuit checks and
    before `build_prompt` (e.g. the design review's test-layer backend pass). Its result is
    passed to `build_prompt` as the single positional argument; without it `build_prompt` is
    called with no arguments, so `build_prompt` itself stays a pure prompt assembler.

    Returns True if the pass is confirmed complete (already done, short-circuited to
    success, or backend ran and the marker was confirmed), False if it's confirmed not
    complete, or None if a post-backend completion check was inconclusive.
    """
    if is_done:
        logger.info("PR #%d: %s already posted, skipping", pr_number, label)
        return True
    if short_circuit is not None:
        outcome = await short_circuit()
        if outcome is not None:
            return outcome
    prompt = await (build_prompt() if pre_pass is None else build_prompt(await pre_pass()))
    try:
        result = await backend.run(prompt, cwd=wdir, context=f"PR #{pr_number} {label}")
        if result.returncode != 0:
            logger.error("PR #%d: %s backend exited %d", pr_number, label, result.returncode)
            return False
    except subprocess.TimeoutExpired:
        logger.exception("PR #%d: %s backend timed out", pr_number, label)
        return False
    comment_status = await has_comment_fn()
    if comment_status is None:
        logger.warning(
            "PR #%d: could not confirm %s comment status (comment check failed) — "
            "treating as unconfirmed rather than assuming it's missing",
            pr_number,
            label,
        )
        return None
    if not comment_status:
        logger.error(
            "PR #%d: %s backend exited 0 but no %s comment found — treating as failure",
            pr_number,
            label,
            label,
        )
        return False
    return True


# -- Author filtering and PR metadata reads ------------------------------------------------------------------


def author_matches(login: str, authors_config: str | list) -> bool:
    if authors_config == "*":
        return True
    if isinstance(authors_config, str):
        return login == authors_config
    return login in authors_config


async def list_open_change_requests_matching_authors(
    host: CodeHost, repo: RepositoryRef, authors_config: str | list, current_user: str
) -> list[ChangeRequest] | None:
    """List open change requests whose author matches authors_config, sorted ascending by number.

    Drafts are skipped unless authored by ``current_user`` (the acting user, exact login match). An empty
    ``current_user`` (unresolved) never matches, so no draft is included then. Own drafts must still match
    ``authors_config``.

    Returns None (rather than []) when the host read fails (logged), so callers can distinguish "the list failed"
    from "confirmed zero open change requests" instead of treating a transient hiccup as an authoritative empty
    set. An unsupported capability follows the ``review_prs`` policy for ``ChangeRequests.list`` (unlisted: stop)
    and propagates.
    """

    async def list_open() -> list[ChangeRequest]:
        return list(await host.change_requests.list(repo, state=ChangeRequestState.OPEN))

    try:
        found = await call_with_policy("review_prs", "ChangeRequests.list", list_open, [])
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as e:
        logger.error("Failed to list PRs: %s", e)  # noqa: TRY400
        return None
    # A change request with no known author only matches the wildcard config.
    eligible = [
        c
        for c in found
        if (not c.is_draft or (c.author is not None and current_user != "" and c.author.login == current_user))
        and (author_matches(c.author.login, authors_config) if c.author else authors_config == "*")
    ]
    return sorted(eligible, key=lambda c: c.number)


async def get_pr_base_branch(host: CodeHost, repo: RepositoryRef, pr_number: int) -> str:
    """Base branch name, or "" when the read failed (logged)."""
    pr = await get_change_request(host, repo, pr_number)
    return "" if pr is None else pr.base_reference


async def get_pr_head_sha(host: CodeHost, repo: RepositoryRef, pr_number: int) -> str:
    """Head revision, or "" when the read failed (logged)."""
    pr = await get_change_request(host, repo, pr_number)
    return "" if pr is None else pr.head_revision


async def get_pr_description(host: CodeHost, repo: RepositoryRef, pr_number: int) -> str:
    """The prompt's "## PR Description" block (title and body), or "" when the read failed (logged)."""
    pr = await get_change_request(host, repo, pr_number)
    if pr is None:
        return ""
    return f"## PR Description\n**Title:** {pr.title}\n\n{pr.body or ''}".strip()


# -- Comment cache and review-thread merge -------------------------------------------------------------------


async def fetch_review_threads(host: CodeHost, repo: RepositoryRef, pr_number: int) -> list[ReviewThread] | None:
    """Every review thread of a PR (all pages, with ids, resolved state and comments), or None if the host
    could not answer. An unsupported capability stops."""
    threads = await _read_or_none(
        lambda: host.discussion.review_threads(repo, pr_number), "review thread state", pr_number
    )
    return None if threads is None else list(threads)
