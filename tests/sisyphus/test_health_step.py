"""The ``vibe_heal cleanup-pr`` health step: the last part of ``_Run.stage_refactor``."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from dotharness.sisyphus import orchestrator
from dotharness.sisyphus.orchestrator import (
    GATE_FAILED_KEY,
    HEALTH_LEFTOVER_MESSAGE,
    HEALTH_SPEC,
    REFACTOR_RETRY_KEY,
    REFACTOR_STAGE,
    AgentStageSpec,
    _Stop,
)
from dotharness.sisyphus.prework_inputs import VibeHealDetection
from dotharness.sisyphus.rails import Checkpoint
from dotharness.sisyphus.stack import StackGroup
from dotharness.sisyphus.subproc import CommandResult
from tests.sisyphus.test_orchestrator import ITEM, World

ENV_FILE = Path("/work/.env.vibeheal")


class Fake:
    """Scripted git, vibe_heal and gate commands over a commit history, so every rev-list range has its own count."""

    def __init__(self) -> None:
        self.branch = ""
        self.history = ["h0"]
        self.ahead = 1  # commits between origin/<base> and the head the run started from
        self.dirty = ""
        self.gate_rc = 0
        self.vh_rc = 0
        self.vh_hook: Callable[[Fake], None] = lambda fake: None
        self.messages: list[str] = []
        self.calls: list[tuple[str, ...]] = []

    @property
    def head(self) -> str:
        return self.history[-1]

    def commit(self, message: str = "agent commit") -> None:
        self.history.append(f"h{len(self.history)}")
        self.dirty = ""
        self.messages.append(message)

    async def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:  # noqa: C901
        a = tuple(argv)
        self.calls.append(a)
        if a[0] == "vibe_heal":
            self.vh_hook(self)
            return CommandResult(self.vh_rc, "", "vh boom" if self.vh_rc else "")
        if a[0] != "git":
            return CommandResult(self.gate_rc, "", "gate boom" if self.gate_rc else "")
        if a[1:] == ("rev-parse", "HEAD"):
            return CommandResult(0, f"{self.head}\n", "")
        if a[1:] == ("rev-parse", "--abbrev-ref", "HEAD"):
            return CommandResult(0, f"{self.branch}\n", "")
        if a[1:3] == ("merge-base", "--is-ancestor"):
            return CommandResult(0)
        if a[1] == "diff":
            return CommandResult(0, "", "")
        if a[1] == "status":
            return CommandResult(0, self.dirty, "")
        if a[1] == "add":
            return CommandResult(0, "", "")
        if a[1] == "commit":
            self.commit(a[3])
            return CommandResult(0, "", "")
        if a[1] == "rev-list":
            rng = a[3]
            base = rng.removesuffix("..HEAD")
            if base.startswith("origin/"):
                return CommandResult(0, f"{self.ahead + len(self.history) - 1}\n", "")
            return CommandResult(0, f"{len(self.history) - 1 - self.history.index(base)}\n", "")
        raise AssertionError(a)

    def vibe_calls(self) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[0] == "vibe_heal"]

    def index(self, call: tuple[str, ...]) -> int:
        return self.calls.index(call)


class Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = World(tmp_path)
        w = self.world
        self.fake = Fake()
        self.run = orchestrator._Run(ITEM, w.config(), w.options(), w.agent, self.fake, w, w.clock, w)
        self.groups: list[StackGroup] = []
        self.detection = VibeHealDetection(True, None)
        self.reason: str | None = None
        self.plan_calls = 0
        self.agent_calls: list[str] = []
        run = self.run
        self.fake.branch = run.branch

        async def groups_() -> tuple[tuple[StackGroup, ...], dict[str, float]]:
            return tuple(self.groups), {}

        async def prepare() -> None:
            return None

        async def agent(stage: str, **kw: object) -> None:
            self.agent_calls.append(stage)
            extra = kw["extra_values"]
            assert isinstance(extra, dict)
            run.handoff_dir.mkdir(parents=True, exist_ok=True)
            run.refactor_handoff_path(str(extra["refactor_set"])).write_text(
                "- Edits to existing files: none\n", encoding="utf-8"
            )

        async def plan_() -> tuple[list[tuple[Path, str]], str | None]:
            self.plan_calls += 1
            return [(tmp_path, "make check")], self.reason

        monkeypatch.setattr(orchestrator, "vibeheal_configured", lambda repo, config_dir: self.detection)
        monkeypatch.setattr(run, "refactor_groups", groups_)
        monkeypatch.setattr(run, "prepare_branch", prepare)
        monkeypatch.setattr(run, "run_agent_stage", agent)
        monkeypatch.setattr(run, "build_gate_plan", plan_)
        monkeypatch.setattr(run, "check_time", lambda: None)

    def retries(self) -> int:
        return self.run.rec.retries.get(REFACTOR_RETRY_KEY, 0)

    @property
    def cmd(self) -> tuple[str, ...]:
        return ("vibe_heal", "cleanup-pr", "--base-branch", f"origin/{self.run.effective_base}")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch)


async def _stop(env: Env) -> _Stop:
    with pytest.raises(_Stop) as exc:
        await env.run.stage_refactor()
    return exc.value


def test_health_spec_shares_the_refactor_retry_key() -> None:
    assert AgentStageSpec(REFACTOR_STAGE, REFACTOR_RETRY_KEY, "health", "health", {}) == HEALTH_SPEC


# ------------------------------------------------------------------ skip notes


async def test_not_configured_note_and_no_command(env: Env) -> None:
    env.detection = VibeHealDetection(False, None)
    await env.run.stage_refactor()
    assert "health: vibe_heal not configured" in env.run.notes
    assert env.fake.vibe_calls() == []
    assert not env.run.health_marker.exists()


async def test_no_commits_note_and_no_command(env: Env) -> None:
    env.fake.ahead = 0
    await env.run.stage_refactor()
    assert "health: no commits on the branch" in env.run.notes
    assert env.fake.vibe_calls() == []
    assert ("git", "rev-list", "--count", f"origin/{env.run.effective_base}..HEAD") in env.fake.calls


# ------------------------------------------------------------------ command args


async def test_command_without_env_file_uses_origin_prefixed_base(env: Env) -> None:
    await env.run.stage_refactor()
    assert env.fake.vibe_calls() == [("vibe_heal", "cleanup-pr", "--base-branch", f"origin/{env.run.opt.base_branch}")]


async def test_command_with_env_file(env: Env) -> None:
    env.detection = VibeHealDetection(True, ENV_FILE)
    await env.run.stage_refactor()
    assert env.fake.vibe_calls() == [(*env.cmd, "--env-file", str(ENV_FILE))]


async def test_command_uses_the_stacked_prework_base(env: Env) -> None:
    env.run.rec.base_branch = "sisyphus/eng-1-prework"
    await env.run.stage_refactor()
    assert env.fake.vibe_calls() == [("vibe_heal", "cleanup-pr", "--base-branch", "origin/sisyphus/eng-1-prework")]
    assert ("git", "rev-list", "--count", "origin/sisyphus/eng-1-prework..HEAD") in env.fake.calls


# ------------------------------------------------------------------ exit codes


async def test_exit_zero_continues_and_writes_marker(env: Env) -> None:
    await env.run.stage_refactor()
    assert env.retries() == 0
    assert env.run.rec.stage_status == "complete"
    assert env.run.health_marker.read_text(encoding="utf-8") == "h0\nh0\n"
    assert env.plan_calls == 0  # no commits since head_before: the gate has nothing to run over


async def test_nonzero_with_commits_is_a_note_and_continues(env: Env) -> None:
    env.fake.vh_rc = 3
    env.fake.vh_hook = lambda fake: fake.commit("vibe_heal fix")
    await env.run.stage_refactor()
    assert any("health: vibe_heal cleanup-pr exited 3 after 1 commits: vh boom" in n for n in env.run.notes)
    assert env.retries() == 0
    assert env.run.health_marker.read_text(encoding="utf-8") == "h0\nh1\n"
    assert env.plan_calls == 1


async def test_nonzero_without_commits_stops_at_c5_with_one_retry(env: Env) -> None:
    env.fake.vh_rc = 3
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert stop.detail == "vibe_heal cleanup-pr failed (exit 3): vh boom"
    assert env.retries() == 1
    assert not env.run.health_marker.exists()


# ------------------------------------------------------------------ leftover edits


async def test_leftover_edits_are_committed_before_the_command(env: Env) -> None:
    env.fake.dirty = " M a.py\n"
    await env.run.stage_refactor()
    commit = ("git", "commit", "-m", HEALTH_LEFTOVER_MESSAGE)
    assert env.fake.index(("git", "add", "-u")) < env.fake.index(commit) < env.fake.index(env.cmd)
    assert env.fake.messages == [HEALTH_LEFTOVER_MESSAGE]
    assert env.fake.dirty == ""
    assert any("committed leftover vibe_heal edits before cleanup-pr as h1" in n for n in env.run.notes)
    # The gate base is HEAD before that commit, so the gate covers it.
    assert env.run.health_marker.read_text(encoding="utf-8") == "h0\nh1\n"
    assert env.plan_calls == 1


async def test_leftover_edits_are_committed_after_the_command(env: Env) -> None:
    def dirty(fake: Fake) -> None:
        fake.dirty = " M new.py\n"

    env.fake.vh_hook = dirty
    await env.run.stage_refactor()
    assert env.fake.messages == [HEALTH_LEFTOVER_MESSAGE]
    assert env.fake.index(("git", "commit", "-m", HEALTH_LEFTOVER_MESSAGE)) > env.fake.index(env.cmd)
    assert any("committed leftover vibe_heal edits after cleanup-pr as h1" in n for n in env.run.notes)
    assert env.run.health_marker.read_text(encoding="utf-8") == "h0\nh1\n"


async def test_leftover_edits_after_a_failing_command_do_not_count_as_fix_commits(env: Env) -> None:
    def dirty(fake: Fake) -> None:
        fake.dirty = " M sonar-project.properties\n"

    env.fake.vh_rc = 1
    env.fake.vh_hook = dirty
    stop = await _stop(env)  # non-zero exit, dirty tree, no fix commits: the leftover commit is not a fix
    assert stop.checkpoint == Checkpoint.C5
    assert stop.detail == "vibe_heal cleanup-pr failed (exit 1): vh boom"
    assert env.fake.messages == [HEALTH_LEFTOVER_MESSAGE]  # still committed, so a resume starts clean
    assert env.retries() == 1
    assert not env.run.health_marker.exists()


async def test_leftover_edits_before_a_failing_command_without_new_commits_still_stop(env: Env) -> None:
    env.fake.dirty = " M a.py\n"
    env.fake.vh_rc = 2
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert env.fake.messages == [HEALTH_LEFTOVER_MESSAGE]  # committed before the command, so the tree stays clean
    assert env.retries() == 1


# ------------------------------------------------------------------ marker


async def test_marker_with_matching_head_skips_the_command_on_resume(env: Env) -> None:
    env.run.handoff_dir.mkdir(parents=True, exist_ok=True)
    env.run.health_marker.write_text("h0\nh0\n", encoding="utf-8")
    await env.run.stage_refactor()
    assert "health: vibe_heal cleanup-pr already completed; skipping on resume" in env.run.notes
    assert env.fake.vibe_calls() == []
    assert env.run.health_marker.is_file()


async def test_stale_marker_is_ignored_and_removed(env: Env) -> None:
    env.run.handoff_dir.mkdir(parents=True, exist_ok=True)
    env.run.health_marker.write_text("hX\nhY\n", encoding="utf-8")
    env.fake.vh_hook = lambda fake: fake.commit("vibe_heal fix")
    await env.run.stage_refactor()
    assert len(env.fake.vibe_calls()) == 1
    assert env.run.health_marker.read_text(encoding="utf-8") == "h0\nh1\n"


async def test_stale_marker_is_removed_even_when_the_command_fails(env: Env) -> None:
    env.run.handoff_dir.mkdir(parents=True, exist_ok=True)
    env.run.health_marker.write_text("hX\nhY\n", encoding="utf-8")
    env.fake.vh_rc = 1
    await _stop(env)
    assert not env.run.health_marker.exists()


async def test_marker_is_not_a_markdown_handoff(env: Env) -> None:
    assert env.run.health_marker.name == "health-cleanup.done"
    assert env.run.health_marker.parent == env.run.handoff_dir


# ------------------------------------------------------------------ gate


async def test_gate_runs_over_the_steps_commits(env: Env) -> None:
    env.fake.vh_hook = lambda fake: fake.commit("vibe_heal fix")
    await env.run.stage_refactor()
    assert env.plan_calls == 1
    assert ("make", "check") in env.fake.calls
    assert ("git", "rev-list", "--count", "h0..HEAD") in env.fake.calls


async def test_gate_failure_stops_at_c5_with_health_label(env: Env) -> None:
    env.fake.vh_hook = lambda fake: fake.commit("vibe_heal fix")
    env.fake.gate_rc = 2
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert stop.detail.startswith("health gate failed: 'make check' in ")
    assert "(exit 2): gate boom" in stop.detail
    assert env.retries() == 1
    assert env.run.rec.retries[GATE_FAILED_KEY] == 1


async def test_gate_not_run_reason_is_noted(env: Env) -> None:
    env.fake.vh_hook = lambda fake: fake.commit("vibe_heal fix")
    env.reason = "no gate configured"
    await env.run.stage_refactor()
    assert "health gate not run: no gate configured" in env.run.notes


async def test_no_gate_when_the_step_made_no_commits(env: Env) -> None:
    await env.run.stage_refactor()
    assert env.plan_calls == 0


# ------------------------------------------------------------------ placement and budget


async def test_runs_when_there_are_no_refactor_groups(env: Env) -> None:
    env.groups = []
    await env.run.stage_refactor()
    assert "refactor: no added or heavily modified source files" in env.run.notes
    assert env.agent_calls == []
    assert len(env.fake.vibe_calls()) == 1


async def test_runs_after_the_refactor_agents(env: Env) -> None:
    env.groups = [StackGroup(set="generic", files=("a.py",), tests=(), evidence=(), fallback=True)]
    await env.run.stage_refactor()
    assert env.agent_calls == ["refactor"]
    assert len(env.fake.vibe_calls()) == 1


async def test_does_not_run_when_refactor_is_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(tmp_path)
    world.refactor_enabled = False
    seen: list[bool] = []

    async def health(self: orchestrator._Run, groups_ran: bool) -> None:
        seen.append(groups_ran)

    monkeypatch.setattr(orchestrator._Run, "refactor_health_step", health)
    result = await world.run()
    assert result.stages_skipped == ("refactor",)
    assert seen == []


async def test_retry_budget_is_shared_with_the_refactor_agents(env: Env) -> None:
    env.run.rec.increment_retry(REFACTOR_RETRY_KEY)
    env.fake.vh_rc = 3
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert env.retries() == 2  # the health failure adds to the count the refactor agents already used


async def test_exhausted_refactor_budget_blocks_the_health_step(env: Env) -> None:
    for _ in range(orchestrator.DEFAULT_MAX_RETRY_CYCLES):
        env.run.rec.increment_retry(REFACTOR_RETRY_KEY)
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert "not launching again" in stop.detail
    assert env.fake.vibe_calls() == []
