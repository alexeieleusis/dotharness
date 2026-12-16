"""``_Run.stage_build`` / ``prework_scope_block``: the per-leaf prework list in the build orchestration prompt."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from dotharness.sisyphus import orchestrator
from dotharness.sisyphus.orchestrator import PREWORK_SCOPE_PLACEHOLDER, _Run
from dotharness.sisyphus.orchestrator_rules import build_orchestration_prompt
from dotharness.sisyphus.paths import knowledge_file
from dotharness.sisyphus.prework_scope import BLOCK_HEADING
from dotharness.sisyphus.subproc import CommandResult
from tests.sisyphus.test_orchestrator import ITEM, World

NUL = "\0"
# Prework split a helper out of leaf 01's file (modified a.py, added a_helper.py); leaf 02 owns nothing it touched.
LOG = f"\x01sha1{NUL}\nM{NUL}src/a.py{NUL}A{NUL}src/a_helper.py{NUL}"


class Git:
    """Scripted git for the build stage: only ``log`` output and the HEAD / ahead probes matter."""

    def __init__(self, log: str = LOG, log_rc: int = 0) -> None:
        self.log = log
        self.log_rc = log_rc
        self.calls: list[tuple[str, ...]] = []

    async def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
        a = tuple(argv)
        self.calls.append(a)
        if a[1] == "log":
            return CommandResult(self.log_rc, self.log, "log boom" if self.log_rc else "")
        if a[1:] == ("rev-parse", "--abbrev-ref", "HEAD"):
            return CommandResult(0, f"{self.run_branch}\n", "")
        if a[1] == "rev-list":
            return CommandResult(0, "1\n", "")
        return CommandResult(0, "", "")

    run_branch = ""


class Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: Git) -> None:
        self.world = w = World(tmp_path)
        (w.phases / "01-a-leaf.md").write_text("## Scope\n- src/a.py\n\n## Requirements\nx\n")
        (w.phases / "02-b-leaf.md").write_text("## Scope\n- src/b.py\n\n## Requirements\nx\n")
        self.git = git
        self.run = _Run(ITEM, w.config(), w.options(), w.agent, git, w, w.clock, w)
        git.run_branch = self.run.branch
        self.values: list[dict[str, str]] = []
        self.prepared = 0

        async def prepare() -> None:  # NOSONAR python:S7503 - stands in for an awaited method, must stay async
            self.prepared += 1

        async def stage(stage: str, **kw: Any) -> None:  # NOSONAR python:S7503 - async stub, must stay async
            self.values.append(kw.get("extra_values") or {})

        async def complete() -> None:  # NOSONAR python:S7503 - stands in for an awaited method, must stay async
            return None

        monkeypatch.setattr(self.run, "prepare_branch", prepare)
        monkeypatch.setattr(self.run, "run_agent_stage", stage)
        monkeypatch.setattr(self.run, "check_build_complete", complete)

    def with_prework_base(self) -> None:
        self.run.rec.base_branch = self.run.prework_branch

    def log_calls(self) -> list[tuple[str, ...]]:
        return [c for c in self.git.calls if c[1] == "log"]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch, Git())


def block_of(env: Env) -> str:
    assert env.values == [{PREWORK_SCOPE_PLACEHOLDER: env.values[0][PREWORK_SCOPE_PLACEHOLDER]}]
    return env.values[0][PREWORK_SCOPE_PLACEHOLDER]


async def test_prework_run_passes_only_the_owning_leafs_section(env: Env) -> None:
    env.with_prework_base()
    await env.run.stage_build()
    block = block_of(env)
    assert f"## {BLOCK_HEADING}: 01-a-leaf" in block
    assert "- src/a_helper.py" in block
    assert "02-b-leaf" not in block
    assert block.count("## ") == 1
    # The range is the resolved base up to the prework branch, not the (equal) stored base.
    (call,) = env.log_calls()
    assert f"origin/{env.run.opt.base_branch}..{env.run.prework_branch}" in call


async def test_no_prework_base_gives_empty_value_and_no_git_log(env: Env) -> None:
    await env.run.stage_build()
    assert block_of(env) == ""
    assert env.log_calls() == []


async def test_prework_base_without_changes_to_leaf_files_gives_empty_value(tmp_path: Path, monkeypatch) -> None:
    env = Env(tmp_path, monkeypatch, Git(log=f"\x01sha1{NUL}\nM{NUL}docs/readme.md{NUL}"))
    env.with_prework_base()
    await env.run.stage_build()
    assert block_of(env) == ""


async def test_resume_at_build_recomputes_from_git(env: Env) -> None:
    # A resume: no load_prework_inputs, so prework_files is empty; only the stored base marks the prework branch.
    assert env.run.prework_files == ()
    env.with_prework_base()
    await env.run.stage_build()
    first = block_of(env)
    assert first
    env.git.log = f"\x01sha1{NUL}\nM{NUL}src/b.py{NUL}A{NUL}src/b_helper.py{NUL}"
    env.values.clear()
    await env.run.stage_build()
    second = block_of(env)
    assert "02-b-leaf" in second and "src/b_helper.py" in second
    assert "01-a-leaf" not in second
    assert len(env.log_calls()) == 2


@pytest.mark.parametrize("remove", ["dir", "unset"])
async def test_missing_phase_dir_gives_empty_value(env: Env, remove: str) -> None:
    env.with_prework_base()
    if remove == "dir":
        for p in env.world.phases.iterdir():
            p.unlink()
        env.world.phases.rmdir()
    else:
        env.run.opt = env.world.options(phase_dir=None)
        env.run.resolve_phase_dir = lambda: None  # type: ignore[method-assign]
    await env.run.stage_build()
    assert block_of(env) == ""
    assert env.log_calls() == []


async def test_git_log_failure_falls_back_to_empty_with_a_note(tmp_path: Path, monkeypatch) -> None:
    env = Env(tmp_path, monkeypatch, Git(log_rc=128))
    env.with_prework_base()
    await env.run.stage_build()
    assert block_of(env) == ""
    assert any("cannot read the files prework changed" in n for n in env.run.notes)


@pytest.mark.parametrize("bad_log", ["\x01sha\0\nZ\0x\0", f"\x01sha1{NUL}\nM{NUL}../etc/x.py{NUL}"])
async def test_garbage_log_or_bad_path_falls_back_to_empty(tmp_path: Path, monkeypatch, bad_log: str) -> None:
    env = Env(tmp_path, monkeypatch, Git(log=bad_log))
    env.with_prework_base()
    (env.world.phases / "01-a-leaf.md").write_text("## Scope\n- src/a.py\n- ../etc/x.py\n")
    await env.run.stage_build()
    assert block_of(env) == ""


async def test_phase_files_are_not_modified(env: Env) -> None:
    before = {p.name: p.read_bytes() for p in env.world.phases.iterdir()}
    env.with_prework_base()
    await env.run.stage_build()
    assert {p.name: p.read_bytes() for p in env.world.phases.iterdir()} == before


# ---------------------------------------------------------------- rendered prompt


def raw_prompt() -> str:
    return knowledge_file("sisyphus/orchestration-prompt.md").read_text(encoding="utf-8")


def values(env: Env, extra: dict[str, str]) -> dict[str, str]:
    return {**env.run.prompt_values("build"), **extra}


def test_empty_placeholder_leaves_no_trace(env: Env) -> None:
    template = raw_prompt()
    assert template.count(f"<{PREWORK_SCOPE_PLACEHOLDER}>") == 1
    without = template.replace(f"<{PREWORK_SCOPE_PLACEHOLDER}>", "")
    vals = env.run.prompt_values("build")
    assert build_orchestration_prompt(template, {**vals, PREWORK_SCOPE_PLACEHOLDER: ""}) == build_orchestration_prompt(
        without, vals
    )
    rendered = build_orchestration_prompt(template, {**vals, PREWORK_SCOPE_PLACEHOLDER: ""})
    assert BLOCK_HEADING not in rendered and "prework" not in rendered
    assert "\n\n\n" not in rendered


async def test_supplied_block_is_rendered_with_scope_and_stop_wording(env: Env) -> None:
    env.with_prework_base()
    await env.run.stage_build()
    rendered = build_orchestration_prompt(raw_prompt(), values(env, env.values[0]))
    assert f"## {BLOCK_HEADING}: 01-a-leaf" in rendered
    flat = " ".join(rendered.split())
    assert "together with its `Scope`" in flat
    assert "outside both the declared scope and the prework-expanded scope, and name both" in flat
    # The text after the stage-complete sentence keeps its own paragraph break.
    assert "\n\nCommit only to the target branch." in rendered
    assert "<prework scope block>" not in rendered


def test_build_execution_prompt_covers_both_cases() -> None:
    text = " ".join(knowledge_file("spec-prism-flow/build-execution-prompt.md").read_text().split())
    assert "outside the declared `Scope`. It may also touch the files in the leaf's" in text
    assert "Without such a list, the declared `Scope` alone applies" in text


def test_module_exports() -> None:
    assert orchestrator.PREWORK_SCOPE_PLACEHOLDER == "prework scope block"
