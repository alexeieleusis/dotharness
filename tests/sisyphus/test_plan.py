"""``plan.read_leaf_scopes``: per-leaf Scope reader sharing the bullet rule of ``read_scope``."""

from __future__ import annotations

from pathlib import Path

from dotharness.sisyphus.plan import read_leaf_scopes, read_scope


def test_read_leaf_scopes_per_stem_and_matches_read_scope(tmp_path: Path) -> None:
    (tmp_path / "a-leaf.md").write_text("## Scope\n- src/a.py\n-  src/b.py  \nnot a bullet\n## Requirements\n- x.py\n")
    (tmp_path / "b-leaf.md").write_text("## Requirements\nr\n")
    scopes = read_leaf_scopes(tmp_path)
    assert scopes == {"a-leaf": ("src/a.py", "src/b.py"), "b-leaf": ()}
    assert read_scope(tmp_path).entries == scopes["a-leaf"] + scopes["b-leaf"]


def test_read_leaf_scopes_unreadable_leaf_is_empty(tmp_path: Path) -> None:
    (tmp_path / "graph.json").write_text('{"nodes": ["gone-leaf", "ok-leaf"]}')
    (tmp_path / "ok-leaf.md").write_text("## Scope\n- x.py\n")
    assert read_leaf_scopes(tmp_path) == {"gone-leaf": (), "ok-leaf": ("x.py",)}
