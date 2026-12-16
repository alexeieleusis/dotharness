import asyncio
import logging
import os
import subprocess

from dotharness.pr_review.runners.common.git_errors import FatalGitError, IdentifiedGitFailure
from dotharness.pr_review.runners.common.process import TIMEOUT_GIT, run_cmd

logger = logging.getLogger(__name__)


# -- Git failure model -------------------------------------------------------------------------------------


async def reraise_git_failure_if_clean(exc: FatalGitError, wdir: str, env: dict, original_sha: str) -> None:
    """Clean the working tree after a git failure; raise the right error for the PR loop.

    Raises :class:`IdentifiedGitFailure` (loop may continue) when the cleanup succeeded and the
    tree probes clean, otherwise re-raises ``exc`` (loop must stop). Call from an ``except`` block.
    """
    cleaned = await git_clean_working_dir(wdir, env, original_sha)
    if cleaned and await git_is_dirty(wdir, env) is False:
        raise IdentifiedGitFailure(str(exc)) from exc
    raise exc


# -- Git working-tree mutation (checkout, restore, clean, rebase) --------------------------------------------


async def git_detach_and_record(cwd: str, env: dict) -> str:
    try:
        await run_cmd(
            ["git", "checkout", "--recurse-submodules", "--detach", "HEAD"], cwd=cwd, env=env, timeout=TIMEOUT_GIT
        )
        result = await run_cmd(["git", "rev-parse", "HEAD"], cwd=cwd, env=env, timeout=TIMEOUT_GIT)
        return result.stdout.decode("utf-8").strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        raise FatalGitError(f"git detach failed: {e}") from e  # noqa: TRY003


async def git_fetch_and_checkout(branch: str, cwd: str, env: dict) -> None:
    try:
        await run_cmd(["git", "fetch", "origin"], cwd=cwd, env=env, timeout=TIMEOUT_GIT)
        await git_clean_if_dirty(cwd, env)
        await run_cmd(
            ["git", "checkout", "--recurse-submodules", "-B", branch, f"origin/{branch}"],
            cwd=cwd,
            env=env,
            timeout=TIMEOUT_GIT,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        if e.stdout:
            logger.exception("git checkout stdout: %s", e.stdout.decode("utf-8", errors="replace"))
        if e.stderr:
            logger.exception("git checkout stderr: %s", e.stderr.decode("utf-8", errors="replace"))
        raise FatalGitError(f"git checkout {branch} failed: {e}") from e  # noqa: TRY003


async def git_restore(original_sha: str, branch: str, cwd: str, env: dict, *, pr_number: int | None = None) -> None:
    """Restore the checkout; cancellation-safe: a CancelledError lets the restore finish, then re-raises.

    `pr_number`, when given, is named in the recovery-ref log so a human can tie the ref to its PR."""
    task = asyncio.ensure_future(_git_restore_impl(original_sha, branch, cwd, env, pr_number))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task])
        raise


async def _rebase_in_progress(cwd: str, env: dict) -> bool:
    """True when ``rebase-merge`` or ``rebase-apply`` exists in the git dir (worktree-aware via ``--git-path``)."""
    for name in ("rebase-merge", "rebase-apply"):
        result = await run_cmd(
            ["git", "rev-parse", "--git-path", name], cwd=cwd, env=env, timeout=TIMEOUT_GIT, check=False
        )
        if result.returncode != 0:
            continue
        path = result.stdout.decode("utf-8").strip()
        if path and os.path.exists(os.path.join(cwd, path)):  # an absolute ``path`` wins the join
            return True
    return False


async def git_abort_rebase(cwd: str, env: dict, *, only_if_in_progress: bool = False) -> None:
    """``git rebase --abort``; never raises (callers carry on whether or not the abort applied).

    With ``only_if_in_progress`` the abort is skipped unless a rebase is actually underway.
    """
    try:
        if only_if_in_progress:
            if not await _rebase_in_progress(cwd, env):
                return
            logger.warning("a rebase is in progress in %s; aborting it", cwd)
        result = await run_cmd(["git", "rebase", "--abort"], cwd=cwd, env=env, timeout=TIMEOUT_GIT, check=False)
        if result.returncode != 0:
            logger.warning(
                "git rebase --abort failed (exit %s): %s",
                result.returncode,
                result.stderr.decode("utf-8", errors="replace").strip(),
            )
    except Exception:
        logger.exception("could not check for or abort a rebase in progress")


async def _git_restore_impl(original_sha: str, branch: str, cwd: str, env: dict, pr_number: int | None = None) -> None:
    await git_abort_rebase(cwd, env, only_if_in_progress=True)
    preserved = True
    if branch:
        try:
            await _preserve_unpushed_commits(branch, cwd, env, pr_number)
        except Exception:
            # Preservation failing (timeout, OSError, ...) must not leave the checkout on the
            # PR branch: still attempt the checkout, but keep the branch so no work is lost.
            preserved = False
            logger.exception("git_restore: could not preserve unpushed commits on %s; keeping the local branch", branch)
    try:
        await run_cmd(
            ["git", "checkout", "--recurse-submodules", "-f", original_sha],
            cwd=cwd,
            env=env,
            timeout=TIMEOUT_GIT,
            check=False,
        )
        if branch and preserved:
            await run_cmd(["git", "branch", "-D", branch], cwd=cwd, env=env, timeout=TIMEOUT_GIT, check=False)
    except Exception:
        logger.exception("git restore failed")


async def git_clean_working_dir(cwd: str, env: dict, sha: str | None = None) -> bool:
    """Failure-path clean: remove untracked, non-ignored debris from ``cwd``; cancellation-safe.

    With ``sha``, first ``git checkout --recurse-submodules -f <sha>``. Then a ``git clean -fdn`` dry run (its
    listing is logged at WARNING) and the real ``git clean -fd``. Never raises; returns True only when the
    ``-f`` checkout (when ``sha`` is given) and the real clean both succeeded. Callers decide when to run it; ``_git_restore_impl`` does not.
    """
    task = asyncio.ensure_future(_git_clean_working_dir_impl(cwd, env, sha))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task])
        raise


def _first_line(data: bytes | None) -> str:
    text = (data or b"").decode("utf-8", errors="replace").strip()
    return text.splitlines()[0] if text else ""


async def _git_clean_working_dir_impl(cwd: str, env: dict, sha: str | None) -> bool:
    checkout_ok = True
    if sha:
        try:
            result = await run_cmd(
                ["git", "checkout", "--recurse-submodules", "-f", sha],
                cwd=cwd,
                env=env,
                timeout=TIMEOUT_GIT,
                check=False,
            )
            if result.returncode != 0:
                checkout_ok = False
                logger.warning("git_clean: checkout -f %s failed: %s", sha, _first_line(result.stderr))
        except Exception:
            checkout_ok = False
            logger.exception("git_clean: checkout -f %s failed", sha)
    try:
        dry = await run_cmd(["git", "clean", "-fdn"], cwd=cwd, env=env, timeout=TIMEOUT_GIT, check=False)
        if dry.returncode != 0:
            logger.warning("git_clean: dry run failed: %s", _first_line(dry.stderr))
        else:
            listing = dry.stdout.decode("utf-8", errors="replace").strip()
            if listing:
                logger.warning("git_clean: removing untracked paths from %s: %s", cwd, "; ".join(listing.splitlines()))
    except Exception:
        logger.exception("git_clean: dry run failed")
    try:
        result = await run_cmd(["git", "clean", "-fd"], cwd=cwd, env=env, timeout=TIMEOUT_GIT, check=False)
    except Exception:
        logger.exception("git_clean: git clean -fd failed")
        return False
    if result.returncode != 0:
        logger.warning("git_clean: git clean -fd failed: %s", _first_line(result.stderr))
        return False
    return checkout_ok


async def git_is_dirty(cwd: str, env: dict) -> bool | None:
    """True when ``git status --porcelain`` lists anything, False when empty, None when the probe failed."""
    try:
        result = await run_cmd(["git", "status", "--porcelain"], cwd=cwd, env=env, timeout=TIMEOUT_GIT, check=False)
    except Exception:
        logger.exception("git_is_dirty: git status failed")
        return None
    if result.returncode != 0:
        logger.warning("git_is_dirty: git status failed: %s", _first_line(result.stderr))
        return None
    return bool(result.stdout.strip())


async def git_clean_if_dirty(cwd: str, env: dict) -> None:
    """Pre-checkout step: clean untracked files only when the tree is dirty. Never raises.

    A failed probe is logged and the checkout proceeds; its own error path handles real failures.
    """
    dirty = await git_is_dirty(cwd, env)
    if dirty is None:
        logger.warning("git_clean_if_dirty: could not probe %s; proceeding to checkout", cwd)
    elif dirty:
        await git_clean_working_dir(cwd, env)


async def _preserve_unpushed_commits(branch: str, cwd: str, env: dict, pr_number: int | None = None) -> None:
    """Before `git_restore` force-checks-out elsewhere and deletes the local `branch`,
    save any commit(s) on it that origin/`branch` doesn't have under a recovery ref.

    Normally every commit on `branch` has already been pushed by the time we get here.
    But a backend run can rewrite history mid-run (see address_comments's fast-forward
    check) or a push can simply fail, leaving local-only commits. Deleting the branch in
    that state would silently destroy that work with no trace it ever existed."""
    head_result = await run_cmd(["git", "rev-parse", branch], cwd=cwd, env=env, timeout=TIMEOUT_GIT, check=False)
    if head_result.returncode != 0:
        return
    branch_sha = head_result.stdout.decode("utf-8", errors="replace").strip()
    is_pushed = await run_cmd(
        ["git", "merge-base", "--is-ancestor", branch_sha, f"origin/{branch}"],
        cwd=cwd,
        env=env,
        timeout=TIMEOUT_GIT,
        check=False,
    )
    if is_pushed.returncode == 0:
        return
    recovery_ref = f"refs/harness-recovery/{branch}-{branch_sha[:12]}"
    save_result = await run_cmd(
        ["git", "update-ref", recovery_ref, branch_sha], cwd=cwd, env=env, timeout=TIMEOUT_GIT, check=False
    )
    if save_result.returncode == 0:
        pr_label = f"PR #{pr_number}: " if pr_number is not None else ""
        logger.warning(
            "%sgit_restore: %s (%s) is not on origin/%s; preserved it at %s before deleting the local branch",
            pr_label,
            branch,
            branch_sha,
            branch,
            recovery_ref,
        )
    else:
        logger.error(
            "git_restore: %s has unpushed commit(s) at %s that could NOT be preserved under a recovery ref "
            "— keeping the local branch so they are not lost",
            branch,
            branch_sha,
        )
        raise RuntimeError(f"could not save recovery ref {recovery_ref} for {branch}")  # noqa: TRY003
