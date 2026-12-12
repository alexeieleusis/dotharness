"""``--ai-tool`` passthrough to vibe_heal for the ``prework_vibe_heal`` and ``refactor_vibe_heal`` phases."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from dotharness.sisyphus.config import AgentConfig
from dotharness.sisyphus.orchestrator_rules import vibe_heal_args
from tests.sisyphus.test_health_step import ENV_FILE, Env


def _with_phases(run: Any, phases: dict[str, dict[str, Any]], backend: str | None = None) -> None:
    agent = AgentConfig(backend=backend, phases=MappingProxyType({k: MappingProxyType(v) for k, v in phases.items()}))
    run.config = dataclasses.replace(run.config, agent=agent)


# ------------------------------------------------------------------ vibe_heal_args


def test_args_without_flag_unchanged() -> None:
    assert vibe_heal_args(["fix", "a.py"], None) == ["vibe_heal", "fix", "a.py"]
    assert vibe_heal_args(["fix", "a.py"], None, None) == ["vibe_heal", "fix", "a.py"]


def test_args_flag_without_env_file() -> None:
    assert vibe_heal_args(["fix", "a.py"], None, "opencode") == ["vibe_heal", "fix", "a.py", "--ai-tool", "opencode"]


def test_args_flag_after_env_file() -> None:
    args = vibe_heal_args(["dedupe", "a.py"], Path("/r/.env"), "pi")
    assert args == ["vibe_heal", "dedupe", "a.py", "--env-file", "/r/.env", "--ai-tool", "pi"]


# ------------------------------------------------------------------ refactor_health_step


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch)


async def test_refactor_key_adds_ai_tool(env: Env) -> None:
    _with_phases(env.run, {"refactor_vibe_heal": {"backend": "opencode"}}, backend="claude")
    env.detection = env.detection.__class__(True, ENV_FILE)
    await env.run.stage_refactor()
    assert env.fake.vibe_calls() == [(*env.cmd, "--env-file", str(ENV_FILE), "--ai-tool", "opencode")]


async def test_refactor_key_without_env_file(env: Env) -> None:
    _with_phases(env.run, {"refactor_vibe_heal": {"backend": "pi"}})
    await env.run.stage_refactor()
    assert env.fake.vibe_calls() == [(*env.cmd, "--ai-tool", "pi")]


async def test_refactor_unset_is_unchanged_even_with_tool_backend(env: Env) -> None:
    _with_phases(env.run, {}, backend="opencode")
    await env.run.stage_refactor()
    assert env.fake.vibe_calls() == [env.cmd]


async def test_refactor_model_only_adds_nothing(env: Env) -> None:
    _with_phases(env.run, {"refactor_vibe_heal": {"model": "m"}}, backend="opencode")
    await env.run.stage_refactor()
    assert env.fake.vibe_calls() == [env.cmd]


async def test_refactor_ignores_the_prework_key(env: Env) -> None:
    _with_phases(env.run, {"prework_vibe_heal": {"backend": "pi"}})
    await env.run.stage_refactor()
    assert env.fake.vibe_calls() == [env.cmd]


# ------------------------------------------------------------------ prework_health_pass


async def _pass(env: Env, files: list[str]) -> None:
    env.run.check_time = lambda: None  # type: ignore[method-assign]
    await env.run.prework_health_pass(files)


async def test_prework_key_adds_ai_tool_to_every_call(env: Env) -> None:
    _with_phases(env.run, {"prework_vibe_heal": {"backend": "opencode", "model": "m"}})
    env.run.prework_vibeheal_env_file = ENV_FILE
    await _pass(env, ["a.py", "b.py"])
    tail = ("--env-file", str(ENV_FILE), "--ai-tool", "opencode")
    assert env.fake.vibe_calls() == [
        ("vibe_heal", "dedupe", "a.py", *tail),
        ("vibe_heal", "fix", "a.py", *tail),
        ("vibe_heal", "dedupe", "b.py", *tail),
        ("vibe_heal", "fix", "b.py", *tail),
    ]


async def test_prework_unset_is_unchanged(env: Env) -> None:
    _with_phases(env.run, {"refactor_vibe_heal": {"backend": "pi"}}, backend="opencode")
    await _pass(env, ["a.py"])
    assert env.fake.vibe_calls() == [("vibe_heal", "dedupe", "a.py"), ("vibe_heal", "fix", "a.py")]


async def test_prework_model_only_adds_nothing(env: Env) -> None:
    _with_phases(env.run, {"prework_vibe_heal": {"model": "m"}}, backend="opencode")
    env.run.prework_vibeheal_env_file = ENV_FILE
    await _pass(env, ["a.py"])
    assert env.fake.vibe_calls() == [
        ("vibe_heal", "dedupe", "a.py", "--env-file", str(ENV_FILE)),
        ("vibe_heal", "fix", "a.py", "--env-file", str(ENV_FILE)),
    ]
