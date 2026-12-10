"""Run-record ``phases`` field, its status lines, the digest suffix and the orchestrator wiring. No backend runs."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from dotharness.sisyphus import cli
from dotharness.sisyphus.config import AgentConfig
from dotharness.sisyphus.digest import StageTiming
from dotharness.sisyphus.digest_contracts import DigestReport
from dotharness.sisyphus.digest_rules import cost_lines
from dotharness.sisyphus.runrecord import RunRecord, RunRecordError
from tests.sisyphus.test_health_step import ENV_FILE, Env
from tests.sisyphus.test_orchestrator import World

PLAN = "phase plan -> backend claude [model opus]"


def _phases(run: Any, phases: dict[str, dict[str, Any]], backend: str | None = None) -> None:
    agent = AgentConfig(backend=backend, phases=MappingProxyType({k: MappingProxyType(v) for k, v in phases.items()}))
    run.config = dataclasses.replace(run.config, agent=agent)


# ------------------------------------------------------------------ record


def test_record_without_field_round_trips_without_it(tmp_path: Path) -> None:
    rec = RunRecord.open(tmp_path, "ENG-1")
    rec.mark_stage("plan")
    assert rec.phases == {}
    assert "phases" not in json.loads(rec.path.read_text())
    assert RunRecord.open(tmp_path, "ENG-1").phases == {}


def test_set_phase_persists_and_overwrites(tmp_path: Path) -> None:
    rec = RunRecord.open(tmp_path, "ENG-1")
    rec.set_phase("plan", PLAN)
    assert json.loads(rec.path.read_text())["phases"] == {"plan": PLAN}
    rec.set_phase("plan", "phase plan -> backend pi")
    assert RunRecord.open(tmp_path, "ENG-1").phases == {"plan": "phase plan -> backend pi"}


@pytest.mark.parametrize("stage,text", [("", PLAN), ("plan", ""), ("plan", None)])
def test_set_phase_rejects_empty(tmp_path: Path, stage: str, text: Any) -> None:
    with pytest.raises(ValueError, match="non-empty"):
        RunRecord.open(tmp_path, "ENG-1").set_phase(stage, text)


@pytest.mark.parametrize("bad", ["x", [], {"plan": ""}, {"": "x"}, {"plan": 1}])
def test_invalid_phases_field_rejected(tmp_path: Path, bad: Any) -> None:
    rec = RunRecord.open(tmp_path, "ENG-1")
    data = json.loads(rec.path.read_text())
    data["phases"] = bad
    rec.path.write_text(json.dumps(data))
    with pytest.raises(RunRecordError, match="field 'phases' must map"):
        RunRecord.open(tmp_path, "ENG-1")


# ------------------------------------------------------------------ status


def _block(tmp_path: Path, rec: RunRecord) -> list[str]:
    return cli._status_block(rec, "you", World(tmp_path).config(), tmp_path / "c.toml")


def test_status_without_phases_is_unchanged(tmp_path: Path) -> None:
    rec = RunRecord.open(tmp_path, "ENG-1")
    assert _block(tmp_path, rec) == [
        "ENG-1",
        "  stage: none",
        "  stage_status: none",
        "  checkpoint: none",
        "  awaiting: you",
    ]


def test_status_prints_one_line_per_entry_in_stage_order(tmp_path: Path) -> None:
    rec = RunRecord.open(tmp_path, "ENG-1")
    rec.set_phase("refactor_vibe_heal", "phase refactor_vibe_heal -> backend pi")
    rec.set_phase("build", "phase build -> backend opencode")
    rec.set_phase("prework_vibe_heal", "phase prework_vibe_heal -> backend pi")
    rec.set_phase("prework", "phase prework -> backend claude")
    rec.set_phase("plan", PLAN)
    rec.set_phase("refactor", "phase refactor -> backend claude")
    lines = _block(tmp_path, rec)
    assert [ln.split()[1] for ln in lines if ln.startswith("  phase ")] == [
        "plan",
        "prework",
        "prework_vibe_heal",
        "build",
        "refactor",
        "refactor_vibe_heal",
    ]
    assert f"  {PLAN}" in lines


# ------------------------------------------------------------------ digest


def test_stage_timing_old_constructions_and_lines() -> None:
    old = StageTiming("ENG-3", "build", 12.4, 1000)
    assert old.phase is None
    report = DigestReport(timings=(old, StageTiming("ENG-3", "plan", 3.0)))
    assert cost_lines([], report) == ["ENG-3 / build: 12s, 1000 tokens", "ENG-3 / plan: 3s, tokens not reported"]


def test_digest_line_shows_backend_when_known() -> None:
    report = DigestReport(timings=(StageTiming("ENG-3", "plan", 3.0, None, PLAN),))
    assert cost_lines([], report) == [f"ENG-3 / plan: 3s, tokens not reported ({PLAN})"]


# ------------------------------------------------------------------ orchestrator wiring


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch)


def test_runner_for_records_nothing_without_phases(env: Env) -> None:
    _phases(env.run, {}, backend="claude")
    env.run.runner_for("plan")
    assert env.run.rec.phases == {}
    assert "phases" not in json.loads(env.run.rec.path.read_text())


def test_runner_for_records_phase_text(env: Env) -> None:
    _phases(env.run, {"plan": {"model": "opus"}, "build": {"backend": "opencode"}}, backend="claude")
    env.run.runner_for("plan")
    env.run.runner_for("build")
    env.run.runner_for("prework")
    assert env.run.rec.phases == {
        "plan": PLAN,
        "build": "phase build -> backend opencode",
        "prework": "phase prework -> backend claude",
    }


def test_runner_for_skips_when_no_backend_known(env: Env) -> None:
    _phases(env.run, {"plan": {"model": "opus"}})
    env.run.runner_for("plan")
    assert env.run.rec.phases == {}


def test_runner_for_overwrites_on_re_resolution(env: Env) -> None:
    _phases(env.run, {"plan": {"backend": "claude"}})
    env.run.runner_for("plan")
    _phases(env.run, {"plan": {"backend": "pi"}})
    env.run.runner_for("plan")
    assert env.run.rec.phases == {"plan": "phase plan -> backend pi"}


async def test_vibe_heal_recorded_only_with_own_backend(env: Env) -> None:
    _phases(env.run, {"refactor_vibe_heal": {"backend": "opencode", "model": "m"}}, backend="claude")
    env.detection = env.detection.__class__(True, ENV_FILE)
    await env.run.stage_refactor()
    assert env.run.rec.phases == {"refactor_vibe_heal": "phase refactor_vibe_heal -> backend opencode"}


async def test_vibe_heal_model_only_not_recorded(env: Env) -> None:
    _phases(env.run, {"refactor_vibe_heal": {"model": "m"}}, backend="claude")
    await env.run.stage_refactor()
    assert env.run.rec.phases == {}


async def test_prework_vibe_heal_recorded(env: Env) -> None:
    _phases(env.run, {"prework_vibe_heal": {"backend": "pi"}})
    env.run.check_time = lambda: None  # type: ignore[method-assign]
    await env.run.prework_health_pass(["a.py"])
    assert env.run.rec.phases == {"prework_vibe_heal": "phase prework_vibe_heal -> backend pi"}
