"""Fetch a host work item and its comments through the code host, render them to a ticket file (issue #311).

``make_ticket_fetcher`` only fetches and renders; ``write_host_ticket`` writes the file. Every failure raises
:class:`HostTicketError`, chained to the code host error when there is one; nothing falls back to agent-side retrieval.
This module never imports ``ticketfile`` (the ``file`` inbox) or ``intake``.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from dotharness.code_host import CodeHostError, Comment, Discussion, WorkItem, WorkItems
from dotharness.fileio import atomic_write_text
from dotharness.sisyphus.config import SisyphusConfig, uses_host_items
from dotharness.sisyphus.pick import HostRepository
from dotharness.sisyphus.runrecord import encode_item

HostTicketFetcher = Callable[[str], Awaitable[str]]

_REF = re.compile(r"#?(\d+)")
_LINE_BREAKS = re.compile(r"[\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029]+")


class HostTicketError(Exception):
    """A host ticket could not be referenced, fetched or located."""


def parse_host_number(ref: str) -> int:
    """The work item number of ``#<digits>`` or ``<digits>``; anything else, or a number below 1, raises."""
    match = _REF.fullmatch(ref) if isinstance(ref, str) else None
    number = int(match.group(1)) if match else 0
    if number < 1:
        raise HostTicketError(f"invalid work item reference {ref!r}: expected #<number> or <number>, number >= 1")  # noqa: TRY003
    return number


def normalise_host_ref(config: SisyphusConfig, ref: str) -> str:
    """Canonical ``#<int>`` for host-backed trackers; ``ref`` unchanged for ``linear`` and ``file``."""
    if not uses_host_items(config.source.work_item):
        return ref
    return f"#{parse_host_number(ref)}"


def _line(value: str) -> str:
    return _LINE_BREAKS.sub(" ", value).strip()


def _render_comment(comment: Comment) -> str:
    author = comment.author.login if comment.author is not None else "(unknown)"
    header = f"### {author} {comment.created_at.isoformat()}"
    if comment.author is not None and comment.author.is_bot:
        header += " [bot]"
    if comment.is_hidden:
        header += " [hidden]"
    return f"{header}\n\n{comment.body.rstrip()}"


def render_ticket(item: WorkItem, comments: Sequence[Comment]) -> str:
    """The ticket markdown (D-10). Pure: the same content gives the same bytes."""
    front = (
        "---\n"
        f"number: {item.number}\n"
        f"title: {_line(item.title)}\n"
        f"state: {item.state.value}\n"
        f"labels: {', '.join(item.labels)}\n"
        f"assignees: {', '.join(user.login for user in item.assignees)}\n"
        "---"
    )
    body = item.body.rstrip() or "(no description)"
    rendered = "\n\n".join(_render_comment(c) for c in comments) if comments else "(no comments)"
    return f"{front}\n\n{body}\n\n## Comments\n\n{rendered}".rstrip("\n") + "\n"


def make_ticket_fetcher(
    host_repository: HostRepository, work_items: WorkItems, discussion: Discussion
) -> HostTicketFetcher:
    """A fetcher: reference to rendered ticket text. ``get`` runs first; ``comments`` only when it found the item."""

    async def fetch(ref: str) -> str:
        number = parse_host_number(ref)
        try:
            repo = await host_repository.ref()
            item = await work_items.get(repo, number)
            if item is None:
                raise HostTicketError(f"no such work item {ref} in {repo.value}")  # noqa: TRY003
            comments = await discussion.comments(repo, number)
        except CodeHostError as exc:
            raise HostTicketError(f"could not fetch work item {ref}: {exc}") from exc  # noqa: TRY003
        return render_ticket(item, comments)

    return fetch


def host_ticket_path(config: SisyphusConfig, item: str) -> Path:
    """``<workspace_dir>/tickets/<encode_item(item)>.md``; an unset ``workspace_dir`` raises."""
    workspace_dir = config.project.workspace_dir
    if not workspace_dir:
        raise HostTicketError("[project].workspace_dir is not set")  # noqa: TRY003
    return Path(workspace_dir).expanduser() / "tickets" / f"{encode_item(item)}.md"


def write_host_ticket(config: SisyphusConfig, item: str, text: str) -> Path:
    """Write ``text`` atomically to :func:`host_ticket_path`; returns the path."""
    path = host_ticket_path(config, item)
    atomic_write_text(path, text, suffix=".md.tmp")
    return path
