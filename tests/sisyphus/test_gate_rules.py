import re
from pathlib import Path

import pytest

from dotharness.sisyphus.gate_rules import GateConfigError, GateEntry, gate_entries, gate_entry

P = Path("cfg.toml")


def test_entry_without_packages() -> None:
    assert gate_entry(P, 0, {"run": "make test"}) == GateEntry("make test")


def test_entry_with_packages() -> None:
    assert gate_entry(P, 0, {"run": "x", "packages": ["a", "b/c"]}) == GateEntry("x", ("a", "b/c"))


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("nope", "cfg.toml: build.gate[2] must be a table"),
        ({"run": "x", "zzz": 1, "aaa": 2}, "cfg.toml: build.gate[2] has unknown keys: aaa, zzz"),
        ({"run": "  "}, "cfg.toml: build.gate[2].run must be a non-empty string"),
        ({}, "cfg.toml: build.gate[2].run must be a non-empty string"),
        ({"run": "x", "packages": "a"}, "cfg.toml: build.gate[2].packages must be a list of non-empty strings"),
        ({"run": "x", "packages": [" "]}, "cfg.toml: build.gate[2].packages must be a list of non-empty strings"),
        ({"run": "x", "packages": ["/abs"]}, "must be repo-relative with no '..' segment"),
        ({"run": "x", "packages": ["a/../b"]}, "must be repo-relative with no '..' segment"),
    ],
)
def test_entry_errors(raw: object, message: str) -> None:
    with pytest.raises(GateConfigError, match=re.escape(message)):
        gate_entry(P, 2, raw)


def test_entries_absent_or_empty_is_none() -> None:
    assert gate_entries(P, None) is None
    assert gate_entries(P, []) is None


def test_entries_must_be_array_of_tables() -> None:
    with pytest.raises(GateConfigError, match=r"build\.gate must be an array of tables"):
        gate_entries(P, [1])
    with pytest.raises(GateConfigError, match=r"build\.gate must be an array of tables"):
        gate_entries(P, {"run": "x"})


def test_entries_validated_in_order() -> None:
    assert gate_entries(P, [{"run": "a"}, {"run": "b", "packages": ["p"]}]) == [GateEntry("a"), GateEntry("b", ("p",))]
    with pytest.raises(GateConfigError, match=r"build.gate\[1\]"):
        gate_entries(P, [{"run": "a"}, {"run": ""}])
