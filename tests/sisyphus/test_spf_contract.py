"""Contract: sisyphus reads what ``plan draft-phases`` writes as data, never importing spec_prism_flow.

The producer runs in a subprocess; the ``[build]`` table of ``.spec-prism-flow.toml`` is sisyphus's own and
spec-prism-flow must ignore it.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock

import pytest

from dotharness.sisyphus import cli, plan, prbody
from dotharness.sisyphus.config import AgentConfig
from dotharness.sisyphus.orchestrator import run_item
from dotharness.spec_prism_flow import prose_review
from dotharness.spec_prism_flow.config import load_config
from dotharness.subprocess_runner import RunResult
from tests.sisyphus.conftest import forbidden_imports
from tests.sisyphus.test_orchestrator import TODAY, World

SRC = Path(__file__).parents[2] / "src" / "dotharness" / "sisyphus"


def _leaf(path: str, name: str, scope: str) -> dict:
    doc = f"### Goals\n- **G1.** Do {name}.\n\n### Non-goals\n- Not this.\n"
    chunk = {"path": path, "name": name, "file_scope_estimate": [scope], "requirements_slice": "s", "depth": 1}
    return {"chunk": chunk, "leaf_doc": doc}


def _draft(tmp_path: Path) -> Path:
    ws, phases = tmp_path / "ws", tmp_path / "phases"
    ws.mkdir()
    root = {
        "chunk": {"path": "A", "name": "root", "file_scope_estimate": [], "requirements_slice": "s", "depth": 0},
        "children": [_leaf("A-1", "alpha", "a.py"), _leaf("A-2", "beta", "b.py")],
    }
    (ws / "decompose_tree.json").write_text(json.dumps(root))
    cfg = tmp_path / ".spec-prism-flow.toml"
    cfg.write_text(
        f'[plan]\nworkspace_dir = "{ws}"\nphase_dir = "{phases}"\n\n[build]\nsome_key = "owned by sisyphus"\n'
    )
    proc = subprocess.run(
        [sys.executable, "-m", "dotharness.spec_prism_flow.cli", "plan", "draft-phases", "--config", str(cfg), "--yes"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return cfg


def test_draft_phases_output_is_readable_as_data(tmp_path: Path) -> None:
    cfg = _draft(tmp_path)  # exit 0 also proves the [build] table is ignored
    spf = plan.read_spf_config(cfg)
    assert spf is not None
    assert spf["build"] == {"some_key": "owned by sisyphus"}
    phase_dir = plan.plan_path(spf, tmp_path, "phase_dir")
    assert phase_dir is not None
    stems = ["01-alpha-leaf", "02-beta-leaf"]
    assert sorted(p.stem for p in phase_dir.glob(plan.LEAF_GLOB)) == stems
    assert plan.leaf_stems(phase_dir) == stems  # fallback: no graph.json yet
    text = (phase_dir / "01-alpha-leaf.md").read_text()
    for header in (
        "## Scope",
        "## Requirements",
        "## Acceptance criteria",
        "## Manual test checklist",
        "## Depends on",
    ):
        assert header in text
    assert "- a.py" in text


def test_graph_json_nodes_win_over_glob(tmp_path: Path) -> None:
    cfg = _draft(tmp_path)
    phase_dir = plan.plan_path(plan.read_spf_config(cfg), tmp_path, "phase_dir")
    assert phase_dir is not None
    (phase_dir / "graph.json").write_text(json.dumps({"nodes": ["02-beta-leaf", "01-alpha-leaf"], "edges": []}))
    assert plan.leaf_stems(phase_dir) == ["02-beta-leaf", "01-alpha-leaf"]
    assert "02-beta-leaf" in prbody.list_phases(phase_dir, "")


def test_sisyphus_modules_never_import_spec_prism_flow() -> None:
    assert not any(forbidden_imports(p.read_text()) for p in SRC.glob("*.py"))


def _all_keys(data: Any) -> set[str]:
    if not isinstance(data, dict):
        return set()
    return set(data) | {k for v in data.values() for k in _all_keys(v)}


async def test_plan_and_build_use_own_phase_keys_and_per_item_config_has_no_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path)
    made: list[tuple[str, str, str | None]] = []  # (phase, backend, model) per runner built
    item_configs: dict[str, dict] = {}  # phase -> per-item TOML as the agent run saw it

    def fake_make(backend: str, cwd: Path, *, phase: str | None = None, model: str | None = None, **_kw: Any) -> Any:
        made.append((str(phase), backend, model))

        async def runner(prompt: str) -> None:
            for f in (tmp_path / "ws").rglob(".spec-prism-flow.toml"):
                item_configs[str(phase)] = tomllib.loads(f.read_text())
            await world.agent(prompt)

        return runner

    monkeypatch.setattr(cli, "make_agent_runner", fake_make)
    phases = {"plan": {"backend": "claude", "model": "opus"}, "build": {"backend": "opencode"}}
    config = replace(world.config(), agent=AgentConfig(backend="pi", phases=MappingProxyType(phases)))

    async def single(_prompt: str) -> None:
        pytest.fail("the single runner must not be used when a factory is present")

    result = await run_item(
        world.item,
        config,
        world.options(),
        agent_runner=single,
        runner_factory=cli._make_runner_factory(config, world.repo),
        fetch_ticket=world.fetch_ticket,
        subprocess_runner=world.shell,
        pr_client=world,
        label_remover=world,
        clock=world.clock,
        today=TODAY,
    )
    assert result is not None
    by_phase = {phase: (backend, model) for phase, backend, model in made}
    assert by_phase["plan"] == ("claude", "opus")
    assert by_phase["build"] == ("opencode", None)
    for phase in ("plan", "build"):
        written = item_configs[phase]
        assert "backend" not in _all_keys(written)
        assert written["plan"]["workspace_dir"].startswith(str(tmp_path / "ws"))
        assert written["plan"]["phase_dir"] == str(world.phases)


async def test_per_item_config_keeps_prose_review_backend_independent_of_sisyphus_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path)
    (world.repo / ".spec-prism-flow.toml").write_text(
        '[plan]\nworkspace_dir = "x"\n\n[prose_review]\nenabled = true\nbackend = "opencode"\n'
    )
    made: list[tuple[str, str, str | None]] = []  # (phase, backend, model) per runner built

    def fake_make(backend: str, cwd: Path, *, phase: str | None = None, model: str | None = None, **_kw: Any) -> Any:
        made.append((str(phase), backend, model))
        return world.agent

    monkeypatch.setattr(cli, "make_agent_runner", fake_make)
    config = replace(world.config(), agent=AgentConfig(backend="claude"))

    async def single(_prompt: str) -> None:
        pytest.fail("the single runner must not be used when a factory is present")

    result = await run_item(
        world.item,
        config,
        world.options(),
        agent_runner=single,
        runner_factory=cli._make_runner_factory(config, world.repo),
        fetch_ticket=world.fetch_ticket,
        subprocess_runner=world.shell,
        pr_client=world,
        label_remover=world,
        clock=world.clock,
        today=TODAY,
    )
    assert result is not None
    per_item = next((tmp_path / "ws").rglob(".spec-prism-flow.toml"))
    written = tomllib.loads(per_item.read_text())
    assert written["prose_review"]["backend"] == "opencode"  # (a)
    assert written["prose_review"]["enabled"] is True
    cfg = load_config(per_item)  # (b)
    assert cfg.prose_review.backend == "opencode"

    launch = AsyncMock(return_value=RunResult(returncode=0, stdout="", stderr=""))  # (c)
    skill = tmp_path / "SKILL.md"
    skill.write_text("# skill\n")
    target = tmp_path / "requirements.md"
    target.write_text("content")
    monkeypatch.setattr(prose_review, "launch", launch)
    monkeypatch.setattr(prose_review, "git_toplevel", AsyncMock(return_value=tmp_path))
    monkeypatch.setattr(prose_review, "_skill_path", lambda: skill)
    await prose_review.review_document(cfg.prose_review, target)
    launch.assert_called_once()
    assert launch.call_args.args[0] == "opencode"

    assert made
    assert {backend for _phase, backend, _model in made} == {"claude"}  # (d)
