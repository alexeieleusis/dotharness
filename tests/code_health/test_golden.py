"""Golden parity: Python output equals the recorded output of the TS ``refactor-hotspots.ts`` on a fixture repo."""

import importlib.util
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dotharness.code_health.cli import app

DATA = Path(__file__).parent.parent / "data" / "code_health"
EXPECTED = json.loads((DATA / "expected.json").read_text())

_spec = importlib.util.spec_from_file_location("code_health_build_fixture", DATA / "build_fixture.py")
assert _spec is not None
assert _spec.loader is not None
fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture)

runner = CliRunner()


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    return fixture.build(tmp_path_factory.mktemp("golden"))


def test_expected_covers_compared_fields():
    for scenario in EXPECTED["scenarios"].values():
        for unit in scenario["units"]:
            assert tuple(unit) == fixture.COMPARED_FIELDS


def test_fixture_scenarios_distinguish_filters():
    keys = {name: [u["key"] for u in s["units"]] for name, s in EXPECTED["scenarios"].items()}
    assert "src/other/gadget" in keys["everyone"]
    assert "src/other/gadget" not in keys["mine"]
    assert len(keys["top2"]) == 2


@pytest.mark.parametrize("name", sorted(EXPECTED["scenarios"]))
def test_python_matches_ts_output(repo, tmp_path, monkeypatch, name):
    scenario = EXPECTED["scenarios"][name]
    out = tmp_path / "out.json"
    monkeypatch.chdir(repo)
    res = runner.invoke(app, ["hotspots", "--since", EXPECTED["since"], *scenario["flags"], "--json", str(out)])
    assert res.exit_code == 0, res.output

    actual = json.loads(out.read_text())["units"]
    assert [u["key"] for u in actual] == [u["key"] for u in scenario["units"]]
    for got, want in zip(actual, scenario["units"], strict=True):
        for field in fixture.COMPARED_FIELDS:
            if isinstance(want[field], float):
                assert got[field] == pytest.approx(want[field], rel=1e-9), (want["key"], field)
            else:
                assert got[field] == want[field], (want["key"], field)
