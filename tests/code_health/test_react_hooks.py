from pathlib import Path

import pytest

from dotharness.code_health.providers import get_provider, provider_names
from dotharness.code_health.providers.react_hooks import ReactHooksProvider
from dotharness.code_health.units import FileInfo, Unit


def _file(name: str, content: str = "", lines: int | None = None) -> FileInfo:
    n = lines if lines is not None else len(content.split("\n"))
    return FileInfo(rel_path=f"src/{name}", base_name=name, lines=n, content=content)


def _unit(*files: FileInfo, slug: str = "foo") -> Unit:
    return Unit(key=f"src/{slug}", dir="src", slug=slug, files=tuple(files))


def _run(unit: Unit, cwd: Path) -> list[tuple[str, int]]:
    return [(s.label, s.score) for s in ReactHooksProvider().analyze(unit, cwd=cwd).smells]


def test_registry() -> None:
    assert provider_names() == ["react-hooks"]
    assert isinstance(get_provider("react-hooks"), ReactHooksProvider)
    with pytest.raises(ValueError, match="unknown smell provider"):
        get_provider("nope")


def test_no_domain_file(tmp_path: Path) -> None:
    unit = _unit(_file("foo.tsx"), _file("use-foo-state.ts"))
    assert _run(unit, tmp_path) == [("no-domain-file", 3)]


def test_clean_unit_has_no_smells(tmp_path: Path) -> None:
    assert _run(_unit(_file("foo.tsx")), tmp_path) == []


def test_no_hook_separation_once_for_first_big_file(tmp_path: Path) -> None:
    unit = _unit(_file("foo.tsx", lines=251), _file("foo-domain.ts", lines=400))
    (tmp_path / "src" / "__tests__").mkdir(parents=True)
    (tmp_path / "src" / "__tests__" / "foo-domain.test.ts").write_text("")
    assert _run(unit, tmp_path) == [("no-hook-separation(foo.tsx:251L)", 3)]


def test_monolithic_files_when_hooks_exist(tmp_path: Path) -> None:
    unit = _unit(
        _file("foo.tsx", lines=251),
        _file("use-foo-state.ts", lines=250),
        _file("use-foo-x.ts", lines=300),
    )
    assert _run(unit, tmp_path) == [
        ("no-domain-file", 3),
        ("monolithic-file(foo.tsx:251L)", 2),
        ("monolithic-file(use-foo-x.ts:300L)", 2),
    ]


def test_use_state_outside_state_hook_capped(tmp_path: Path) -> None:
    body = "useState(1) useState(2) useState(3) useState(4) xuseState(5)"
    unit = _unit(_file("foo.tsx", body), _file("use-foo-state.ts", "useState(9)"), _file("foo-domain.ts"))
    labels = dict(_run(unit, tmp_path))
    assert labels["state-outside-state-hook(4)"] == 3


def test_use_mutation_outside_mutations_hook(tmp_path: Path) -> None:
    unit = _unit(
        _file("foo.tsx", "useMutation(a)"),
        _file("use-foo-mutations.ts", "useMutation(b)"),
        _file("foo-domain.ts"),
    )
    assert dict(_run(unit, tmp_path))["mutation-outside-mutations-hook(1)"] == 2
    many = _unit(_file("foo.tsx", "useMutation(" * 5), _file("foo-domain.ts"))
    assert dict(_run(many, tmp_path))["mutation-outside-mutations-hook(5)"] == 6


def test_domain_file_untested_and_tested(tmp_path: Path) -> None:
    unit = _unit(_file("foo.tsx"), _file("foo-domain.ts"))
    assert _run(unit, tmp_path) == [("domain-file-untested", 2)]
    tests = tmp_path / "src" / "__tests__"
    tests.mkdir(parents=True)
    (tests / "foo-domain.test.ts").write_text("")
    assert _run(unit, tmp_path) == []


def test_smell_order_and_score(tmp_path: Path) -> None:
    unit = _unit(
        _file("foo.tsx", "useState(1) useMutation(2)", lines=300),
        _file("use-foo-x.ts"),
        _file("foo-domain.ts"),
    )
    result = ReactHooksProvider().analyze(unit, cwd=tmp_path)
    assert [s.label for s in result.smells] == [
        "monolithic-file(foo.tsx:300L)",
        "state-outside-state-hook(1)",
        "mutation-outside-mutations-hook(1)",
        "domain-file-untested",
    ]
    assert result.score == 2 + 1 + 2 + 2
    assert result.signals == {}
    assert result.notes == ()
