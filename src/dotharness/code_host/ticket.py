"""Fetch a host work item and its comments through the code host and render them as a ticket (issue #311, moved by #362).

``make_ticket_fetcher`` only fetches and renders. Every failure raises :class:`HostTicketError`, chained to the code host
error when there is one; nothing falls back to agent-side retrieval. Only code host capabilities are used: this module
imports nothing from ``sisyphus`` or ``spec_prism_flow``.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence

from dotharness.code_host.errors import CodeHostError
from dotharness.code_host.interfaces import CodeHost, Discussion, WorkItems
from dotharness.code_host.models import Comment, RepositoryRef, WorkItem


class HostRepository:
    """One lazily resolved :class:`RepositoryRef` for the clone; the consumer contracts take no ref."""

    def __init__(self, host: CodeHost) -> None:
        self.host = host
        self._ref: RepositoryRef | None = None

    async def ref(self) -> RepositoryRef:
        if self._ref is None:
            self._ref = await self.host.repository.current()
        return self._ref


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
