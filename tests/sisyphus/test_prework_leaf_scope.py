"""Per-leaf allowed lists: git log parsing and reading, expansion rules, prompt block."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotharness.sisyphus.prework_scope import (
    PreworkScopeError,
    expand_leaf_scopes,
    parse_prework_log,
    read_prework_changes,
    render_leaf_scope_block,
)


def log(*commits: list[str]) -> str:
    """Build ``-z`` log text: each commit is a list of NUL-separated tokens."""
    return "".join(f"\x01sha{i}\0\n" + "".join(t + "\0" for t in toks) for i, toks in enumerate(commits))


def expand(commits_text: str, scopes: dict[str, list[str]]):
    return expand_leaf_scopes(parse_prework_log(commits_text), scopes)


def test_parse_all_statuses_and_unicode() -> None:
    text = log(["A", "é.py", "M", "m.py", "D", "d.py"], ["R090", "o.py", "n.py", "C100", "s.py", "c.py", "T", "t.py"])
    c1, c2 = parse_prework_log(text)
    assert [(c.status, c.path, c.old_path) for c in c1.changes] == [
        ("A", "é.py", None),
        ("M", "m.py", None),
        ("D", "d.py", None),
    ]
    assert [(c.status, c.path, c.old_path) for c in c2.changes] == [
        ("R", "n.py", "o.py"),
        ("C", "c.py", "s.py"),
        ("T", "t.py", None),
    ]
    assert parse_prework_log("") == ()


def test_parse_rejects_garbage() -> None:
    with pytest.raises(PreworkScopeError):
        parse_prework_log("\x01sha\0\nZ\0x\0")


def test_read_issues_one_git_call_and_raises_on_failure() -> None:
    git = AsyncMock(return_value=SimpleNamespace(returncode=0, stdout=log(["A", "a.py"]), stderr=""))

    out = asyncio.run(read_prework_changes(git, "main", "pw"))
    assert git.await_count == 1
    assert git.await_args is not None
    argv = git.await_args.args[0]
    assert "origin/main..pw" in argv and "--name-status" in argv
    assert out[0].changes[0].path == "a.py"

    bad = AsyncMock(return_value=SimpleNamespace(returncode=128, stdout="", stderr="bad range"))

    with pytest.raises(PreworkScopeError, match="bad range"):
        asyncio.run(read_prework_changes(bad, "main", "pw"))


def test_a1_split_goes_to_owner_only() -> None:
    text = log(["M", "src/foo.ts", "A", "src/foo-helpers.ts"])
    got = expand(text, {"own": ["src/foo.ts"], "other": ["src/bar.ts"]})
    assert got["own"] == ("src/foo-helpers.ts", "src/foo.ts")
    assert got["other"] == ()


def test_delete_plus_add_move_is_attributed_to_owner() -> None:
    text = log(["D", "src/foo.ts", "A", "src/foo/index.ts"])
    got = expand(text, {"own": ["src/foo.ts"], "other": ["src/bar.ts"]})
    assert got["own"] == ("src/foo/index.ts",)
    assert got["other"] == ()


def test_a4_rename_delete_and_multi_leaf() -> None:
    text = log(["R100", "src/old.py", "src/new.py", "D", "src/gone.py", "M", "src/shared.py"])
    got = expand(text, {"a": ["src/old.py", "src/gone.py", "src/shared.py"], "b": ["src/*.py"]})
    assert got["a"] == ("src/new.py", "src/shared.py")
    assert "src/old.py" not in got["a"] and "src/gone.py" not in got["b"]
    assert got["b"] == ("src/new.py", "src/shared.py")


def test_copy_is_add_and_not_a_split_trigger_alone() -> None:
    got = expand(log(["C100", "src/a.py", "src/b.py"]), {"x": ["src/a.py"]})
    assert got["x"] == ()


def test_added_then_deleted_is_excluded() -> None:
    text = log(["M", "src/a.py", "A", "src/t.py"], ["D", "src/t.py"])
    assert expand(text, {"x": ["src/a.py"]})["x"] == ("src/a.py",)


def test_a5_tests_next_to_allowed_source() -> None:
    text = log(
        ["M", "src/pkg/a.py"],
        ["A", "src/pkg/test_a.py", "A", "src/pkg/tests/test_b.py", "A", "src/pkg/__tests__/c.test.ts"],
        ["A", "src/other/test_z.py", "A", "src/pkg/tests/deep/test_d.py"],
    )
    got = expand(text, {"x": ["src/pkg/a.py"]})["x"]
    assert got == ("src/pkg/__tests__/c.test.ts", "src/pkg/a.py", "src/pkg/test_a.py", "src/pkg/tests/test_b.py")


def test_non_source_dropped_and_invalid_path_raises() -> None:
    assert expand(log(["M", "src/a.py", "A", "src/readme.md"]), {"x": ["src/*"]})["x"] == ("src/a.py",)
    with pytest.raises(ValueError, match="absolute"):
        expand(log(["A", "/abs/a.py"]), {"x": ["**"]})
    with pytest.raises(ValueError, match=r"\.\."):
        expand(log(["A", "src/../a.py"]), {"x": ["**"]})


def test_question_mark_and_bracket_are_literal() -> None:
    got = expand(log(["M", "app/[id]/page.ts", "M", "app/x/page.ts"]), {"x": ["app/[id]/page.ts"]})
    assert got["x"] == ("app/[id]/page.ts",)


def test_render_block() -> None:
    block = render_leaf_scope_block({"a-leaf": ("src/x.py",), "b-leaf": ()})
    assert "Files prework changed that this leaf may also edit" in block
    assert "a-leaf" in block and "- src/x.py" in block and "b-leaf" not in block
    assert "remains a stop" in block
    assert render_leaf_scope_block({"a": (), "b": ()}) == ""
