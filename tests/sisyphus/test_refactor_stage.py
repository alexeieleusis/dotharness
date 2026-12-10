"""``_Run.stage_refactor``: the per-group loop, completion and scope check, and the gate call."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from dotharness.paths import data_dir
from dotharness.sisyphus import orchestrator
from dotharness.sisyphus.orchestrator import GATE_FAILED_KEY, REFACTOR_RETRY_KEY, OrchestratorError, _Stop
from dotharness.sisyphus.prework_inputs import VibeHealDetection
from dotharness.sisyphus.rails import Checkpoint
from dotharness.sisyphus.stack import StackGroup
from dotharness.sisyphus.subproc import CommandResult
from tests.sisyphus.test_orchestrator import ITEM, World


class Fake:
    """Scripted git plus gate commands, with a mutable HEAD, branch and dirty state."""

    def __init__(self, branch: str) -> None:
        self.branch = branch
        self.head = "h0"
        self.dirty = ""
        self.diff = ""
        self.commits = 0
        self.rebased: dict[
            str, str
        ] = {}  # recorded id -> merge-base of origin/<base> and HEAD, for ids that are no longer ancestors
        self.ancestor_rc: int | None = None  # forces the --is-ancestor return code when set
        self.gate_rc = 0
        self.calls: list[tuple[str, ...]] = []

    async def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
        a = tuple(argv)
        self.calls.append(a)
        if a[0] != "git":
            return CommandResult(self.gate_rc, "", "gate boom" if self.gate_rc else "")
        if a[1:] == ("rev-parse", "HEAD"):
            return CommandResult(0, f"{self.head}\n", "")
        if a[1:] == ("rev-parse", "--abbrev-ref", "HEAD"):
            return CommandResult(0, f"{self.branch}\n", "")
        if a[1] == "merge-base":
            if a[2] == "--is-ancestor":
                rc = self.ancestor_rc if self.ancestor_rc is not None else (1 if a[3] in self.rebased else 0)
                return CommandResult(rc, "", "fatal: bad object" if rc > 1 else "")
            return CommandResult(0, f"{next(iter(self.rebased.values()))}\n", "")  # merge-base origin/<base> HEAD
        if a[1] == "status":
            return CommandResult(0, self.dirty, "")
        if a[1] == "diff":
            return CommandResult(0, self.diff, "")
        if a[1] == "rev-list":
            return CommandResult(0, f"{self.commits}\n", "")
        raise AssertionError(a)


def G(name: str, files: tuple[str, ...] = ("a.py",), tests: tuple[str, ...] = ()) -> StackGroup:
    return StackGroup(set=name, files=files, tests=tests, evidence=(), fallback=name == "generic")


class Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = World(tmp_path)
        w = self.world
        self.fake = Fake("")
        self.run = orchestrator._Run(ITEM, w.config(), w.options(), w.agent, self.fake, w, w.clock, w)
        self.fake.branch = self.run.branch
        self.groups: list[StackGroup] = []
        self.ratios: dict[str, float] = {}
        self.agent_calls: list[dict[str, Any]] = []
        self.on_agent: Callable[[str], None] = lambda s: None
        self.write_handoff = True
        self.handoff_text = "- Edits to existing files: none\n"
        self.prepared = 0
        self.plan_calls = 0
        self.reason: str | None = None
        self.plan: list[tuple[Path, str]] = [(tmp_path, "make check")]
        self.times: list[str] = []
        self.heads_at_agent: list[str] = []
        self.entries_at_agent: list[list[str]] = []
        run = self.run

        async def groups_() -> tuple[tuple[StackGroup, ...], dict[str, float]]:
            return tuple(self.groups), dict(self.ratios)

        async def prepare() -> None:
            self.prepared += 1

        async def agent(stage: str, **kw: Any) -> None:
            assert stage == "refactor"
            self.agent_calls.append(kw)
            s = kw["extra_values"]["refactor_set"]
            self.heads_at_agent.append(self.fake.head)
            self.entries_at_agent.append([e["set"] for e in run.read_refactor_input()])
            if self.write_handoff:
                run.handoff_dir.mkdir(parents=True, exist_ok=True)
                run.refactor_handoff_path(s).write_text(self.handoff_text, encoding="utf-8")
            self.on_agent(s)

        async def plan_() -> tuple[list[tuple[Path, str]], str | None]:
            self.plan_calls += 1
            return self.plan, self.reason

        monkeypatch.setattr(run, "refactor_groups", groups_)
        monkeypatch.setattr(run, "prepare_branch", prepare)
        monkeypatch.setattr(run, "run_agent_stage", agent)
        monkeypatch.setattr(run, "build_gate_plan", plan_)
        monkeypatch.setattr(run, "check_time", lambda: self.times.append("t"))

    def retries(self) -> int:
        return self.run.rec.retries.get(REFACTOR_RETRY_KEY, 0)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    # The health step is covered in test_health_step.py; here vibe_heal is never configured, whatever the host env says.
    monkeypatch.setattr(orchestrator, "vibeheal_configured", lambda repo, config_dir: VibeHealDetection(False, None))
    return Env(tmp_path, monkeypatch)


async def _stop(env: Env) -> _Stop:
    with pytest.raises(_Stop) as exc:
        await env.run.stage_refactor()
    return exc.value


async def test_t1_no_files(env: Env) -> None:
    await env.run.stage_refactor()
    assert "refactor: no added or heavily modified source files" in env.run.notes
    assert env.agent_calls == []
    assert env.prepared == 1
    assert env.run.rec.stage == "refactor"
    assert env.run.rec.stage_status == "complete"


async def test_health_step_is_noted_but_does_not_run_when_not_configured(env: Env) -> None:
    await env.run.stage_refactor()
    assert "health: vibe_heal not configured" in env.run.notes
    assert not [c for c in env.fake.calls if c[0] == "vibe_heal"]


async def test_empty_group_dropped(env: Env) -> None:
    env.groups = [G("fastapi", files=())]
    await env.run.stage_refactor()
    assert env.agent_calls == []
    assert "refactor: no added or heavily modified source files" in env.run.notes


async def test_t2_no_commits_no_gate(env: Env) -> None:
    env.groups = [G("generic")]
    await env.run.stage_refactor()
    assert len(env.agent_calls) == 1
    assert env.plan_calls == 0
    kw = env.agent_calls[0]
    assert kw["prompt_file"] == orchestrator.REFACTOR_PROMPT_FILE
    assert kw["extra_values"] == {
        "refactor_set": "generic",
        "group_files": "a.py",
        "modified_files": "none",
        "input_file": str(env.run.refactor_input_path),
    }


async def test_group_files_newline_joined(env: Env) -> None:
    env.groups = [G("generic", files=("a.py", "b.py"))]
    await env.run.stage_refactor()
    assert env.agent_calls[0]["extra_values"]["group_files"] == "a.py\nb.py"


async def test_t3_passing_gate(env: Env) -> None:
    env.groups = [G("generic")]
    env.fake.commits = 2
    await env.run.stage_refactor()
    assert env.plan_calls == 1
    assert ("make", "check") in env.fake.calls
    assert env.retries() == 0
    assert GATE_FAILED_KEY not in env.run.rec.retries
    assert not env.run.gated
    assert not list(data_dir().rglob("build_gate_*.json"))  # the refactor gate writes no gate record
    assert ("git", "rev-list", "--count", "h0..HEAD") in env.fake.calls


async def test_t4_gate_not_run(env: Env) -> None:
    env.groups = [G("generic")]
    env.fake.commits = 1
    env.reason = "no gate configured"
    await env.run.stage_refactor()
    assert "refactor gate not run: no gate configured" in env.run.notes
    assert ("make", "check") not in env.fake.calls
    assert not list(data_dir().rglob("build_gate_*.json"))  # a not-run refactor gate writes no gate record
    assert not any("gate record" in n for n in env.run.notes)


async def test_t5_failing_gate(env: Env) -> None:
    env.groups = [G("generic")]
    env.fake.commits = 1
    env.fake.gate_rc = 2
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert "refactor gate failed: 'make check' in " in stop.detail
    assert "(exit 2): gate boom" in stop.detail
    assert env.retries() == 1
    assert env.run.rec.retries[GATE_FAILED_KEY] == 1


async def test_gate_failure_none_is_defensive(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.groups = [G("generic")]
    env.fake.commits = 1

    async def failed(plan: Any) -> bool:
        return True

    monkeypatch.setattr(env.run, "run_gate_plan", failed)
    stop = await _stop(env)
    assert stop.detail == "refactor gate failed"
    assert env.retries() == 1


async def test_t6_two_groups_head_before(env: Env) -> None:
    env.groups = [G("fastapi"), G("generic", files=("b.py",))]

    def commit(s: str) -> None:
        if s == "fastapi":
            env.fake.head = "h1"
            env.fake.commits = 1

    env.on_agent = commit
    await env.run.stage_refactor()
    assert env.entries_at_agent == [["fastapi"], ["fastapi", "generic"]]  # a group is recorded just before its call
    heads = {e["set"]: e["head_before"] for e in env.run.read_refactor_input()}
    assert heads == {"fastapi": "h0", "generic": "h1"}
    assert env.heads_at_agent == ["h0", "h1"]


async def test_t7_all_problems_one_message(env: Env) -> None:
    env.groups = [G("generic")]
    env.fake.dirty = "?? x.py\n"
    env.fake.branch = "elsewhere"
    env.write_handoff = False
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert stop.detail.startswith("the refactor agent ended before group generic was complete; ")
    assert "checkout is on 'elsewhere', expected " in stop.detail
    assert "uncommitted changes: ?? x.py" in stop.detail
    assert "no handoff for set generic" in stop.detail
    assert "out-of-scope" not in stop.detail
    assert not any(c[1] == "diff" for c in env.fake.calls)
    assert env.retries() == 1


@pytest.mark.parametrize("problem", ["dirty", "branch", "handoff"])
async def test_t7_each_problem_alone(env: Env, problem: str) -> None:
    env.groups = [G("generic")]
    if problem == "dirty":
        env.fake.dirty = " M a.py\n"
    elif problem == "branch":
        env.fake.branch = "other"
    else:
        env.write_handoff = False
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert "; " not in stop.detail.split("complete; ", 1)[1]
    assert env.retries() == 1


async def test_t8_scope_violation(env: Env) -> None:
    env.groups = [G("generic")]
    env.fake.diff = "M\0other.py\0D\0gone.py\0A\0new.py\0"
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert "out-of-scope edits: M other.py, D gone.py" in stop.detail
    assert ("git", "diff", "--no-renames", "--name-status", "-z", "h0..HEAD") in env.fake.calls
    assert env.retries() == 1


async def test_scope_honours_listed_edits(env: Env) -> None:
    env.groups = [G("generic")]
    env.fake.diff = "M\0other.py\0"
    env.handoff_text = "- Edits to existing files: other.py (needed)\n"
    await env.run.stage_refactor()
    assert env.retries() == 0


async def test_t9_check_time_between_groups(env: Env) -> None:
    env.groups = [G("a"), G("b", files=("b.py",)), G("generic", files=("c.py",))]
    await env.run.stage_refactor()
    assert len(env.times) == 2


async def test_t9_not_before_first(env: Env) -> None:
    env.groups = [G("generic")]
    await env.run.stage_refactor()
    assert env.times == []


async def test_t10_budget_spent(env: Env) -> None:
    env.run.rec.retries[REFACTOR_RETRY_KEY] = 3
    env.groups = [G("generic")]
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert stop.detail == "refactor already failed 3 retry cycles; not launching again"
    assert env.prepared == 0
    assert env.agent_calls == []


async def test_t11_resume_skips_agent(env: Env) -> None:
    env.groups = [G("generic")]
    await env.run.record_group_entry(env.groups[0])
    env.run.refactor_handoff_path("generic").write_text("- Edits to existing files: none\n", encoding="utf-8")
    env.fake.head = "h9"
    env.fake.commits = 1
    await env.run.stage_refactor()
    assert env.agent_calls == []
    assert env.run.read_refactor_input()[0]["head_before"] == "h0"  # recorded before HEAD moved, kept
    assert ("git", "rev-list", "--count", "h0..HEAD") in env.fake.calls
    assert ("make", "check") in env.fake.calls


async def test_t11_resume_skip_reruns_scope_check(env: Env) -> None:
    env.groups = [G("generic")]
    await env.run.record_group_entry(env.groups[0])
    env.run.refactor_handoff_path("generic").write_text("x\n", encoding="utf-8")
    env.fake.diff = "M\0other.py\0"
    stop = await _stop(env)
    assert "out-of-scope edits" in stop.detail
    assert env.agent_calls == []


async def test_t12_resume_dirty_reruns_agent(env: Env) -> None:
    env.groups = [G("generic")]
    await env.run.record_group_entry(env.groups[0])
    env.run.refactor_handoff_path("generic").write_text("x\n", encoding="utf-8")
    env.fake.dirty = " M a.py\n"

    def clean(s: str) -> None:
        env.fake.dirty = ""

    env.on_agent = clean
    env.fake.head = "h5"
    await env.run.stage_refactor()
    assert len(env.agent_calls) == 1
    assert env.run.read_refactor_input()[0]["head_before"] == "h0"


async def test_t12_resume_missing_handoff_reruns_agent(env: Env) -> None:
    env.groups = [G("generic")]
    await env.run.record_group_entry(env.groups[0])
    await env.run.stage_refactor()
    assert len(env.agent_calls) == 1


async def test_t13_stop_ends_stage(env: Env) -> None:
    env.groups = [G("fastapi"), G("generic", files=("b.py",))]
    env.write_handoff = False
    await _stop(env)
    assert len(env.agent_calls) == 1
    assert [e["set"] for e in env.run.read_refactor_input()] == ["fastapi"]


async def test_agent_stop_propagates(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.groups = [G("fastapi"), G("generic", files=("b.py",))]

    async def boom(stage: str, **kw: Any) -> None:
        raise _Stop(Checkpoint.C3, "need an answer")

    monkeypatch.setattr(env.run, "run_agent_stage", boom)
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C3
    assert env.retries() == 0


async def test_no_no_commits_error(env: Env) -> None:
    env.groups = [G("generic")]
    try:
        await env.run.stage_refactor()
    except OrchestratorError as exc:  # pragma: no cover
        pytest.fail(str(exc))


async def test_modified_ratios_reach_input_entry(env: Env) -> None:
    env.groups = [G("generic", files=("a.py", "b.py"))]
    env.ratios = {"b.py": 0.75, "elsewhere.py": 0.6}
    await env.run.stage_refactor()
    entry = env.run.read_refactor_input()[0]
    assert entry["files"] == ["a.py", "b.py"]
    assert entry["modified"] == [{"path": "b.py", "ratio": 0.75}]
    assert env.agent_calls[0]["extra_values"]["modified_files"] == "b.py (75%)"


async def _resume_after_rebase(env: Env) -> None:
    """A recorded group whose ``head_before`` ("h0") is no longer an ancestor of HEAD; the merge-base is "m0"."""
    env.groups = [G("generic")]
    await env.run.record_group_entry(env.groups[0])
    env.run.refactor_handoff_path("generic").write_text("- Edits to existing files: none\n", encoding="utf-8")
    env.fake.head = "h9"
    env.fake.commits = 1
    env.fake.rebased = {"h0": "m0"}


async def test_rebase_without_agent_edits_uses_merge_base(env: Env) -> None:
    await _resume_after_rebase(env)
    await env.run.stage_refactor()
    assert env.retries() == 0
    assert ("git", "diff", "--no-renames", "--name-status", "-z", "m0..HEAD") in env.fake.calls
    assert ("git", "rev-list", "--count", "m0..HEAD") in env.fake.calls
    assert not any("h0..HEAD" in c for c in env.fake.calls)


async def test_rebase_still_reports_agent_out_of_scope_edit(env: Env) -> None:
    await _resume_after_rebase(env)
    env.fake.diff = "M\0other.py\0"
    stop = await _stop(env)
    assert stop.checkpoint == Checkpoint.C5
    assert "out-of-scope edits: M other.py" in stop.detail
    assert env.retries() == 1


async def test_no_rebase_uses_recorded_id_without_note(env: Env) -> None:
    await _resume_after_rebase(env)
    env.fake.rebased = {}
    await env.run.stage_refactor()
    assert ("git", "rev-list", "--count", "h0..HEAD") in env.fake.calls
    assert not any(c[1:2] == ("merge-base",) and "--is-ancestor" not in c for c in env.fake.calls)
    assert not any("merge-base" in n for n in env.run.notes)


async def test_unexpected_is_ancestor_code_raises(env: Env) -> None:
    await _resume_after_rebase(env)
    env.fake.ancestor_rc = 128
    with pytest.raises(OrchestratorError, match=r"h0.*bad object"):
        await env.run.stage_refactor()


async def test_substitution_notes_both_ids_and_keeps_input_file(env: Env) -> None:
    await _resume_after_rebase(env)
    await env.run.stage_refactor()
    assert any("h0" in n and "m0" in n for n in env.run.notes)
    assert env.run.read_refactor_input()[0]["head_before"] == "h0"


async def test_empty_merge_base_raises(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    await _resume_after_rebase(env)
    env.fake.rebased = {"h0": ""}
    with pytest.raises(OrchestratorError, match="merge-base"):
        await env.run.stage_refactor()


async def test_refactor_groups_measure_from_merge_base_after_rebase(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    await _resume_after_rebase(env)
    tips: list[str] = []

    async def name_status(tip: str = "HEAD") -> list[tuple[str, str]]:
        tips.append(tip)
        return []

    monkeypatch.setattr(env.run, "_name_status", name_status)
    await orchestrator._Run.refactor_groups(env.run)  # Env stubs the bound method
    assert tips == ["m0"]


async def test_effective_head_before_excludes_upstream_commits_after_rebase_onto_newer_base(tmp_path: Path) -> None:
    """Real git: main moves A -> B, the branch (A -> h0) is rebased to B -> h0'; the range must not hold B."""
    import subprocess
    from types import SimpleNamespace

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],  # noqa: S607
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a")
    git("add", "a.txt")
    git("commit", "-qm", "A")
    git("checkout", "-qb", "feature")
    (tmp_path / "f.txt").write_text("f")
    git("add", "f.txt")
    git("commit", "-qm", "h0")
    h0 = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    (tmp_path / "docs.md").write_text("x")
    git("add", "docs.md")
    git("commit", "-qm", "B")
    new_base = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", new_base)
    git("checkout", "-q", "feature")
    git("rebase", "-q", "main")

    async def run_git(*args: str, ok: bool = True) -> CommandResult:
        p = subprocess.run(
            ["git", *args],  # noqa: S607
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        return CommandResult(p.returncode, p.stdout, p.stderr)

    notes: list[str] = []
    stub = SimpleNamespace(git=run_git, note=notes.append)
    substitute = await orchestrator._Run.effective_head_before(stub, h0, "main")  # ty: ignore[invalid-argument-type]
    assert substitute == new_base
    assert git("diff", "--name-only", f"{substitute}..HEAD") == "f.txt"
    assert any(h0 in n and new_base in n for n in notes)
