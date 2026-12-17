"""Host ticket fetch, render and write: InMemoryCodeHost only, no real host."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from dotharness.code_host import (
    AuthenticationError,
    Capability,
    CodeHostError,
    CodeHostTimeoutError,
    UnsupportedCapabilityError,
)
from dotharness.code_host.testing import InMemoryCodeHost
from dotharness.sisyphus.config import ProjectConfig, SisyphusConfig, SourceConfig, WorkItemSource
from dotharness.sisyphus.hostticket import (
    HostTicketError,
    host_ticket_path,
    make_ticket_fetcher,
    normalise_host_ref,
    parse_host_number,
    render_ticket,
    write_host_ticket,
)
from dotharness.sisyphus.pick import HostRepository
from dotharness.sisyphus.runrecord import encode_item

TOKEN = "tok-3f9a1c7e-unique-secret"  # noqa: S105


def seeded(host: InMemoryCodeHost, **kw: object):
    ref = asyncio.run(host.code_host().repository.current())
    item = host.add_work_item(
        ref, title="Fix it", body="Body text\n\n", labels=["bug", "sisyphus"], assignees=["me"], number=147
    )
    host.add_change_request(ref, head_reference="x", number=147)
    return ref, item


def fetcher(host: InMemoryCodeHost):
    ch = host.code_host()
    return make_ticket_fetcher(HostRepository(ch), ch.work_items, ch.discussion)


def fetch(host: InMemoryCodeHost, ref: str = "#147") -> str:
    return asyncio.run(fetcher(host)(ref))


def cfg(workspace: str | None, kind: str | None = None) -> SisyphusConfig:
    wi = WorkItemSource(kind=kind) if kind else None
    return SisyphusConfig(project=ProjectConfig(workspace_dir=workspace), source=SourceConfig(work_item=wi))


def test_found_item_with_comments_in_host_order() -> None:
    host = InMemoryCodeHost(token=TOKEN)
    ref, _ = seeded(host)
    host.add_comment(ref, 147, author="alice", body="first\n")
    host.add_comment(ref, 147, author="dependabot", body="second")
    c3 = host.add_comment(ref, 147, author="carol", body="third")
    # Make the second bot and the third hidden through replacement of stored comments.
    from dataclasses import replace

    from dotharness.code_host import User

    stored = host._comments[ref][147]
    stored[1] = replace(stored[1], author=User("dependabot", is_bot=True))
    stored[2] = replace(c3, is_hidden=True)
    text = fetch(host)
    assert text.startswith(
        "---\nnumber: 147\ntitle: Fix it\nstate: open\nlabels: bug, sisyphus\nassignees: me\n---\n\nBody text\n\n## Comments\n\n### alice "
    )
    assert text.index("### alice") < text.index("### dependabot") < text.index("### carol")
    assert "[bot]" in text.split("### dependabot")[1].split("\n")[0]
    assert text.split("### carol")[1].split("\n")[0].endswith("[hidden]")
    assert text.endswith("third\n") and not text.endswith("\n\n")
    assert "first\n\n### dependabot" in text


def test_missing_item_raises_naming_ref_and_repository() -> None:
    host = InMemoryCodeHost(repository="acme/widgets")
    with pytest.raises(HostTicketError, match=r"no such work item #9 in acme/widgets"):
        fetch(host, "#9")


@pytest.mark.parametrize(
    "error",
    [CodeHostTimeoutError("slow"), AuthenticationError("denied"), UnsupportedCapabilityError("no", capability="x")],
)
@pytest.mark.parametrize("operation", ["WorkItems.get", "Discussion.comments"])
def test_code_host_errors_are_wrapped(error: CodeHostError, operation: str) -> None:
    host = InMemoryCodeHost()
    seeded(host)
    host.fail_next(operation, error)
    with pytest.raises(HostTicketError, match="could not fetch work item #147") as info:
        fetch(host)
    assert info.value.__cause__ is error


def test_no_discussion_capability_wraps_after_get() -> None:
    host = InMemoryCodeHost(capabilities=frozenset(Capability) - {Capability.DISCUSSION})
    seeded(host)
    with pytest.raises(HostTicketError) as info:
        fetch(host)
    assert isinstance(info.value.__cause__, UnsupportedCapabilityError)
    assert [c.operation for c in host.calls if c.operation.startswith(("WorkItems.get", "Discussion"))][:1] == [
        "WorkItems.get"
    ]


def test_comments_not_called_when_get_fails() -> None:
    host = InMemoryCodeHost()
    seeded(host)
    host.fail_always("WorkItems.get", CodeHostTimeoutError("slow"))
    with pytest.raises(HostTicketError):
        fetch(host)
    assert not any(c.operation == "Discussion.comments" for c in host.calls)


@pytest.mark.parametrize("bad", ["abc", "#", "#0", "0", "1.5", "#1x", "", "##1", " 1"])
def test_bad_references_raise_naming_them(bad: str) -> None:
    with pytest.raises(HostTicketError, match="invalid work item reference"):
        parse_host_number(bad)
    with pytest.raises(HostTicketError, match="invalid work item reference"):
        normalise_host_ref(cfg("/w"), bad)


def test_good_references_normalise() -> None:
    for ref in ("147", "#147", "#0147"):
        assert parse_host_number(ref) == 147
        assert normalise_host_ref(cfg("/w"), ref) == "#147"
        assert normalise_host_ref(cfg("/w", "github"), ref) == "#147"
        assert normalise_host_ref(cfg("/w", "host"), ref) == "#147"
    assert normalise_host_ref(cfg("/w", "linear"), "ENG-1") == "ENG-1"
    assert normalise_host_ref(cfg("/w", "file"), "#x y") == "#x y"


def test_render_is_deterministic() -> None:
    host = InMemoryCodeHost()
    ref, item = seeded(host)
    host.add_comment(ref, 147, author="a", body="x")
    comments = asyncio.run(host.code_host().discussion.comments(ref, 147))
    assert render_ticket(item, comments) == render_ticket(item, comments)
    assert render_ticket(item, comments).encode() == render_ticket(item, list(comments)).encode()


def test_no_comments_and_empty_body() -> None:
    host = InMemoryCodeHost()
    ref = asyncio.run(host.code_host().repository.current())
    host.add_work_item(ref, title="Multi\nline\r\ntitle ", body="  \n", number=3)
    host.add_change_request(ref, head_reference="x", number=3)
    text = fetch(host, "3")
    assert text == (
        "---\nnumber: 3\ntitle: Multi line title\nstate: open\nlabels: \nassignees: \n---\n\n"
        "(no description)\n\n## Comments\n\n(no comments)\n"
    )


def test_unknown_author_rendered() -> None:
    from dataclasses import replace

    host = InMemoryCodeHost()
    ref, _ = seeded(host)
    host.add_comment(ref, 147, author="a", body="x")
    host._comments[ref][147][0] = replace(host._comments[ref][147][0], author=None)
    assert "### (unknown) " in fetch(host)


def test_path_and_write(tmp_path: Path) -> None:
    config = cfg(str(tmp_path / "ws"))
    path = host_ticket_path(config, "#147")
    assert path == tmp_path / "ws" / "tickets" / f"{encode_item('#147')}.md"
    assert write_host_ticket(config, "#147", "one\n") == path
    assert path.read_text() == "one\n"
    assert write_host_ticket(config, "#147", "one\n") == path
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]


def test_write_survives_failing_rewrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = cfg(str(tmp_path))
    path = write_host_ticket(config, "#1", "old\n")

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("replace failed")  # noqa: TRY003

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        write_host_ticket(config, "#1", "new\n")
    monkeypatch.undo()
    assert path.read_text() == "old\n"
    assert [p.name for p in path.parent.iterdir()] == [path.name]


@pytest.mark.parametrize("workspace", [None, ""])
def test_unset_workspace_dir_raises(workspace: str | None) -> None:
    with pytest.raises(HostTicketError, match=r"\[project\]\.workspace_dir is not set"):
        host_ticket_path(cfg(workspace), "#1")
    with pytest.raises(HostTicketError):
        write_host_ticket(cfg(workspace), "#1", "x")


def test_token_absent_from_ticket_file(tmp_path: Path) -> None:
    host = InMemoryCodeHost(token=TOKEN)
    ref, _ = seeded(host)
    host.add_comment(ref, 147, author="a", body="hello")
    path = write_host_ticket(cfg(str(tmp_path)), "#147", fetch(host))
    assert TOKEN not in path.read_text()


def test_render_ticket_exact_bytes_regression() -> None:
    """FR-2: the rendering moved to ``code_host.ticket`` unchanged; these bytes must never change."""
    from datetime import UTC, datetime

    from dotharness.code_host import Comment, RepositoryRef, User, WorkItem, WorkItemState
    from dotharness.code_host import ticket as moved

    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    item = WorkItem(
        repository=RepositoryRef("o/r"),
        number=7,
        title="A title\nwith a break",
        body="Body line\n\n",
        state=WorkItemState.OPEN,
        labels=("bug", "x"),
        assignees=(User("me"),),
        created_at=when,
    )
    comments = [
        Comment("1", User("alice"), "first\n", when, None),
        Comment("2", User("robot", is_bot=True), "second", when, None),
        Comment("3", None, "third", when, None, is_hidden=True),
    ]
    expected = (
        "---\nnumber: 7\ntitle: A title with a break\nstate: open\nlabels: bug, x\nassignees: me\n---\n\n"
        "Body line\n\n## Comments\n\n"
        "### alice 2026-01-02T03:04:05+00:00\n\nfirst\n\n"
        "### robot 2026-01-02T03:04:05+00:00 [bot]\n\nsecond\n\n"
        "### (unknown) 2026-01-02T03:04:05+00:00 [hidden]\n\nthird\n"
    )
    assert render_ticket(item, comments).encode() == expected.encode()
    assert render_ticket is moved.render_ticket
    assert HostTicketError is moved.HostTicketError
    assert HostRepository is moved.HostRepository
