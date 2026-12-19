"""Refine work items on a code host: selection, markers, backup comment, body update, label removal, dry run.

The prompt build, agent call and output validation are host-independent and live in ``refine_agent``.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from dotharness.code_host import CodeHost, UnsupportedCapabilityError
from dotharness.code_host.declarations import UPDATE_BODY, WORK_ITEM_POST_COMMENT
from dotharness.code_host.models import Comment, RepositoryRef, WorkItem
from dotharness.language import DEFAULT_LANGUAGE
from dotharness.spec_prism_flow.refine_agent import (
    RefineAgentError,
    UntrustedItemText,
    fit_refine_prompt,
    run_refine_agent,
    validate_refined_output,
)

logger = logging.getLogger(__name__)

REFINE_ATTEMPTS = 2  # one retry, only for a validation failure; each attempt gets the full agent timeout

PROCESSED_MARKER = "<!-- spec-prism-flow:refine-work-item:processed -->"
BACKUP_MARKER = "<!-- spec-prism-flow:refine-work-item:backup -->"
FAILURE_MARKER = "<!-- spec-prism-flow:refine-work-item:failed -->"
EMPTY_BODY_NOTE = "(The original body was empty.)"


class Outcome(Enum):
    REFINED = "refined"
    SKIPPED = "skipped"
    FAILED = "failed"
    DRY_RUN = "dry-run ok"


@dataclass(frozen=True)
class ItemResult:
    """One line per item: ``reason`` holds only fixed words, exception type names and heading titles."""

    number: int
    outcome: Outcome
    reason: str = ""

    def line(self) -> str:
        return f"#{self.number}: {self.outcome.value}" + (f" ({self.reason})" if self.reason else "")


def _comment_author(comment: Comment) -> str:
    return comment.author.login if comment.author is not None else "(unknown)"


def _is_own_comment(comment: Comment) -> bool:
    return BACKUP_MARKER in comment.body or FAILURE_MARKER in comment.body


def _has_failure_marker(comments: Sequence[Comment]) -> bool:
    # A backup comment holds the old body verbatim, so it never counts as a failure marker.
    return any(FAILURE_MARKER in c.body and BACKUP_MARKER not in c.body for c in comments)


def _render_comments(comments: Sequence[Comment]) -> list[str]:
    ordered = sorted((c for c in comments if not _is_own_comment(c)), key=lambda c: c.created_at)
    return [f"{_comment_author(c)} {c.created_at.isoformat()}\n\n{c.body.rstrip()}" for c in ordered]


def backup_comment_text(number: int, body: str) -> str:
    original = body if body.strip() else EMPTY_BODY_NOTE
    return f"{BACKUP_MARKER}\n\nBackup of the original body of work item #{number} before refinement:\n\n{original}"


def refined_body(document: str) -> str:
    return f"{document.rstrip()}\n\n{PROCESSED_MARKER}"


async def _record_failure(host: CodeHost, repo: RepositoryRef, number: int, reason: str) -> None:
    """Failure marker (D-19): a comment on the item. Clear it by deleting that comment. Never raises."""
    text = f"{FAILURE_MARKER}\n\nrefine-work-item failed: {reason}. Delete this comment to allow a retry."
    try:
        await host.work_items.post_comment(repo, number, text)
    except Exception as exc:
        logger.warning("refine work item #%d: could not record failure marker: %s", number, type(exc).__name__)


async def _remove_label(host: CodeHost, repo: RepositoryRef, number: int, label: str) -> None:
    try:
        await host.work_items.remove_label(repo, number, label)
    except UnsupportedCapabilityError:
        logger.warning("refine work item #%d: host cannot remove labels; selection label stays", number)
    except Exception as exc:
        logger.warning("refine work item #%d: could not remove selection label: %s", number, type(exc).__name__)


async def refine_item(
    host: CodeHost,
    repo: RepositoryRef,
    number: int,
    *,
    template_text: str,
    label: str,
    backend: str,
    checkout_path: Path | None,
    target_language: str = DEFAULT_LANGUAGE,
    dry_run: bool = False,
) -> ItemResult:
    """Refine one item (FR-19). Never raises for an item-level problem; the result carries the outcome."""
    result = await _refine_item(
        host, repo, number, template_text, label, backend, checkout_path, target_language, dry_run
    )
    logger.info(
        "refine work item #%d: %s%s", number, result.outcome.value, f" ({result.reason})" if result.reason else ""
    )
    return result


async def _generate(
    host: CodeHost,
    item: WorkItem,
    comments: Sequence[Comment],
    template_text: str,
    backend: str,
    checkout_path: Path | None,
    target_language: str,
) -> tuple[str, str | None]:
    """Steps 2-4 plus the limit check (FR-30): the new body and ``None``, or ``""`` and the failure reason.

    A validation failure is retried once with the same prompt (built once); the reason comes from the last attempt.
    Agent errors, other exceptions and the host-limit check are never retried."""
    try:
        prompt = fit_refine_prompt(
            template_text,
            UntrustedItemText(item.title, item.body, _render_comments(comments)),
            grounded=checkout_path is not None,
            target_language=target_language,
        )
    except Exception as exc:
        return "", f"agent step failed: {type(exc).__name__}"
    output = ""
    for attempt in range(1, REFINE_ATTEMPTS + 1):
        if attempt > 1:
            logger.info(
                "refine work item #%d: validation failed, retrying (attempt %d of %d)",
                item.number,
                attempt,
                REFINE_ATTEMPTS,
            )
        try:
            output = await run_refine_agent(
                backend, prompt, checkout_path=checkout_path, target_language=target_language
            )
        except RefineAgentError as exc:
            return "", f"agent failed: {exc}"
        except Exception as exc:
            return "", f"agent step failed: {type(exc).__name__}"
        validation = validate_refined_output(output, language=target_language)
        if validation.ok:
            break
        if attempt == REFINE_ATTEMPTS:
            return "", validation.reason
    new_body = refined_body(output)
    limit = host.declaration.limits.max_work_item_body_chars
    if len(new_body) > limit:
        return "", f"refined body over the host limit of {limit} characters"
    return new_body, None


async def _write_back(host: CodeHost, repo: RepositoryRef, item: WorkItem, new_body: str, label: str) -> ItemResult:
    """Steps 5-7: re-check the body, backup comment, then (only if it was posted) the body, then the label.

    ``item`` is the snapshot the prompt was built from. The agent can run for a long time, so the item is fetched again
    just before writing: if its body changed meanwhile (or is already processed) nothing is written, so a concurrent
    edit is never overwritten without a backup."""
    number = item.number
    try:
        current = await host.work_items.get(repo, number)
    except Exception as exc:
        return ItemResult(number, Outcome.FAILED, f"re-fetch before write failed: {type(exc).__name__}")
    if current is None:
        return ItemResult(number, Outcome.FAILED, "work item not found before write")
    if PROCESSED_MARKER in current.body:
        return ItemResult(number, Outcome.SKIPPED, "already processed during the run")
    if current.body != item.body:
        return ItemResult(number, Outcome.SKIPPED, "body changed during the run; nothing written")
    try:
        await host.work_items.post_comment(repo, number, backup_comment_text(number, current.body))
    except Exception as exc:
        reason = f"backup comment failed: {type(exc).__name__}"
        await _record_failure(host, repo, number, reason)
        return ItemResult(number, Outcome.FAILED, reason)
    try:
        await host.work_items.update_body(repo, number, new_body)
    except Exception as exc:
        reason = f"body update failed after backup: {type(exc).__name__}"
        await _record_failure(host, repo, number, reason)
        return ItemResult(number, Outcome.FAILED, reason)
    await _remove_label(host, repo, number, label)
    return ItemResult(number, Outcome.REFINED)


async def _refine_item(
    host: CodeHost,
    repo: RepositoryRef,
    number: int,
    template_text: str,
    label: str,
    backend: str,
    checkout_path: Path | None,
    target_language: str,
    dry_run: bool,
) -> ItemResult:
    try:
        item = await host.work_items.get(repo, number)
        if item is None:
            return ItemResult(number, Outcome.FAILED, "work item not found")
        comments = await host.discussion.comments(repo, number)
    except Exception as exc:
        return ItemResult(number, Outcome.FAILED, f"fetch failed: {type(exc).__name__}")
    if PROCESSED_MARKER in item.body:
        return ItemResult(number, Outcome.SKIPPED, "already processed")
    if _has_failure_marker(comments):
        return ItemResult(number, Outcome.SKIPPED, "failure marker present")

    new_body, failed_reason = await _generate(
        host, item, comments, template_text, backend, checkout_path, target_language
    )
    if failed_reason is not None:
        if not dry_run:
            await _record_failure(host, repo, number, failed_reason)
        return ItemResult(number, Outcome.FAILED, failed_reason)
    if dry_run:
        return ItemResult(number, Outcome.DRY_RUN)
    return await _write_back(host, repo, item, new_body, label)


def unsupported_operations(host: CodeHost) -> list[str]:
    """The write operations the pipeline needs that this host does not support."""
    return [op for op in (WORK_ITEM_POST_COMMENT, UPDATE_BODY) if not host.declaration.supports_operation(op)]


async def select_items(host: CodeHost, repo: RepositoryRef, label: str) -> list[int]:
    """Numbers of open items carrying ``label``. ``list_open`` is bounded by the host (documented limitation)."""
    return [w.number for w in await host.work_items.list_open(repo, label=label)]


async def refine_items(
    host: CodeHost,
    repo: RepositoryRef,
    numbers: Sequence[int],
    *,
    template_text: str,
    label: str,
    backend: str,
    checkout_path: Path | None,
    target_language: str = DEFAULT_LANGUAGE,
    dry_run: bool = False,
) -> list[ItemResult]:
    """Run ``refine_item`` for each number in order; one failure does not stop the others (FR-20)."""
    results = []
    for number in numbers:
        try:
            results.append(
                await refine_item(
                    host,
                    repo,
                    number,
                    template_text=template_text,
                    label=label,
                    backend=backend,
                    checkout_path=checkout_path,
                    target_language=target_language,
                    dry_run=dry_run,
                )
            )
        except Exception as exc:
            results.append(ItemResult(number, Outcome.FAILED, f"unexpected error: {type(exc).__name__}"))
    return results
