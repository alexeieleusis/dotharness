import logging
import re

from dotharness.pr_review.runners.common.process import TIMEOUT_GIT, run_cmd

logger = logging.getLogger(__name__)


async def get_head_sha(wdir: str, env: dict) -> str:
    result = await run_cmd(["git", "rev-parse", "HEAD"], cwd=wdir, env=env, timeout=TIMEOUT_GIT, check=False)
    if result.returncode != 0:
        return ""
    return result.stdout.decode("utf-8").strip()


async def is_ancestor(candidate_sha: str, descendant_sha: str, wdir: str, env: dict) -> bool:
    result = await run_cmd(
        ["git", "merge-base", "--is-ancestor", candidate_sha, descendant_sha],
        cwd=wdir,
        env=env,
        timeout=TIMEOUT_GIT,
        check=False,
    )
    return result.returncode == 0


async def get_changed_files(
    base_branch: str, wdir: str, env: dict, expected_sha: str = "", *, rev_range: str | None = None
) -> list[str]:
    """Names of files changed in the review range. ``rev_range`` overrides the default
    ``origin/{base_branch}...HEAD`` (local-review passes ``<merge_base>..HEAD``)."""
    if expected_sha:
        actual = await get_head_sha(wdir, env)
        if actual and actual != expected_sha:
            logger.warning("get_changed_files: local HEAD %s differs from expected %s", actual, expected_sha)
    result = await run_cmd(
        ["git", "diff", "--name-only", rev_range or f"origin/{base_branch}...HEAD"],
        cwd=wdir,
        env=env,
        timeout=TIMEOUT_GIT,
        check=False,
    )
    if result.returncode != 0:
        logger.error(
            "get_changed_files failed (exit %d): %s",
            result.returncode,
            result.stderr.decode("utf-8", errors="replace")[:500],
        )
        return []
    return [f for f in result.stdout.decode("utf-8").splitlines() if f.strip()]


async def get_file_diff(file_path: str, base_branch: str, wdir: str, env: dict, *, rev_range: str | None = None) -> str:
    """Per-file diff. ``rev_range`` overrides the default ``origin/{base_branch}...HEAD``;
    it is split on whitespace into separate git arguments (local-review passes
    ``"<merge_base> HEAD"``)."""
    range_args = rev_range.split() if rev_range else [f"origin/{base_branch}...HEAD"]
    result = await run_cmd(
        ["git", "diff", *range_args, "--", file_path],
        cwd=wdir,
        env=env,
        timeout=TIMEOUT_GIT,
        check=False,
    )
    if result.returncode != 0:
        return ""
    return result.stdout.decode("utf-8")


# A unified-diff hunk header. git omits a side's line count when it is 1, so each count
# is optional (e.g. `@@ -5 +5,2 @@` means old line 5 only, new lines 5-6).
HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def commentable_lines(diff: str) -> set[int]:
    """New-side line numbers of a single-file diff: added and context lines of every hunk. Removed lines and
    anything outside a hunk (file headers, "\\ No newline" markers) are not commentable. Empty diff gives an empty set."""
    lines: set[int] = set()
    new_line = 0
    in_hunk = False
    # Git only ends a line at "\n"; str.splitlines() would also split on \x0c, \u2028, etc.
    diff_lines = diff.split("\n")
    if diff_lines and diff_lines[-1] == "":  # the trailing newline leaves an empty last element
        diff_lines.pop()
    for raw in diff_lines:
        if raw.startswith("diff --git "):
            in_hunk = False
            continue
        match = HUNK_HEADER_RE.match(raw)
        if match:
            new_line = int(match.group(3))
            in_hunk = True
            continue
        if not in_hunk or not raw:
            if in_hunk and not raw:  # a context line whose leading space was stripped
                lines.add(new_line)
                new_line += 1
            continue
        marker = raw[0]
        if marker in "+ ":
            lines.add(new_line)
            new_line += 1
    return lines


async def get_commentable_lines(
    file_path: str, base_branch: str, wdir: str, env: dict, *, rev_range: str | None = None
) -> set[int]:
    """Commentable new-side lines of ``file_path`` in the review range; empty when there is no diff."""
    return commentable_lines(await get_file_diff(file_path, base_branch, wdir, env, rev_range=rev_range))
