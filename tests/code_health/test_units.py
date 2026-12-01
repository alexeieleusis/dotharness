from pathlib import Path

import pytest

from dotharness.code_health.units import (
    DefaultStrategy,
    ReactComponentStrategy,
    get_strategy,
    strategy_names,
)


def _write(root: Path, rel: str, content: str = "x\n") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _by_key(units):
    return {u.key: u for u in units}


def test_registry() -> None:
    assert strategy_names() == ["default", "react-component"]
    assert isinstance(get_strategy("react-component"), ReactComponentStrategy)
    assert isinstance(get_strategy("default"), DefaultStrategy)
    with pytest.raises(ValueError, match="unknown unit strategy 'nope'"):
        get_strategy("nope")


def test_react_anchor_and_sibling_claiming(tmp_path: Path) -> None:
    for name in ("foo.tsx", "foo-bar.tsx", "use-foo-state.ts", "use-foo-bar-state.ts", "foo-domain.ts", "types.ts"):
        _write(tmp_path, f"src/a/{name}")
    units = _by_key(ReactComponentStrategy().build_units("src", cwd=tmp_path))
    assert set(units) == {"src/a/foo", "src/a/foo-bar"}
    assert [f.base_name for f in units["src/a/foo-bar"].files] == ["foo-bar.tsx", "use-foo-bar-state.ts"]
    assert sorted(f.base_name for f in units["src/a/foo"].files) == ["foo-domain.ts", "foo.tsx", "use-foo-state.ts"]


def test_unclaimed_ts_and_types_never_scored(tmp_path: Path) -> None:
    for name in ("foo.tsx", "util.ts", "types.ts"):
        _write(tmp_path, f"src/{name}")
    (unit,) = ReactComponentStrategy().build_units("src", cwd=tmp_path)
    assert [f.base_name for f in unit.files] == ["foo.tsx"]


def test_excludes_tests_and_stories(tmp_path: Path) -> None:
    for rel in (
        "src/a/foo.tsx",
        "src/a/foo.stories.tsx",
        "src/a/foo.test.tsx",
        "src/a/bar.spec.ts",
        "src/a/__tests__/baz.tsx",
        "src/tests/qux.tsx",
        "src/test/quux.tsx",
        "src/a/readme.md",
    ):
        _write(tmp_path, rel)
    units = ReactComponentStrategy().build_units("src", cwd=tmp_path)
    assert [u.key for u in units] == ["src/a/foo"]


def test_churn_paths_include_claimed_files_and_tests(tmp_path: Path) -> None:
    for rel in (
        "src/a/foo.tsx",
        "src/a/foo-bar.tsx",
        "src/a/use-foo-state.ts",
        "src/a/__tests__/foo.test.tsx",
        "src/a/__tests__/use-foo-state.test.ts",
        "src/a/__tests__/foo-bar.test.tsx",
        "src/a/__tests__/foo-domain.spec.ts",
        "src/a/__tests__/other.test.ts",
    ):
        _write(tmp_path, rel)
    units = _by_key(ReactComponentStrategy().build_units("src", cwd=tmp_path))
    assert set(units["src/a/foo-bar"].churn_paths) == {"src/a/foo-bar.tsx", "src/a/__tests__/foo-bar.test.tsx"}
    assert set(units["src/a/foo"].churn_paths) == {
        "src/a/foo.tsx",
        "src/a/use-foo-state.ts",
        "src/a/__tests__/foo.test.tsx",
        "src/a/__tests__/use-foo-state.test.ts",
        "src/a/__tests__/foo-domain.spec.ts",
    }


def test_slug_is_escaped(tmp_path: Path) -> None:
    for rel in ("src/a.b.tsx", "src/use-aXb.ts"):
        _write(tmp_path, rel)
    (unit,) = ReactComponentStrategy().build_units("src", cwd=tmp_path)
    assert [f.base_name for f in unit.files] == ["a.b.tsx"]


def test_lines_and_loc(tmp_path: Path) -> None:
    _write(tmp_path, "src/foo.tsx", "a\nb\nc")
    (unit,) = ReactComponentStrategy().build_units("src", cwd=tmp_path)
    assert unit.files[0].lines == 3
    assert unit.loc == 3


def test_default_strategy_one_file_per_unit(tmp_path: Path) -> None:
    for rel in ("src/a.py", "src/b/c.tsx", "src/b/c.test.tsx", "src/notes.md", "src/tests/t.py"):
        _write(tmp_path, rel)
    units = DefaultStrategy().build_units("src", cwd=tmp_path)
    assert [u.key for u in units] == ["src/a.py", "src/b/c.tsx"]
    assert all(len(u.files) == 1 and u.churn_paths == (u.key,) for u in units)


def test_missing_root_yields_no_units(tmp_path: Path) -> None:
    assert ReactComponentStrategy().build_units("nope", cwd=tmp_path) == []
