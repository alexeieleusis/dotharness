"""Tests for the pure convert-report helpers."""

from pathlib import Path

from dotharness.vibe_heal.cli_convert import default_output_path, validate_oxlint_report


def test_valid_report() -> None:
    assert validate_oxlint_report({"diagnostics": []}, "r.json") is None


def test_not_an_object() -> None:
    assert validate_oxlint_report([], "r.json") == "Error: Expected a JSON object, got list"


def test_missing_diagnostics() -> None:
    assert validate_oxlint_report({}, "r.json") == "Error: Missing 'diagnostics' key in r.json"


def test_diagnostics_not_list() -> None:
    assert validate_oxlint_report({"diagnostics": {}}, "r.json") == "Error: 'diagnostics' must be a list, got dict"


def test_default_output_path() -> None:
    assert default_output_path(Path("/a/report.json"), None) == Path("/a/report.eslint.json")
    assert default_output_path(Path("/a/report.json"), "/b/out.json") == Path("/b/out.json")
