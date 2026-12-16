import asyncio
import logging
import secrets
import signal
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from dotharness.code_host import (
    ChangeRequest,
    ChangeRequestState,
    CheckStatus,
    CodeHost,
    CodeHostError,
    Comment,
    RepositoryRef,
    UnsupportedCapabilityError,
)
from dotharness.code_host.prompts import render_prompt
from dotharness.lock import acquire_lock
from dotharness.pr_review import state
from dotharness.pr_review.backend import Backend
from dotharness.pr_review.config import HarnessConfig
from dotharness.pr_review.runners.address_comments_prompt import (  # noqa: F401  (re-exported: tests and callers use these names here)
    COMMENT_BODY_GUARDRAIL_END_TEMPLATE,
    COMMENT_BODY_GUARDRAIL_TEMPLATE,
    COMMENT_BODY_LABEL,
    COMMENT_BODY_MAX_LENGTH,
    KNOWLEDGE_DOC_LABEL,
    _fence_user_content,
    _inline_comment_lines,
    _issue_comment_lines,
    _knowledge_doc_lines,
    _sanitize_comment_body,
)
from dotharness.pr_review.runners.ci_checks import read_host_checks
from dotharness.pr_review.runners.common import (
    TIMEOUT_GIT,
    FatalGitError,
    Site,
    backend_env,
    call_or,
    fetch_pr_comments,
    fetch_review_threads,
    find_last_reply_if_marked,
    get_head_sha,
    git_clean_working_dir,
    git_detach_and_record,
    git_fetch_and_checkout,
    git_restore,
    host_current_user,
    is_ancestor,
    open_host,
    preserve_reviewer_request,
    repo_identity_check,
    run_cmd,
)
from dotharness.pr_review.runners.phase_backend import start_phase
from dotharness.vibe_heal.ai_tools.external_docs import extract_urls, is_vibe_types_doc_url, resolve_vibe_types_doc

logger = logging.getLogger(__name__)

# Kept under the old private name: existing tests patch address_comments._is_ancestor.
_is_ancestor = is_ancestor

# Comment types with no reply linkage in the GitHub API: a reply is just a new issue comment,
# so "already answered" can only be known from our own persisted record (see dotharness.pr_review.state).
_NON_THREADED_TYPES = ("issue", "review")

# At most this many clean runs per rocket on one signalled comment; removing and re-adding the rocket resets it.
MAX_ROUNDS_PER_ROCKET = 10


async def run(config: HarnessConfig) -> None:
    # SIGTERM becomes asyncio cancellation of this task, like Ctrl-C; what cancellation does is up to
    # `push_on_cancel` (see `_process_single_pr`). No-op where the loop cannot install signal handlers.
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    installed = False
    prev_handler = None
    if task is not None:
        try:
            prev_handler = signal.getsignal(signal.SIGTERM)
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
            installed = True
        except (RuntimeError, ValueError):
            pass
    try:
        with acquire_lock(config.lock_key):
            await _run_locked(config)
    finally:
        if installed:
            loop.remove_signal_handler(signal.SIGTERM)
            if prev_handler is not None:
                signal.signal(signal.SIGTERM, prev_handler)


async def _run_locked(config: HarnessConfig) -> None:
    if not config.address_comments.enabled:
        logger.info("address_comments disabled, skipping")
        return

    resolution = start_phase(config, "address_comments")
    scaffold = await open_host(config)
    host, repo_ref, env = scaffold.host, scaffold.repo, scaffold.env

    # Fail a misconfigured clone before any work (no PR listing, no git operation); a RepoIdentityError propagates.
    identity_check = repo_identity_check(config, host, repo_ref)
    await identity_check(str(config.repo.working_dir))

    our_login = await host_current_user(host)
    prs = await _list_prs_to_check(host, repo_ref, our_login)
    script_path = await host.discussion.comments_script()
    knowledge_file = config.harness.knowledge_dir / "pr-review" / "address-comment.md"
    instructions_template = render_prompt(
        knowledge_file.read_text(encoding="utf-8"), await host.discussion.prompt_variables()
    )
    backend = Backend(
        resolution.backend.value,
        config.harness.backend_timeout_seconds,
        config.harness.path_prepend,
        await backend_env(config, host, env),
        identity_check=identity_check,
        model=resolution.model,
        target_language=config.target_language,
    )

    wdir = str(config.repo.working_dir)
    opencode_dir = str(config.repo.opencode_dir) if config.repo.opencode_dir else None
    plugin_prefix = (
        str(config.repo.opencode_dir.relative_to(config.repo.working_dir)) if config.repo.opencode_dir else None
    )
    original_sha = await git_detach_and_record(wdir, env)

    ctx = _ProcessPrContext(
        script_path=script_path,
        instructions_template=instructions_template,
        backend=backend,
        our_login=our_login,
        wdir=wdir,
        original_sha=original_sha,
        repo=config.repo.name,
        env=env,
        host=host,
        repo_ref=repo_ref,
        trusted_commenters=config.address_comments.trusted_commenters,
        opencode_dir=opencode_dir,
        plugin_prefix=plugin_prefix,
        repo_slug=config.repo_slug,
        vibe_types_repo=config.vibe_types_repo,
        push_every_commits=config.address_comments.push_every_commits,
        push_every_minutes=config.address_comments.push_every_minutes,
        push_wait_for_ci=config.address_comments.push_wait_for_ci,
        push_on_cancel=config.address_comments.push_on_cancel,
    )
    # Prune against *all* open PRs (not the author/assignee-filtered list), and skip on fetch failure,
    # so a PR that temporarily drops out of `prs` doesn't lose its replied keys.
    open_numbers = await _list_all_open_pr_numbers(host, repo_ref)
    if open_numbers is not None:
        state.prune_address_comments_state(config.repo_slug, open_numbers)

    logger.info("Found %d open PR(s) to check", len(prs))
    try:
        for pr in prs:
            number = pr.number
            branch = pr.head_reference
            logger.debug("PR #%d (branch=%s): checking for pending feedback", number, branch)
            try:
                has_feedback = await _has_pending_feedback(
                    host,
                    repo_ref,
                    number,
                    our_login,
                    config.repo_slug,
                    config.address_comments.trusted_commenters,
                    ctx.signal_snapshots,
                )
            except Exception:
                logger.exception("PR #%d: pending-feedback check failed, skipping", number)
                continue
            if not has_feedback:
                ctx.signal_snapshots.pop(number, None)
                logger.info("PR #%d: no pending feedback, skipping", number)
                continue
            await _process_single_pr(number, branch, ctx)
    finally:
        await git_restore(original_sha, "", wdir, env)


@dataclass
class _ProcessPrContext:
    """Fields that stay constant across every PR processed in a single `_run_locked` pass."""

    script_path: Path
    instructions_template: str
    backend: Backend
    our_login: str | None
    wdir: str
    original_sha: str
    repo: str
    env: dict
    host: CodeHost
    repo_ref: RepositoryRef
    trusted_commenters: str | list[str]
    opencode_dir: str | None = None
    plugin_prefix: str | None = None
    repo_slug: str | None = None
    vibe_types_repo: Path | None = None
    push_every_commits: int = 0
    push_every_minutes: int = 60
    push_wait_for_ci: bool = False
    push_on_cancel: bool = False
    # Snapshots the pending-feedback gate already read, by PR number, so selection does not read reactions again.
    signal_snapshots: dict[int, "_SignalSnapshot"] = field(default_factory=dict)


async def _process_single_pr(number: int, branch: str, ctx: _ProcessPrContext) -> None:
    logger.info("PR #%d (branch=%s): has pending feedback, processing", number, branch)
    try:
        # Addressing a comment (a reply, or a pushed fix) can submit a review via the
        # GitHub API as a side effect, which would clear us from the requested-reviewers
        # list — restore it regardless of outcome, since we cannot observe from here
        # whether that happened.
        async with preserve_reviewer_request(ctx.host, ctx.repo_ref, number, ctx.our_login or ""):
            await _address_pending_comments(number, branch, ctx)
    except Exception:
        logger.exception("PR #%d: error", number)
    finally:
        await git_restore(ctx.original_sha, branch, ctx.wdir, ctx.env, pr_number=number)


async def _address_pending_comments(number: int, branch: str, ctx: _ProcessPrContext) -> None:
    try:
        await git_fetch_and_checkout(branch, ctx.wdir, ctx.env)
    except FatalGitError:
        await git_clean_working_dir(ctx.wdir, ctx.env)
        raise
    comments = await fetch_pr_comments(number, ctx.script_path, ctx.wdir, ctx.env)
    # Read once per PR, before the loop: each signalled comment's edit version is the one handled below, so an
    # edit landing during the run stays newer than the stored watermark and is addressed next run.
    # The gate may have read it already (a PR pending only through a signal): reuse it, so each candidate's
    # reactions are read once per PR per run.
    signals = ctx.signal_snapshots.pop(number, None) or await _signal_snapshot(
        ctx.host, ctx.repo_ref, number, ctx.our_login, ctx.repo_slug, ctx.trusted_commenters
    )
    if not comments and not signals.due:
        logger.info("PR #%d: no actionable comments found", number)
        return
    comments = await _filter_comments(
        comments,
        number,
        ctx.host,
        ctx.repo_ref,
        ctx.our_login,
        ctx.trusted_commenters,
        ctx.plugin_prefix,
        state.get_replied_comment_keys(ctx.repo_slug, number) if ctx.repo_slug else None,
        signals,
    )
    if not comments:
        logger.info("PR #%d: no unresolved comments remain after filtering", number)
        return
    logger.info("PR #%d: found %d comment(s) to address", number, len(comments))
    head_sha = await get_head_sha(ctx.wdir, ctx.env)
    await _address_and_push(comments, number, branch, ctx, signals, head_sha)


async def _address_and_push(
    comments: list[dict],
    number: int,
    branch: str,
    ctx: _ProcessPrContext,
    signals: "_SignalSnapshot",
    head_sha: str | None,
) -> None:
    progress = _LoopProgress()
    # Push policy, in one place: a cancelled run pushes only when `push_on_cancel` is set (otherwise the shielded
    # git_restore in _process_single_pr preserves local commits under a recovery ref); a run whose history was
    # rewritten never pushes; any other outcome, including an unexpected error mid-loop, pushes whatever was
    # committed so far. The cancel push and the final push are never deferred for CI.
    try:
        await _address_comments_loop(comments, number, branch, ctx, signals, head_sha, progress)
    except asyncio.CancelledError:
        if ctx.push_on_cancel and not progress.rewritten:
            # Plain (not shielded): bounded by TIMEOUT_GIT per git call; a second cancel aborts it. A failure
            # must never suppress the CancelledError.
            try:
                await _push_branch(number, branch, ctx.wdir, ctx.env, comment_count=progress.addressed)
            except Exception as ex:
                logger.warning("PR #%d: push on cancel failed (%s)", number, type(ex).__name__)
        raise
    except BaseException:
        await _push_branch(number, branch, ctx.wdir, ctx.env, comment_count=progress.addressed)
        raise
    else:
        if not progress.rewritten:
            await _push_branch(number, branch, ctx.wdir, ctx.env, comment_count=progress.addressed)


@dataclass
class _LoopProgress:
    """Outcome of `_address_comments_loop`, mutated in place so a partial count survives an exception."""

    addressed: int = 0
    rewritten: bool = False
    # `_monotonic()` value the push-cadence minutes condition counts from: anchored at the first unpushed
    # commit (None while nothing is ahead). See `_cadence_due`.
    time_mark: float | None = None
    # Set once the "CI-aware pushing unavailable" warning has been logged, so it appears once per pass.
    ci_unavailable_warned: bool = False

    def reset_time_mark(self, now: float, still_ahead: bool) -> None:
        """Re-anchor the time mark after a cadence push attempt: to `now` if commits are still ahead
        (for example the push failed), else clear it."""
        self.time_mark = now if still_ahead else None


# Injectable clock for the push-cadence minutes condition; tests replace it to fake time.
_monotonic = time.monotonic


@dataclass(frozen=True)
class _CadenceDue:
    """A push is due: `condition` is "commits" or "minutes" (commits wins when both hold); `ahead` is the
    commit count measured when the check ran."""

    condition: str
    ahead: int


async def _ahead_commits(branch: str, wdir: str, env: dict, *, swallow_errors: bool = False) -> tuple[str, bool] | None:
    """The `git log --oneline origin/<branch>..HEAD` result, shared by `_push_branch` and `_measure_ahead`:
    the decoded stdout (commits ahead of origin, empty when nothing is ahead) and whether the git log failed
    (`git log` itself failed, so the ahead state is unknown). Never returns None unless `swallow_errors`:
    a call that raises only returns None there, so the cadence check cannot abort the pass (cancellation
    is not an Exception and still propagates)."""
    try:
        result = await run_cmd(
            ["git", "log", "--oneline", f"origin/{branch}..HEAD"],
            cwd=wdir,
            env=env,
            timeout=TIMEOUT_GIT,
            check=False,
        )
    except Exception:
        if not swallow_errors:
            raise
        logger.debug("git log for the push-cadence check could not run; treating as not due", exc_info=True)
        return None
    if result.returncode != 0:
        return "", True
    return result.stdout.decode("utf-8", errors="replace"), False


def _ahead_count(commits: str) -> int:
    return len(commits.strip().splitlines())


async def _measure_ahead(branch: str, ctx: _ProcessPrContext) -> int | None:
    """Commits ahead of `origin/<branch>` (the measure `_push_branch` uses); None if the git call fails."""
    measured = await _ahead_commits(branch, ctx.wdir, ctx.env, swallow_errors=True)
    if measured is None:
        return None
    commits, log_failed = measured
    if log_failed:
        return None
    return _ahead_count(commits)


def _cadence_enabled(ctx: _ProcessPrContext) -> bool:
    return ctx.push_every_commits > 0 or ctx.push_every_minutes > 0


async def _cadence_due(branch: str, ctx: _ProcessPrContext, progress: _LoopProgress) -> _CadenceDue | None:
    """Mid-pass push cadence check; None when not due. With both keys 0, or after a rewrite, returns None
    without any git call. Updates `progress.time_mark`: set on the first observed non-zero ahead count,
    cleared when nothing is ahead, untouched when the ahead measurement fails."""
    if progress.rewritten or not _cadence_enabled(ctx):
        return None
    ahead = await _measure_ahead(branch, ctx)
    if ahead is None:
        return None
    now = _monotonic()
    if ahead == 0:
        progress.time_mark = None
        return None
    if progress.time_mark is None:
        progress.time_mark = now
    if ctx.push_every_commits > 0 and ahead >= ctx.push_every_commits:
        return _CadenceDue("commits", ahead)
    if ctx.push_every_minutes > 0 and now - progress.time_mark >= ctx.push_every_minutes * 60:
        return _CadenceDue("minutes", ahead)
    return None


async def _ci_defers_push(number: int, ctx: _ProcessPrContext, progress: _LoopProgress) -> bool:
    """True when a due cadence push should be deferred because a CI check is pending (`push_wait_for_ci`).

    One checks read per call, none when `push_wait_for_ci` is off. Fails open: an unsupported host or a failed
    read returns False (push anyway), warning once per pass. Only an explicit PENDING check defers; an empty
    check list or missing required checks do not."""
    if not ctx.push_wait_for_ci:
        return False
    try:
        read = await read_host_checks(ctx.host, ctx.repo_ref, number, "", stack_root=False)
    except UnsupportedCapabilityError:
        read = None
    if read is None:
        if not progress.ci_unavailable_warned:
            progress.ci_unavailable_warned = True
            logger.warning("PR #%d: CI-aware pushing is unavailable on this host; cadence pushes proceed", number)
        return False
    if any(check.status is CheckStatus.PENDING for check in read.checks):
        logger.info("PR #%d: cadence push deferred: CI checks are pending", number)
        return True
    return False


async def _cadence_push(
    number: int, branch: str, ctx: _ProcessPrContext, progress: _LoopProgress, due: _CadenceDue
) -> None:
    """Mid-pass push once `_cadence_due` reports a push is due. Logs one INFO line (before the push, so it
    appears even when the push fails or is skipped), makes one `_push_branch` attempt, and resets the time
    mark. A failed push is not an error: `_push_branch` logs the warning, the loop continues, and the next
    comment retries if still due. Never retries within the same check."""
    logger.info("PR #%d: cadence push (%s): %d commit(s) ahead", number, due.condition, due.ahead)
    pushed = await _push_branch(number, branch, ctx.wdir, ctx.env, comment_count=progress.addressed)
    # Success or "nothing ahead" leaves nothing unpushed (no mark); a failed push leaves commits ahead.
    progress.reset_time_mark(_monotonic(), still_ahead=not pushed)


async def _should_skip_comment(comment: dict, number: int, ctx: _ProcessPrContext) -> bool:
    """True when the comment's thread was resolved since the run started, or its state is unknown for a
    re-pointed focused-review comment."""
    thread_state = (
        await _comment_thread_state(comment, ctx.host, ctx.repo_ref, number)
        if comment.get("type") == "inline"
        else True
    )
    if thread_state is None and comment.get("focused_review_original") is not None:
        logger.warning(
            "PR #%d: thread-state lookup failed; skipping re-pointed focused-review comment %s",
            number,
            comment.get("id", "?"),
        )
        return True
    if thread_state is False:
        logger.info(
            "PR #%d: comment %s's thread was resolved since this run started, skipping",
            number,
            comment.get("id", "?"),
        )
        return True
    return False


async def _address_comments_loop(
    comments: list[dict],
    number: int,
    branch: str,
    ctx: _ProcessPrContext,
    signals: "_SignalSnapshot",
    head_sha: str | None,
    progress: _LoopProgress,
) -> None:
    """Address each comment in turn; stops early and sets `progress.rewritten` if a backend run rewrote history."""
    if _cadence_enabled(ctx) and (await _measure_ahead(branch, ctx) or 0) > 0:
        # Commits already ahead when the pass starts: the time mark is the pass start.
        progress.time_mark = _monotonic()
    for comment in comments:
        if await _should_skip_comment(comment, number, ctx):
            continue
        signal = signals.by_script_id.get(comment["id"]) if comment.get("rocket_signal") else None
        progress.addressed += 1
        pre_comment_sha = head_sha
        head_sha, rewritten = await _address_single_comment(
            comment,
            number,
            ctx.instructions_template,
            ctx.backend,
            ctx.wdir,
            ctx.repo,
            ctx.env,
            ctx.host,
            ctx.repo_ref,
            head_sha,
            ctx.opencode_dir,
            _ReplyTracking(ctx.our_login, ctx.repo_slug, ctx.vibe_types_repo),
            signal=signal,
        )
        if rewritten:
            # Earlier comments in this iteration were already recorded as handled (and the backend may have
            # replied with links to their commits), so they are NOT retried next iteration. Their commits
            # live only on the local branch, and git_restore preserves only the (now rewritten) tip, so pin
            # the last known-good head under a recovery ref before the branch is deleted.
            progress.rewritten = True
            recovery_ref = await _save_recovery_ref(branch, pre_comment_sha, ctx.wdir, ctx.env)
            logger.warning(
                "PR #%d: skipping remaining comments this run — comment %s's backend run rewrote branch "
                "history, so nothing is pushed. Commits from earlier comments in this iteration are already "
                "recorded as handled and will NOT be retried; they are preserved at %s for manual recovery",
                number,
                comment.get("id", "?"),
                recovery_ref or "(recovery ref could not be written — see reflog)",
            )
            return
        due = await _cadence_due(branch, ctx, progress)
        # A deferral resets nothing (counters and time mark stay), so the next comment re-evaluates.
        if due is not None and not await _ci_defers_push(number, ctx, progress):
            await _cadence_push(number, branch, ctx, progress, due)


async def _save_recovery_ref(branch: str, sha: str | None, wdir: str, env: dict) -> str | None:
    """Pin `sha` under refs/harness-recovery/ so it survives the local branch's deletion; returns the ref or None."""
    if not sha:
        return None
    ref = f"refs/harness-recovery/{branch}-{sha[:12]}"
    try:
        result = await run_cmd(["git", "update-ref", ref, sha], cwd=wdir, env=env, timeout=TIMEOUT_GIT, check=False)
    except Exception:
        logger.exception("could not write recovery ref %s", ref)
        return None
    return ref if result.returncode == 0 else None


def _as_focused_review_comment(parent: dict, marker_reply: dict) -> dict:
    """Re-point a marked focused-review thread at its marker reply — the real fix spec —
    as the actual "comment to address", instead of the terse automated finding it replied
    to. File location and diff context are inherited from the parent; the parent itself is
    carried along as background-only context under `focused_review_original`."""
    parent_url = parent.get("url", "")
    base_url = parent_url.split("#", 1)[0]
    return {
        "type": "inline",
        # The reply's own id/author, so replies thread correctly off it rather than the root.
        "id": marker_reply["id"],
        "author": marker_reply["author"],
        "path": parent["path"],
        "line": parent.get("line"),
        "body": marker_reply["body"],
        "url": f"{base_url}#discussion_r{marker_reply['id']}" if base_url else parent_url,
        "diff_hunk": parent.get("diff_hunk", ""),
        "replies": [],
        "focused_review_original": {
            "author": parent.get("author", "?"),
            "body": parent.get("body", ""),
        },
    }


@dataclass(frozen=True)
class ThreadState:
    """Result of the single review-thread lookup: `unresolved_ids` are the host comment ids
    (strings, compared as strings) of comments in unresolved threads; `minimized_ids` are the
    ids of unresolved threads' root comments that are minimised."""

    unresolved_ids: frozenset[str] = frozenset()
    minimized_ids: frozenset[str] = frozenset()


def _inline_id(comment: dict) -> str | None:
    """The comment's id as a string for matching against `ThreadState`; None when it has no id."""
    cid = comment.get("id")
    return None if cid is None else str(cid)


def _select_focused_review_comments(
    comments: list[dict],
    pr_number: int,
    *,
    thread_state: ThreadState | None,
    our_login: str | None = None,
    trusted_commenters: str | list[str] = "*",
) -> tuple[list[dict], list[dict]]:
    """Split out inline comments whose last reply carries the focused-review-bot marker,
    re-pointed at that reply via `_as_focused_review_comment`. No extra API lookup and no
    dependence on the commenting account. Selection is deterministic and programmatic rather than
    left to the backend's judgment, since a detailed marker reply can otherwise be
    misread as evidence of prior completion. Idempotency needs no state: once any reply
    is posted after the marker reply, the thread is no longer marked and falls into
    `rest`, where `_filter_already_replied` handles it. Everything else (no marker at
    all, non-inline types) is left in `rest`.

    `thread_state` is the result of the single thread-state lookup done by
    `_filter_comments` (None when that lookup failed). Marked threads fail closed:
    with no thread state they are neither selected nor forwarded to `rest`; a marked
    thread that is resolved or whose root comment is minimised is dropped the same way.
    Unmarked comments are unaffected.

    The marker reply must have been written by `our_login` (fail closed when it is unknown)
    and by an author allowed by `trusted_commenters`; otherwise any commenter could post the
    marker text and trigger an unattended commit and push. Such threads are dropped, not
    forwarded to `rest`."""
    selected, rest = [], []
    skipped = 0
    untrusted = 0
    for c in comments:
        marker_reply = find_last_reply_if_marked(c) if c.get("type") == "inline" else None
        if marker_reply is None:
            rest.append(c)
        elif (
            not our_login
            or marker_reply.get("author") != our_login
            or not _filter_by_trusted_commenters([marker_reply], pr_number, trusted_commenters)
        ):
            untrusted += 1
        elif thread_state is None:
            skipped += 1
        elif (cid := _inline_id(c)) in thread_state.unresolved_ids and cid not in thread_state.minimized_ids:
            selected.append(_as_focused_review_comment(c, marker_reply))
    if untrusted:
        logger.warning(
            "PR #%d: ignored %d marked thread(s) whose marker reply was not authored by us or a trusted commenter",
            pr_number,
            untrusted,
        )
    if skipped:
        logger.warning(
            "PR #%d: thread-state lookup failed; skipped %d marked focused-review thread(s)", pr_number, skipped
        )
    if selected:
        logger.info("PR #%d: %d focused-review comment(s) selected for addressing", pr_number, len(selected))
    return selected, rest


def _reply_key(comment: dict) -> str:
    return f"{comment.get('type')}:{comment.get('id')}"


def _issue_comment_key(host_comment_id: str) -> str:
    """The `_reply_key` of a host issue comment (`Comment.id` is the bare number; the comments script
    ids it `issue-comment-<id>`). The one key format of the signalled path."""
    return _reply_key({"type": "issue", "id": f"issue-comment-{host_comment_id}"})


def _round_cap_reached(
    watermark: state.Watermark | None, rocket_at: datetime, pr_number: int, comment_id: str, *, warn: bool = True
) -> bool:
    """True when the rocket created at `rocket_at` has used its `MAX_ROUNDS_PER_ROCKET` rounds. Logs one
    warning per call (call once per comment per run) telling the user to remove and re-add the rocket."""
    if (watermark.rounds_for(rocket_at) if watermark else 0) < MAX_ROUNDS_PER_ROCKET:
        return False
    if warn:
        logger.warning(
            "PR #%d comment %s: reached the %d-round limit for this rocket; remove and re-add the rocket "
            "reaction to address it again",
            pr_number,
            comment_id,
            MAX_ROUNDS_PER_ROCKET,
        )
    return True


def _is_comment_already_replied(comment: dict, our_login: str, replied_keys: set[str] | None = None) -> bool:
    """Return True if `our_login` has already replied to this comment."""
    if comment["type"] == "inline":
        replies = comment.get("replies")
        if replies and replies[-1].get("author") == our_login:
            return True
    if comment["type"] in _NON_THREADED_TYPES and replied_keys and _reply_key(comment) in replied_keys:
        return True
    return comment["type"] == "issue" and comment.get("author") == our_login


def _filter_by_trusted_commenters(
    comments: list[dict], pr_number: int, trusted_commenters: str | list[str]
) -> list[dict]:
    if trusted_commenters == "*":
        return comments
    trusted_set = set(trusted_commenters) if isinstance(trusted_commenters, list) else {trusted_commenters}
    before = len(comments)
    comments = [c for c in comments if c.get("author", "") in trusted_set]
    if len(comments) < before:
        logger.info(
            "PR #%d: filtered to %d comment(s) from trusted authors (was %d)",
            pr_number,
            len(comments),
            before,
        )
    return comments


def _filter_by_unresolved(comments: list[dict], pr_number: int, thread_state: ThreadState | None) -> list[dict]:
    """Drop inline comments in resolved threads. A failed lookup (`thread_state` None) keeps
    everything, so a flaky API never blocks addressing."""
    if thread_state is None:
        return comments
    before = len(comments)
    inline_count = sum(1 for c in comments if c["type"] == "inline")
    comments = [c for c in comments if c["type"] != "inline" or _inline_id(c) in thread_state.unresolved_ids]
    if thread_state.unresolved_ids and inline_count and len(comments) == before - inline_count:
        logger.warning(
            "PR #%d: %d unresolved thread comment id(s) but none of %d inline comment id(s) matched; "
            "check that the host's comment ids agree with its thread comment ids",
            pr_number,
            len(thread_state.unresolved_ids),
            inline_count,
        )
    if len(comments) < before:
        logger.info(
            "PR #%d: filtered to %d unresolved comment(s) (was %d)",
            pr_number,
            len(comments),
            before,
        )
    return comments


async def _comment_thread_state(comment: dict, host: CodeHost, repo: RepositoryRef, pr_number: int) -> bool | None:
    """Tri-state thread check: True (unresolved), False (resolved), None (lookup failed).

    Makes exactly one `_get_unresolved_comment_ids` call. The id is compared as a string
    (`_inline_id`), so int and string ids behave alike; a comment with no id returns False.
    Callers decide whether None fails open or closed.
    """
    thread_state = await _get_unresolved_comment_ids(host, repo, pr_number)
    if thread_state is None:
        return None
    inline_id = _inline_id(comment)
    if inline_id is None:
        return False
    return inline_id in thread_state.unresolved_ids


async def _comment_still_unresolved(comment: dict, host: CodeHost, repo: RepositoryRef, pr_number: int) -> bool:
    """Re-check one comment's thread resolution status right before addressing it.

    `_filter_by_unresolved` only queries resolution state once, up front, for the whole
    batch of comments in this run. Processing a batch means one backend session (plus a
    push) per comment, which can take long enough that a thread gets resolved — by a
    human, or as a side effect of an earlier comment's fix in this same run — before its
    own turn comes up later in the loop. Fails open (True) if the GraphQL check itself
    fails, matching `_filter_by_unresolved`'s policy of not blocking on a flaky API.
    """
    return await _comment_thread_state(comment, host, repo, pr_number) is not False


def _filter_already_replied(
    comments: list[dict], pr_number: int, our_login: str | None, replied_keys: set[str] | None = None
) -> list[dict]:
    if not our_login:
        return comments
    before = len(comments)
    comments = [c for c in comments if not _is_comment_already_replied(c, our_login, replied_keys)]
    if len(comments) < before:
        logger.info(
            "PR #%d: skipped %d already-replied comment(s)",
            pr_number,
            before - len(comments),
        )
    return comments


def _filter_by_plugin_prefix(comments: list[dict], pr_number: int, plugin_prefix: str | None) -> list[dict]:
    if not plugin_prefix:
        return comments
    before = len(comments)
    comments = [c for c in comments if c["type"] != "inline" or c.get("path", "").startswith(plugin_prefix + "/")]
    if len(comments) < before:
        logger.info(
            "PR #%d: filtered to %d comment(s) in subdir '%s' (was %d)",
            pr_number,
            len(comments),
            plugin_prefix,
            before,
        )
    return comments


@dataclass(frozen=True)
class _SignalledComment:
    """A PR-level issue comment our login reacted to with a rocket, due for addressing. `comment` is in the
    comments script's dict shape plus `rocket_signal`; `updated_at` is the edit version snapshotted before the
    loop and `rocket_at` the creation time of the newest rocket from our login."""

    comment: dict
    updated_at: datetime
    rocket_at: datetime


@dataclass(frozen=True)
class _SignalSnapshot:
    """Per-PR result of the signal read. `due` are the comments to address; `skip_keys` are the `_reply_key`s
    of every comment the signal path owns (signalled or already handled as a signal), which the ordinary path
    must not pick up, even when not due, or an unsuppressed bot comment would be re-addressed every run."""

    due: tuple[_SignalledComment, ...] = ()
    skip_keys: frozenset[str] = frozenset()

    @property
    def by_script_id(self) -> dict[str, _SignalledComment]:
        return {s.comment["id"]: s for s in self.due}


async def _filter_comments(
    comments: list[dict],
    pr_number: int,
    host: CodeHost,
    repo: RepositoryRef,
    our_login: str | None,
    trusted_commenters: str | list[str] = "*",
    plugin_prefix: str | None = None,
    replied_keys: set[str] | None = None,
    signals: _SignalSnapshot | None = None,
) -> list[dict]:
    signals = signals or _SignalSnapshot()
    comments = [c for c in comments if _reply_key(c) not in signals.skip_keys]
    # A rocket does not override trusted_commenters, and a signalled comment skips the replied/own-login rules.
    signalled = _filter_by_trusted_commenters([s.comment for s in signals.due], pr_number, trusted_commenters)
    comments = _filter_by_trusted_commenters(comments, pr_number, trusted_commenters)
    thread_state = await _get_unresolved_comment_ids(host, repo, pr_number)
    comments = _filter_by_unresolved(comments, pr_number, thread_state)
    selected, comments = _select_focused_review_comments(
        comments,
        pr_number,
        thread_state=thread_state,
        our_login=our_login,
        trusted_commenters=trusted_commenters,
    )
    comments = _filter_already_replied(comments, pr_number, our_login, replied_keys)
    comments = selected + comments
    comments = _filter_by_plugin_prefix(comments, pr_number, plugin_prefix)
    return comments + signalled


async def _reply_observed(
    comment: dict, host: CodeHost, repo: RepositoryRef, pr_number: int, our_login: str, since_iso: str
) -> bool:
    """Best-effort check that *some* reply attributable to this comment was posted by
    our_login. Returns True on an inconclusive API failure — this only exists to surface
    silent skips, not to police a flaky API, so it must not cry wolf."""
    ctype = comment.get("type")
    try:
        if ctype == "inline":
            threads = await host.discussion.review_threads(repo, pr_number)
            cid = str(comment.get("id"))
            return any(
                t.comments[0].id == cid
                and any(r.author is not None and r.author.login == our_login for r in t.comments[1:])
                for t in threads
                if t.comments
            )
        items = await host.discussion.comments(repo, pr_number)
    except UnsupportedCapabilityError:
        raise
    except CodeHostError:
        return True
    # "issue" and "review" comments have no reply linkage on the host — a reply just
    # lands as a plain issue comment tying nothing back to the parent.
    # Fall back to "our_login posted anything since we started this comment", which is
    # exact as long as comments are processed sequentially (they are — see the loop in
    # _process_single_pr). Host timestamps are second-precision, so use >= to avoid
    # missing a reply posted in the same second as since_iso.
    since = datetime.fromisoformat(since_iso)
    return any(c.author is not None and c.author.login == our_login and c.created_at >= since for c in items)


async def _check_reply_observed(
    comment: dict, host: CodeHost, repo: RepositoryRef, pr_number: int, our_login: str, since_iso: str
) -> bool:
    """`_reply_observed` plus a warning on a confirmed silent skip; an erroring check counts as observed."""
    cid = comment.get("id", "?")
    try:
        observed = await _reply_observed(comment, host, repo, pr_number, our_login, since_iso)
    except Exception:
        logger.debug("PR #%d comment %s: reply-observed check itself failed", pr_number, cid, exc_info=True)
        return True  # inconclusive — don't warn on a flaky check, not a confirmed skip
    if not observed:
        logger.warning(
            "PR #%d comment %s: backend finished with no commit and no reply detected — "
            "this may be a silent skip (verify manually rather than assuming it was intentional noise)",
            pr_number,
            cid,
        )
    return observed


@dataclass(frozen=True)
class _ReplyTracking:
    """Our login (for the reply-observed check), the repo slug (for recording handled comments) and the
    vibe-types checkout (for resolving knowledge files cited in a comment)."""

    our_login: str | None = None
    repo_slug: str | None = None
    # Local vibe-types checkout the knowledge-doc resolver reads from (None: the resolver's default checkout).
    vibe_types_repo: Path | None = None


async def _address_single_comment(
    comment: dict,
    pr_number: int,
    instructions_template: str,
    backend: Backend,
    wdir: str,
    repo: str,
    env: dict,
    host: CodeHost,
    repo_ref: RepositoryRef,
    pre_sha: str | None,
    opencode_dir: str | None = None,
    tracking: _ReplyTracking | None = None,
    signal: _SignalledComment | None = None,
) -> tuple[str | None, bool]:
    """Run the backend for `comment`, then return the resulting HEAD sha (or `pre_sha`
    unchanged if HEAD didn't move / couldn't be read) so the caller can pass it as the
    next comment's `pre_sha` without re-deriving it, plus whether the backend rewrote
    branch history (moved HEAD to a commit that isn't a descendant of `pre_sha`) — the
    caller must not push in that case, since it could silently discard or corrupt
    commits already on origin."""
    our_login = tracking.our_login if tracking else None
    repo_slug = tracking.repo_slug if tracking else None
    cid = comment.get("id", "?")
    ctype = comment.get("type", "?")
    author = comment.get("author", "?")
    logger.info(
        "PR #%d: processing comment (id=%s type=%s author=%s)",
        pr_number,
        cid,
        ctype,
        author,
    )
    knowledge_doc = await _resolve_knowledge_doc(
        comment, pr_number, tracking.vibe_types_repo if tracking else None, env
    )
    comment_instructions = _build_comment_instructions(
        instructions_template, comment, pr_number, repo, knowledge_doc=knowledge_doc
    )
    post_sha = pre_sha
    rewritten = False
    # Captured before the backend runs (not lazily, on-demand) because it marks the start
    # of this comment's processing window — _reply_observed's review-comment fallback
    # relies on it to exclude replies posted for earlier comments in this same PR run.
    since_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_run = False
    try:
        await backend.run(
            comment_instructions, cwd=wdir, opencode_dir=opencode_dir, context=f"PR #{pr_number} comment {cid}"
        )
        logger.info("PR #%d: comment %s — backend finished", pr_number, cid)
        clean_run = True
    except Exception:
        logger.exception("PR #%d comment %s: error", pr_number, cid)
    finally:
        post_sha = await get_head_sha(wdir, env) or pre_sha
        if pre_sha and post_sha and post_sha != pre_sha and not await _is_ancestor(pre_sha, post_sha, wdir, env):
            rewritten = True
            logger.error(
                "PR #%d comment %s: HEAD %s..%s is not a fast-forward — branch history was "
                "rewritten during this comment's backend run; earlier commit(s) may have just been discarded",
                pr_number,
                cid,
                pre_sha,
                post_sha,
            )
    made_commit = post_sha != pre_sha
    observed = True  # no check possible/needed — don't treat as a confirmed silent skip
    if our_login and not made_commit:
        observed = await _check_reply_observed(comment, host, repo_ref, pr_number, our_login, since_iso)
    # Recorded only when the run was clean AND a commit or reply was seen, so a crashed
    # attempt or a silent skip is retried next pass instead of being suppressed forever.
    # A signalled comment (handled_version given: the edit version snapshotted before the backend ran, so a
    # later edit stays newer) advances its watermark and round count in one write instead of the permanent
    # replied key, which would suppress every later round.
    if clean_run and (made_commit or observed) and repo_slug and ctype in _NON_THREADED_TYPES:
        if signal is not None:
            state.record_handled_comment(repo_slug, pr_number, _reply_key(comment), signal.updated_at, signal.rocket_at)
        else:
            state.record_replied_comment(repo_slug, pr_number, _reply_key(comment))
    return post_sha, rewritten


async def _push_branch(number: int, branch: str, wdir: str, env: dict, comment_count: int = 0) -> bool:
    """Push `branch` to origin, once per PR after the last comment has been addressed.
    Skipped (returns True, no `git push`) when `git log origin/<branch>..HEAD` succeeds and
    shows nothing ahead; if that `git log` fails the push is still attempted. Returns True
    for skip and success, False for a failed push (one attempt, no retry). `comment_count`
    is only used for the "pushed" log line."""
    measured = await _ahead_commits(branch, wdir, env)
    commit_count = 0
    commits = ""
    if measured is not None:
        commits, log_failed = measured
        if not log_failed:
            commit_count = _ahead_count(commits)
            if not commits.strip():
                return True  # git log says nothing is ahead: skip the push
            logger.info(
                "PR #%d: about to push branch %s; commits ahead of origin:\n%s",
                number,
                branch,
                commits,
            )
    push_result = await run_cmd(
        ["git", "push", "origin", branch],
        cwd=wdir,
        env=env,
        timeout=TIMEOUT_GIT,
        check=False,
    )
    if push_result.returncode == 0:
        logger.info("PR #%d: pushed %d commit(s) for %d comment(s)", number, commit_count, comment_count)
        return True
    logger.warning(
        "PR #%d: git push of branch %s failed (rc=%d): %s",
        number,
        branch,
        push_result.returncode,
        push_result.stderr.decode("utf-8", errors="replace")[:300],
    )
    return False


def _first_vibe_types_url(text: str) -> str:
    return next((u for u in extract_urls(text) if is_vibe_types_doc_url(u)), "?")


async def _resolve_knowledge_doc(comment: dict, pr_number: int, repo_path: Path | None, env: dict) -> str | None:
    """Content of the first vibe-types knowledge file cited in the comment body, or None. Never raises."""
    try:
        return await resolve_vibe_types_doc(comment["body"], repo_path=repo_path, env=env)
    except Exception:
        logger.warning(
            "PR #%d: comment %s: could not resolve vibe-types doc %s",
            pr_number,
            comment.get("id", "?"),
            _first_vibe_types_url(comment.get("body", "")),
            exc_info=True,
        )
        return None


def _build_comment_instructions(
    template: str, comment: dict, pr_number: int, repo: str, *, knowledge_doc: str | None = None
) -> str:
    ctype = comment["type"]
    lines: list[str] = [f"Type: {ctype}"]
    body = _sanitize_comment_body(comment["body"])
    nonce = secrets.token_hex(8)

    if ctype == "inline":
        lines += _inline_comment_lines(comment, body, nonce, knowledge_doc)
    elif ctype == "review":
        lines += [
            f"Comment ID: {comment['id']}",
            f"Author: @{comment['author']}",
            f"State: {comment.get('state', '')}",
            f"URL: {comment.get('url', '')}",
            "",
            COMMENT_BODY_LABEL,
            *_fence_user_content(body, nonce),
        ]
        if knowledge_doc is not None:
            lines += _knowledge_doc_lines(knowledge_doc, nonce)
    else:  # issue
        lines += _issue_comment_lines(comment, body, nonce)
        if knowledge_doc is not None:
            lines += _knowledge_doc_lines(knowledge_doc, nonce)

    detail = "\n".join(lines)
    return f"{template}\n\n---\n\n## Comment to address\n\n{detail}\n\nPR number: {pr_number}\nRepo: {repo}\n"


async def _list_prs_to_check(host: CodeHost, repo: RepositoryRef, login: str) -> list[ChangeRequest]:
    """PRs to process: ones authored by us, plus ones assigned to us (e.g. as a fix-it assignee
    on someone else's PR) — deduplicated by PR number."""
    by_number = {
        pr.number: pr
        for pr in (await _list_prs(host, repo, login, "author")) + (await _list_prs(host, repo, login, "assignee"))
    }
    return sorted(by_number.values(), key=lambda p: p.number)


async def _list_all_open_pr_numbers(host: CodeHost, repo: RepositoryRef) -> set[int] | None:
    """Numbers of every open PR in the repo, or None if the fetch failed (caller must not prune).

    An unsupported capability follows the policy of ``(address_comments, ChangeRequests.list)`` (unlisted: stop).
    """
    try:
        return {cr.number for cr in await host.change_requests.list(repo, state=ChangeRequestState.OPEN)}
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as e:
        logger.warning("Could not list open PRs for %s: %s", await host.repository.display_name(repo), e)
        return None


async def _list_prs(host: CodeHost, repo: RepositoryRef, login: str, filter_name: str) -> list[ChangeRequest]:
    """Open PRs filtered by ``filter_name`` ("author" or "assignee") = ``login``; [] when the read failed.

    An unsupported capability follows the policy of ``(address_comments, ChangeRequests.list)`` (unlisted: stop).
    """
    if not login:
        logger.warning("No login for the acting user; treating as no PRs for %s", filter_name)
        return []
    try:
        return list(await host.change_requests.list(repo, state=ChangeRequestState.OPEN, **{filter_name: login}))
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as e:
        logger.warning("Could not list PRs by %s for %s: %s", filter_name, await host.repository.display_name(repo), e)
        return []


async def _get_unresolved_comment_ids(host: CodeHost, repo: RepositoryRef, pr_number: int) -> ThreadState | None:
    """Return the `ThreadState` of the PR's review threads.
    Returns None if the thread read fails (caller should skip filtering)."""
    threads = await fetch_review_threads(host, repo, pr_number)
    if threads is None:
        return None
    ids: set[str] = set()
    minimized_ids: set[str] = set()
    for thread in threads:
        if thread.is_resolved:
            continue
        if thread.comments and thread.comments[0].is_hidden:
            minimized_ids.add(thread.comments[0].id)
        ids.update(c.id for c in thread.comments)
    logger.debug("PR #%d: %d unresolved inline comment id(s)", pr_number, len(ids))
    return ThreadState(frozenset(ids), frozenset(minimized_ids))


async def _count_threads(host: CodeHost, repo: RepositoryRef, pr_number: int) -> tuple[int, int, bool]:
    """Read the review threads and return (total_threads, unresolved, success)."""
    threads = await fetch_review_threads(host, repo, pr_number)
    if threads is None:
        logger.debug("PR #%d: reading the review threads failed", pr_number)
        return 0, 0, False
    return len(threads), sum(1 for t in threads if not t.is_resolved), True


_KNOWN_BOT_LOGINS = frozenset({"github-actions[bot]", "dependabot[bot]"})


def _is_bot_comment(comment: Comment) -> bool:
    return comment.author is not None and (comment.author.is_bot or comment.author.login in _KNOWN_BOT_LOGINS)


async def _read_issue_comments(host: CodeHost, repo: RepositoryRef, pr_number: int) -> Sequence[Comment] | None:
    """The PR-level comments, or None when the read failed. An unsupported capability stops."""
    try:
        return await host.discussion.comments(repo, pr_number)
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as e:
        logger.debug("PR #%d: reading the issue comments failed: %s", pr_number, e)
        return None


def _count_human_comments(pr_number: int, comments: Sequence[Comment]) -> int:
    human_comments = [c for c in comments if not _is_bot_comment(c)]
    logger.debug("PR #%d: %d issue comment(s), %d from humans", pr_number, len(comments), len(human_comments))
    return len(human_comments)


async def _check_human_issue_comments(host: CodeHost, repo: RepositoryRef, pr_number: int) -> bool:
    """Return True if the PR has any non-bot issue comments."""
    comments = await _read_issue_comments(host, repo, pr_number)
    return comments is not None and _count_human_comments(pr_number, comments) > 0


def _is_signal_candidate(comment: Comment, our_login: str | None) -> bool:
    """Comments whose rocket is worth reading: bot comments, and ones by our own login (which the ordinary
    path always drops). Human comments keep today's rules and cost no reactions call."""
    return _is_bot_comment(comment) or (comment.author is not None and comment.author.login == our_login)


async def _our_rocket_at(
    host: CodeHost, repo: RepositoryRef, pr_number: int, comment: Comment, our_login: str
) -> datetime | None:
    """Creation time of the newest rocket from `our_login` on `comment`, or None. A host without the reactions
    read degrades to no reactions (policy of `Site.ADDRESS_COMMENTS_REACTIONS`); any other failure is logged and
    also gives None, so the comment is dropped (fail closed). Read in every run, never cached."""

    def warn(error: CodeHostError) -> None:
        logger.warning("PR #%d comment %s: reading its reactions failed, skipping it: %s", pr_number, comment.id, error)

    reactions = await call_or(
        Site.ADDRESS_COMMENTS_REACTIONS,
        "Discussion.comment_reactions",
        lambda: host.discussion.comment_reactions(repo, comment.id),
        [],
        on_error=warn,
    )
    times = [
        r.created_at
        for r in reactions
        if r.content == "rocket" and r.reactor is not None and r.reactor.login == our_login
    ]
    return max(times, default=None)


@dataclass(frozen=True)
class _SignalVerdict:
    """What the signal path decided for one candidate: `owned` (its rocket is ours, so the ordinary path must
    leave it alone) and `due` (to address now)."""

    owned: bool = False
    due: _SignalledComment | None = None


async def _evaluate_signal(
    host: CodeHost,
    repo: RepositoryRef,
    pr_number: int,
    comment: Comment,
    our_login: str,
    repo_slug: str | None,
    trusted_commenters: str | list[str] = "*",
) -> _SignalVerdict:
    key = _issue_comment_key(comment.id)
    watermark = state.get_comment_watermark(repo_slug, pr_number, key) if repo_slug else None
    # A watermark means the signal path handled this comment before: the ordinary path must not pick it up
    # (it carries no replied key), whether or not the rocket is still there.
    owned = watermark is not None
    # Reactions are read only for a comment newer than its handled version. An unknown edit time (None) with no
    # watermark is read too, so a signalled one can be reported below; with a watermark it is never newer.
    if watermark is not None and not watermark.is_stale(comment.updated_at):
        return _SignalVerdict(owned=owned)
    # A rocket does not override trusted_commenters. Checked before the reactions read and before anything is
    # marked due, so a blocked comment is neither pending nor due and the gate cannot fire on it every poll.
    author = comment.author.login if comment.author else ""
    if not _filter_by_trusted_commenters([{"author": author}], pr_number, trusted_commenters):
        logger.debug(
            "PR #%d comment %s: author %r is not a trusted commenter, ignoring signal", pr_number, comment.id, author
        )
        return _SignalVerdict(owned=owned)
    rocket_at = await _our_rocket_at(host, repo, pr_number, comment, our_login)
    if rocket_at is None:
        return _SignalVerdict(owned=owned)
    if comment.updated_at is None:
        logger.warning(
            "PR #%d comment %s: signalled but the host reports no edit time, skipping it", pr_number, comment.id
        )
        return _SignalVerdict(owned=True)
    script_id = f"issue-comment-{comment.id}"
    if _round_cap_reached(watermark, rocket_at, pr_number, script_id):
        return _SignalVerdict(owned=True)
    dict_comment = {
        "type": "issue",
        "id": script_id,
        "author": author,
        "body": comment.body,
        "url": comment.url or "",
        "rocket_signal": True,
    }
    return _SignalVerdict(owned=True, due=_SignalledComment(dict_comment, comment.updated_at, rocket_at))


async def _signal_snapshot(
    host: CodeHost,
    repo: RepositoryRef,
    pr_number: int,
    our_login: str | None,
    repo_slug: str | None,
    trusted_commenters: str | list[str] = "*",
    comments: Sequence[Comment] | None = None,
) -> _SignalSnapshot:
    """Read the PR's comments (unless the caller already has them) and reactions once and decide which
    signalled comments are due. Empty (and no reactions call) when our login or the repo slug is unknown
    (without a slug no watermark or round count can be recorded, so the round cap would never trip) or no
    candidate comment is newer than its handled version."""
    if not our_login or not repo_slug:
        return _SignalSnapshot()
    if comments is None:
        comments = await _read_issue_comments(host, repo, pr_number)
    if not comments:
        return _SignalSnapshot()
    candidates = [c for c in comments if _is_signal_candidate(c, our_login)]
    # The reactions reads are independent, so they run concurrently.
    verdicts = await asyncio.gather(
        *(_evaluate_signal(host, repo, pr_number, c, our_login, repo_slug, trusted_commenters) for c in candidates)
    )
    due: list[_SignalledComment] = []
    skip: set[str] = set()
    for comment, verdict in zip(candidates, verdicts, strict=True):
        if verdict.owned:
            skip.add(_issue_comment_key(comment.id))
        if verdict.due:
            due.append(verdict.due)
    return _SignalSnapshot(tuple(due), frozenset(skip))


async def _has_pending_feedback(
    host: CodeHost,
    repo: RepositoryRef,
    pr_number: int,
    our_login: str | None = None,
    repo_slug: str | None = None,
    trusted_commenters: str | list[str] = "*",
    signal_snapshots: dict[int, _SignalSnapshot] | None = None,
) -> bool:
    """Whether the PR has anything to address. When the PR is pending only through a signalled comment, the
    snapshot that decided it is left in `signal_snapshots` for the selection step to reuse. Always False for the
    signal path without a repo slug: it cannot record state, so it stays disabled."""
    total_threads, total_unresolved, gql_ok = await _count_threads(host, repo, pr_number)

    if gql_ok:
        logger.debug("PR #%d: %d review thread(s), %d unresolved", pr_number, total_threads, total_unresolved)
        if total_unresolved:
            return True

    comments = await _read_issue_comments(host, repo, pr_number)
    if comments is None:
        return False
    if _count_human_comments(pr_number, comments) > 0:
        return True
    snapshot = await _signal_snapshot(host, repo, pr_number, our_login, repo_slug, trusted_commenters, comments)
    if not snapshot.due:
        return False
    if signal_snapshots is not None:
        signal_snapshots[pr_number] = snapshot
    return True
