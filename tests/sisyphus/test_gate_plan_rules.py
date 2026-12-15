from pathlib import Path

from dotharness.sisyphus.gate_plan_rules import gate_applies, gate_plan
from dotharness.sisyphus.gate_rules import GateEntry


def test_entry_without_packages_applies_everywhere(tmp_path: Path) -> None:
    assert gate_applies(GateEntry("x"), tmp_path, tmp_path / "a")


def test_entry_with_packages_applies_only_to_listed_dir(tmp_path: Path) -> None:
    entry = GateEntry("x", ("a",))
    assert gate_applies(entry, tmp_path, tmp_path / "a")
    assert not gate_applies(entry, tmp_path, tmp_path / "b")


def test_plan_commands_run_only_in_root(tmp_path: Path) -> None:
    a = tmp_path / "a"
    assert gate_plan(tmp_path, [tmp_path, a], ["make check"], [GateEntry("x")]) == [
        (tmp_path, "make check"),
        (tmp_path, "x"),
        (a, "x"),
    ]


def test_plan_has_no_commands_when_root_untouched(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    assert gate_plan(tmp_path, [a, b], ["cmd"], None) == []
    assert gate_plan(tmp_path, [a], ["cmd"], [GateEntry("x")]) == [(a, "x")]


def test_plan_orders_root_commands_then_entries_before_other_dirs(tmp_path: Path) -> None:
    a = tmp_path / "a"
    entries = [GateEntry("all"), GateEntry("only-a", ("a",)), GateEntry("only-root", (".",)), GateEntry("last")]
    assert gate_plan(tmp_path, [tmp_path, a], ["c1", "c2"], entries) == [
        (tmp_path, "c1"),
        (tmp_path, "c2"),
        (tmp_path, "all"),
        (tmp_path, "only-root"),
        (tmp_path, "last"),
        (a, "all"),
        (a, "only-a"),
        (a, "last"),
    ]


def test_plan_entry_without_packages_applies_to_root_only_when_touched(tmp_path: Path) -> None:
    a = tmp_path / "a"
    entries = [GateEntry("x")]
    assert gate_plan(tmp_path, [tmp_path], None, entries) == [(tmp_path, "x")]
    assert gate_plan(tmp_path, [a], None, entries) == [(a, "x")]


def test_plan_empty_without_sources(tmp_path: Path) -> None:
    assert gate_plan(tmp_path, [tmp_path], None, None) == []
