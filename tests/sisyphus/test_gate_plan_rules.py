from pathlib import Path

from dotharness.sisyphus.gate_plan_rules import gate_applies, gate_plan
from dotharness.sisyphus.gate_rules import GateEntry


def test_entry_without_packages_applies_everywhere(tmp_path: Path) -> None:
    assert gate_applies(GateEntry("x"), tmp_path, tmp_path / "a")


def test_entry_with_packages_applies_only_to_listed_dir(tmp_path: Path) -> None:
    entry = GateEntry("x", ("a",))
    assert gate_applies(entry, tmp_path, tmp_path / "a")
    assert not gate_applies(entry, tmp_path, tmp_path / "b")


def test_plan_orders_commands_before_entries_per_directory(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    entries = [GateEntry("all"), GateEntry("only-b", ("b",))]
    assert gate_plan(tmp_path, [a, b], ["cmd"], entries) == [
        (a, "cmd"),
        (a, "all"),
        (b, "cmd"),
        (b, "all"),
        (b, "only-b"),
    ]


def test_plan_empty_without_sources(tmp_path: Path) -> None:
    assert gate_plan(tmp_path, [tmp_path], None, None) == []
