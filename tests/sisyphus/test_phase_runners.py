"""Per-phase runner construction: make_agent_runner phase/model, the cli runner factory and its orchestrator wiring.

Everything is a fake launcher or a fake factory; no backend runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dotharness.ai_backend import RunResult
from dotharness.backends.claude import ClaudeOptions
from dotharness.backends.opencode import OpencodeOptions
from dotharness.sisyphus import cli
from dotharness.sisyphus.agent import AgentError, make_agent_runner
from dotharness.sisyphus.config import load_config
from dotharness.sisyphus.orchestrator import run_item
from tests.sisyphus.test_orchestrator import TODAY, World


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _result(rc: int = 0, *, timed_out: bool = False, not_found: bool = False, stderr: str = "") -> RunResult:
    return RunResult(returncode=rc, stdout="", stderr=stderr, timed_out=timed_out, not_found=not_found)


# ------------------------------------------------------------ make_agent_runner


async def test_model_is_applied_for_claude(tmp_path: Path) -> None:
    seen: list[Any] = []

    async def fake_run(*args: Any, **kw: Any) -> RunResult:
        seen.append((args, kw))
        return _result()

    await make_agent_runner("claude", tmp_path, fake_run, timeout_minutes=1, phase="plan", model="opus")("p")
    assert seen[0][1]["backend_options"] == ClaudeOptions(skip_permissions=True, model="opus")


async def test_no_model_keeps_profile_options(tmp_path: Path) -> None:
    seen: list[Any] = []

    async def fake_run(*args: Any, **kw: Any) -> RunResult:
        seen.append(kw)
        return _result()

    await make_agent_runner("claude", tmp_path, fake_run, timeout_minutes=1, phase="plan")("p")
    assert seen[0]["backend_options"] == ClaudeOptions(skip_permissions=True)


async def test_model_applied_for_opencode(tmp_path: Path) -> None:
    seen: list[Any] = []

    async def fake_run(*args: Any, **kw: Any) -> RunResult:
        seen.append(kw)
        return _result()

    await make_agent_runner("opencode", tmp_path, fake_run, timeout_minutes=1, model="x")("p")
    assert seen[0]["backend_options"] == OpencodeOptions(model="x")


@pytest.mark.parametrize(
    ("result", "text"),
    [
        (_result(3), "phase build (the opencode backend) exited with status 3"),
        (
            _result(127, not_found=True, stderr="no such file"),
            "cannot start phase build (the opencode backend): no such file",
        ),
        (_result(124, timed_out=True), "phase build (the opencode backend) timed out after 2 minutes"),
    ],
)
async def test_errors_name_the_phase(tmp_path: Path, result: RunResult, text: str) -> None:
    async def fake_run(*_a: Any, **_k: Any) -> RunResult:
        return result

    with pytest.raises(AgentError) as exc:
        await make_agent_runner("opencode", tmp_path, fake_run, timeout_minutes=2, phase="build")("x")
    assert str(exc.value) == text


async def test_errors_without_phase_are_unchanged(tmp_path: Path) -> None:
    async def fake_run(*_a: Any, **_k: Any) -> RunResult:
        return _result(3)

    with pytest.raises(AgentError) as exc:
        await make_agent_runner("claude", tmp_path, fake_run, timeout_minutes=2)("x")
    assert str(exc.value) == "the claude backend exited with status 3"


# ----------------------------------------------------------------- cli factory


def _config(tmp_path: Path, agent_toml: str) -> Any:
    cfg = tmp_path / ".sisyphus.toml"
    cfg.write_text(
        f"""[project]
repo_dir = "{tmp_path}"
workspace_dir = "{tmp_path / "ws"}"
brief_path_template = "<workspace_dir>/<item-id>.md"

[source.work_item]
kind = "linear"
assignee = "me@x.io"
pick_state = "Todo"

{agent_toml}
"""
    )
    return load_config(cfg)


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, dict[str, Any]]]:
    calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_make(backend: Any, cwd: Path, *, timeout_minutes: float, **kw: Any) -> Any:
        calls.append((backend, {"timeout_minutes": timeout_minutes, **kw}))

        async def runner(_prompt: str) -> None:
            return None

        return runner

    monkeypatch.setattr(cli, "make_agent_runner", fake_make)
    return calls


def test_factory_resolves_each_phase(tmp_path: Path, captured: list[Any]) -> None:
    config = _config(
        tmp_path,
        '[agent]\nbackend = "pi"\n[agent.phases.plan]\nbackend = "claude"\nmodel = "opus"\n'
        '[agent.phases.build]\nbackend = "opencode"\n',
    )
    factory = cli._make_runner_factory(config, tmp_path)
    for phase in ("plan", "build", "refactor"):
        factory(phase)
    assert captured == [
        ("claude", {"timeout_minutes": 180, "phase": "plan", "model": "opus", "target_language": "en"}),
        ("opencode", {"timeout_minutes": 180, "phase": "build", "model": None, "target_language": "en"}),
        ("pi", {"timeout_minutes": 180, "phase": "refactor", "model": None, "target_language": "en"}),
    ]


def test_factory_without_phases_uses_tool_backend(tmp_path: Path, captured: list[Any]) -> None:
    config = _config(tmp_path, '[agent]\nbackend = "opencode"')
    cli._make_runner_factory(config, tmp_path)("intake")
    assert captured[0][0] == "opencode"
    assert captured[0][1]["model"] is None


async def test_factory_without_any_backend_fails_like_single_runner(tmp_path: Path, captured: list[Any]) -> None:
    config = _config(tmp_path, "")
    runner = cli._make_runner_factory(config, tmp_path)("plan")
    with pytest.raises(Exception, match=r"\[agent\] backend is not set"):
        await runner("x")
    assert captured == []


def test_default_services_set_factory_and_single_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LINEAR_API_KEY", "k")
    config = _config(tmp_path, '[agent]\nbackend = "claude"')
    services = cli._host_free_services(config, tmp_path)
    assert services.runner_factory is not None
    assert services.agent_runner is not None


def test_services_default_has_no_factory() -> None:
    assert cli.Services.__dataclass_fields__["runner_factory"].default is None


# ---------------------------------------------------------------- orchestrator


async def test_orchestrator_uses_factory_per_stage(world: World) -> None:
    phases: list[str] = []

    def factory(phase: str) -> Any:
        async def runner(prompt: str) -> None:
            phases.append(phase)
            await world.agent(prompt)

        return runner

    async def single(_prompt: str) -> None:
        pytest.fail("the single runner must not be used when a factory is present")

    result = await run_item(
        world.item,
        world.config(),
        world.options(),
        agent_runner=single,
        runner_factory=factory,
        fetch_ticket=world.fetch_ticket,
        subprocess_runner=world.shell,
        pr_client=world,
        label_remover=world,
        clock=world.clock,
        today=TODAY,
    )
    assert result is not None
    assert phases[0] == "intake"
    assert "plan" in phases
    assert "build" in phases
    assert phases.index("plan") < phases.index("build")


async def test_phase_failure_names_phase_and_does_not_fall_back(world: World) -> None:
    used: list[str] = []

    def factory(phase: str) -> Any:
        async def runner(prompt: str) -> None:
            used.append(phase)
            if phase == "plan":
                run = _failing_launcher(_result(127, not_found=True, stderr="gone"))
                await make_agent_runner("opencode", world.repo, run, timeout_minutes=1, phase=phase)(prompt)
            await world.agent(prompt)

        return runner

    async def single(_prompt: str) -> None:
        used.append("single")

    with pytest.raises(AgentError, match=r"cannot start phase plan \(the opencode backend\): gone"):
        await run_item(
            world.item,
            world.config(),
            world.options(),
            agent_runner=single,
            runner_factory=factory,
            fetch_ticket=world.fetch_ticket,
            subprocess_runner=world.shell,
            pr_client=world,
            label_remover=world,
            clock=world.clock,
            today=TODAY,
        )
    assert "single" not in used
    assert "build" not in used


def _failing_launcher(result: RunResult) -> Any:
    async def launch(*_a: Any, **_k: Any) -> RunResult:
        return result

    return launch


@pytest.mark.parametrize(("kwargs", "expected"), [({}, "en"), ({"target_language": "es"}, "es")])
async def test_agent_runner_forwards_target_language(tmp_path: Path, kwargs: dict[str, Any], expected: str) -> None:
    seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def fake_run(*args: Any, **kw: Any) -> RunResult:
        seen.append((args, kw))
        return _result()

    await make_agent_runner("claude", tmp_path, fake_run, timeout_minutes=1, **kwargs)("do it")
    assert seen[0][1]["target_language"] == expected
    assert seen[0][0] == ("claude", "do it")  # the runner never edits the prompt itself (launch adds the directive)
