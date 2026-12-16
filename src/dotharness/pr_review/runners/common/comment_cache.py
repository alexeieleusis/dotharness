import json
import logging
import tempfile
from collections.abc import Sequence
from pathlib import Path

from dotharness.code_host import ReviewThread
from dotharness.code_host.reference import PR_COMMENTS_SCRIPT
from dotharness.pr_review.runners.common.markers import FOCUSED_REVIEW_MARKER
from dotharness.pr_review.runners.common.process import run_cmd

logger = logging.getLogger(__name__)

TIMEOUT_FETCH_COMMENTS = 120


PR_COMMENTS_SCRIPT_PATH = PR_COMMENTS_SCRIPT
"""The reference host's script. Runners ask the active host (``host.discussion.comments_script()``); this is the default."""


async def fetch_pr_comments(pr_number: int, script_path: Path, wdir: str, env: dict) -> list[dict]:
    """Run scripts/pr-comments.py fetch for pr_number and return its cached comments.

    Returns a flat list of dicts, each tagged with a "type" key ("inline", "review", or
    "issue"). Issue comments whose author ends in "[bot]" are excluded; inline and review comments are not. That
    holds for the "[bot]" suffix only (other bot accounts pass through), and a bot comment our login reacted to with
    a rocket arrives by another path (the address_comments runner's signal path, from typed host comments), not
    from this fetch.
    """
    # A per-call temp file (not the shared ~/.harness/cache/pr-<n>-comments.json, which has no repo
    # component) so concurrent runs on different repos with the same PR number can't read each other's data.
    with tempfile.TemporaryDirectory(prefix="harness-pr-comments-") as tmp_dir:
        output_file = Path(tmp_dir) / "comments.json"
        result = await run_cmd(
            ["python3", str(script_path), "fetch", "--pr", str(pr_number), "--output", str(output_file)],
            cwd=wdir,
            env=env,
            timeout=TIMEOUT_FETCH_COMMENTS,
            check=False,
        )
        if result.returncode != 0:
            logger.warning("PR #%d: failed to fetch comments: %s", pr_number, result.stderr)
            return []

        if not output_file.exists():
            logger.warning("PR #%d: comments output file not found after fetch", pr_number)
            return []

        data = json.loads(output_file.read_text(encoding="utf-8"))
    comments: list[dict] = []

    for c in data.get("inline_comments", []):
        comments.append({"type": "inline", **c})

    for c in data.get("review_comments", []):
        comments.append({"type": "review", **c})

    for c in data.get("issue_comments", []):
        author = c.get("author", "")
        if not author.endswith("[bot]"):
            comments.append({"type": "issue", **c})

    logger.debug(
        "PR #%d: cache has %d inline / %d review / %d issue comment(s); %d actionable total",
        pr_number,
        len(data.get("inline_comments", [])),
        len(data.get("review_comments", [])),
        len(data.get("issue_comments", [])),
        len(comments),
    )
    return comments


def merge_thread_state(comments: list[dict], threads: Sequence[ReviewThread]) -> None:
    """Add thread_id, thread_resolved and is_minimized to each inline comment that is the
    root comment of one of `threads` (matched on the host comment id, which is the id the
    comments cache carries). Mutates the comment dicts in place. Other comments, and
    threads whose root is not in `comments`, are left alone. No node_id is set: the host
    comment id is not a GraphQL node id, so the prompt shows "?" and skips that mutation."""
    by_root = {t.comments[0].id: (t, t.comments[0]) for t in threads if t.comments}
    for comment in comments:
        if comment.get("type") != "inline":
            continue
        found = by_root.get(str(comment.get("id")))
        if found is None:
            continue
        thread, root = found
        comment["thread_id"] = thread.id
        comment["thread_resolved"] = thread.is_resolved
        comment["is_minimized"] = root.is_hidden


def find_reply_with_marker(comment: dict, marker: str = FOCUSED_REVIEW_MARKER) -> dict | None:
    """Return the first reply on `comment` whose body contains `marker`, or None."""
    for reply in comment.get("replies") or []:
        if marker in reply.get("body", ""):
            return reply
    return None


def find_last_reply_if_marked(comment: dict, marker: str = FOCUSED_REVIEW_MARKER) -> dict | None:
    """Return `comment`'s LAST reply if it carries `marker`, or None.

    Deliberately last-reply-only, unlike `find_reply_with_marker`'s first-match scan: once
    anything is posted after the marker reply (our own completion note, a further human
    comment), the thread is no longer gated — checking the last reply is what lets an
    addressed thread stop re-triggering.
    """
    replies = comment.get("replies") or []
    if replies and marker in replies[-1].get("body", ""):
        return replies[-1]
    return None
