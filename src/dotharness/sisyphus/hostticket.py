"""Write a host work item's rendered ticket to the workspace (issue #311).

The fetch and render code lives in :mod:`dotharness.code_host.ticket` (moved by #362) and is re-exported here under
the old names. This module never imports ``ticketfile`` (the ``file`` inbox) or ``intake``.
"""

from __future__ import annotations

from pathlib import Path

from dotharness.code_host.ticket import (
    HostRepository,
    HostTicketError,
    HostTicketFetcher,
    make_ticket_fetcher,
    parse_host_number,
    render_ticket,
)
from dotharness.fileio import atomic_write_text
from dotharness.sisyphus.config import SisyphusConfig, uses_host_items
from dotharness.sisyphus.runrecord import encode_item

__all__ = [
    "HostRepository",
    "HostTicketError",
    "HostTicketFetcher",
    "host_ticket_path",
    "make_ticket_fetcher",
    "normalise_host_ref",
    "parse_host_number",
    "render_ticket",
    "write_host_ticket",
]


def normalise_host_ref(config: SisyphusConfig, ref: str) -> str:
    """Canonical ``#<int>`` for host-backed trackers; ``ref`` unchanged for ``linear`` and ``file``."""
    if not uses_host_items(config.source.work_item):
        return ref
    return f"#{parse_host_number(ref)}"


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
