"""Orchestrator tests: every external effect (agent, subprocess, PR client) is a fake.

Only the intake stage's own ``git status`` snapshot touches a real (temporary) git repository.
No test runs an agent, harness, spec-prism-flow, gh or ``git push``.
"""

# ruff: noqa: TRY003
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dotharness.code_host.errors import CodeHostError
from dotharness.code_host.limits import DISCLAIMER, DISCLAIMER_SUFFIX_LEN, append_disclaimer
from dotharness.paths import data_dir
from dotharness.sisyphus import orchestrator, pick
from dotharness.sisyphus.cleanup import PrInfo
from dotharness.sisyphus.config import (
    DigestConfig,
    LimitsConfig,
    ProjectConfig,
    RefactorConfig,
    SisyphusConfig,
    SourceConfig,
    WorkItemSource,
)
from dotharness.sisyphus.digest import DigestWriteError
from dotharness.sisyphus.intake import resolve_brief_path
from dotharness.sisyphus.lock import LockHeld, clone_lock
from dotharness.sisyphus.orchestrator import (
    CommandResult,
    OrchestratorError,
    OrchestratorOptions,
    PullRequest,
    branch_name,
    build_orchestration_prompt,
    default_subprocess_runner,
    dump_spf_config,
    package_dirs,
    plan_dir_name,
    read_build_commands,
    read_gate_entries,
    run_item,
    stop_report_path,
)
from dotharness.sisyphus.paths import knowledge_file
from dotharness.sisyphus.rails import Checkpoint, parse_push_argv
from dotharness.sisyphus.runrecord import RunRecord
from dotharness.sisyphus.stoprecord import build_abandoned_record, read_stop_record, write_stop_record
from tests.sisyphus.conftest import forbidden_imports

ITEM = "#1"  # a valid code host reference: the shared world is host-backed (the fake fetcher renders the ticket)


async def fake_fetch_ticket(ref: str) -> str:
    """Stands in for the code host ticket fetcher: fixed rendered ticket text for any reference."""
    return f"# Ticket {ref}\n\nTitle: fake ticket\n"


QITEM = shlex.quote(ITEM)  # the resume command quotes the `#` so a shell does not read it as a comment

SHA1 = "1" * 40
SHA2 = "2" * 40
SHA3 = "3" * 40
BRIEF_NONE = "# Brief\n\n## Open decisions log\n\nNone\n"
BRIEF_OPEN = "# Brief\n\n## Open decisions log\n\n1. Which tracker?\n"
TODAY = datetime(2026, 1, 2, tzinfo=UTC)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)  # noqa: S607


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class World:
    """Shared event log plus the three fakes, wired to one temporary world."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.disclaimer = True
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "t@example.com")
        _git(self.repo, "config", "user.name", "t")
        (self.repo / "tools" / "pkg").mkdir(parents=True)
        (self.repo / "tools" / "pkg" / "Makefile").write_text("check:\n")
        (self.repo / "tracked.txt").write_text("one\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "init")
        self.phases = tmp_path / "phases"
        self.phases.mkdir()
        self.clock = Clock()
        self.events: list[str] = []
        self.shell_calls: list[tuple[tuple[str, ...], Path | None]] = []
        # agent behaviour
        self.brief_text = BRIEF_NONE
        self.leaves = 2
        self.write_handoffs = True
        self.short_handoff_names = False  # agents write NN-name.md without the trailing -leaf
        self.handoff_text = "done"
        self.dirty_after_build = False
        self.plan_stop: dict | None = None
        self.build_stops: list[dict | None] = []
        self.agent_prompts: list[str] = []
        self.touch_repo_in_intake = False
        self.requirements: str | None = None  # written to the plan dir (with a matching manifest) when set
        self.git_log = ""
        self.git_log_rc = 0
        self.log_calls: list[list[str]] = []
        self.tree = ""  # NUL-separated `git ls-tree` listing of origin/<base>
        self.tree_rc = 0
        self.tree_calls: list[list[str]] = []
        # git behaviour
        self.head = SHA1
        self.remote_head = SHA1
        self.remote_exists = False
        self.branch_exists = False
        self.ancestor_rc = 0
        self.ancestor_rc_after_pr = 0
        self.push_rc = 0
        self.fetch_rc = 0
        self.ff_rc = 0
        self.ahead = "1"
        self.current_branch: str | None = None
        self.changed = "top.md\ntools/pkg/x.py\n"  # root and a package dir: build.commands run at the root only
        self.gate_rc = 0
        self.dirty = ""
        self.checkouts: list[str] = []
        self.detached: list[str] = []  # `git checkout --detach <ref>` targets (intake preparation)
        self.origin_heads: dict[str, str] = {"base-branch": SHA1, "main": SHA1}  # branch -> origin sha
        self.local_heads: dict[str, str] = {}  # base-like local branches -> sha
        self.ls_remote_rc: int | None = None  # forced `ls-remote --exit-code` exit code (e.g. 128)
        self.detach_rc = 0
        self.branch_present_after_pr = False  # the local branch is still there when the cleanup probes for it
        self.branch_cmds: list[list[str]] = []
        # PR client behaviour
        self.existing_pr: PullRequest | None = None
        self.opened: list[tuple[str, str, str, str]] = []
        self.client_error: CodeHostError | None = None
        self.pr_info: PrInfo | None = None
        self.pr_state_error: CodeHostError | None = None
        self.pr_state_refs: list[str] = []
        self.find_calls = 0
        # label remover behaviour
        self.item = ITEM
        self.fetch_ticket: Callable[[str], Awaitable[str]] | None = fake_fetch_ticket
        self.source: WorkItemSource | None = WorkItemSource(kind="github")
        self.label_calls: list[tuple[int, str]] = []
        self.label_error: Exception | None = None
        self.no_host = False  # no code host: pr_client=None, every host call and every `gh` argv is a failure
        self.no_label_remover = False  # pass label_remover=None (host cannot remove a label)
        # config
        self.limits = LimitsConfig()
        self.refactor_enabled = True
        (self.repo / ".spec-prism-flow.toml").write_text('[build]\ncommands = ["make check", "make test"]\n')

    # ---- config / options
    def config(self) -> SisyphusConfig:
        return SisyphusConfig(
            project=ProjectConfig(
                repo_dir=str(self.repo),
                workspace_dir=str(self.tmp / "ws"),
                brief_path_template="<workspace_dir>/<item-id>/brief.md",
                disclaimer=self.disclaimer,
            ),
            source=SourceConfig(work_item=self.source),
            limits=self.limits,
            digest=DigestConfig(path_template=str(self.tmp / "digest-<date>.md")),
            refactor=RefactorConfig(enabled=self.refactor_enabled),
        )

    def options(self, **kw: object) -> OrchestratorOptions:
        base = OrchestratorOptions(
            base_branch="base-branch",
            phase_dir=self.phases,
            lock_dir=self.tmp / "locks",
        )
        return replace(base, **kw)

    # ---- fakes
    async def agent(self, prompt: str) -> None:
        self.agent_prompts.append(prompt)
        match = re.search(r"Save the brief file to (\S+)\.", prompt)
        if match:
            self.events.append("agent:intake")
            brief = Path(match.group(1))
            brief.parent.mkdir(parents=True, exist_ok=True)
            brief.write_text(self.brief_text)
            if self.touch_repo_in_intake:
                (self.repo / "tracked.txt").write_text("changed\n")
            return
        stage_match = re.search(r"Stage to run now: `(\w+)`", prompt)
        assert stage_match is not None
        stage = stage_match.group(1)
        self.events.append(f"agent:{stage}")
        stop_match = re.search(r"Stop report file: (\S+)", prompt)
        assert stop_match is not None
        stop_path = Path(stop_match.group(1))
        if stage == "plan":
            self.clock.now += 0
            for i in range(self.leaves):
                (self.phases / f"{i:02d}-leaf{i}-leaf.md").write_text("x")
            if self.requirements is not None:
                plan_dir = self.tmp / "ws" / orchestrator.plan_dir_name(self.item)
                plan_dir.mkdir(parents=True, exist_ok=True)
                (plan_dir / "requirements.md").write_text(self.requirements)
                manifest = {"brief": str(resolve_brief_path(self.config(), self.item))}
                (plan_dir / "init_manifest.json").write_text(json.dumps(manifest))
            if self.plan_stop:
                stop_path.write_text(json.dumps(self.plan_stop))
        else:
            self._build(stop_path)

    def _build(self, stop_path: Path) -> None:
        stop = self.build_stops.pop(0) if self.build_stops else None
        if stop:
            stop_path.write_text(json.dumps(stop))
        if self.dirty_after_build:
            self.dirty = " M src/x.tsx\n"
        if not stop and self.write_handoffs:
            handoffs = self.tmp / "ws" / orchestrator.plan_dir_name(self.item) / "handoffs"
            handoffs.mkdir(parents=True, exist_ok=True)
            for i in range(self.leaves):
                suffix = "" if self.short_handoff_names else "-leaf"
                (handoffs / f"{i:02d}-leaf{i}{suffix}.md").write_text(self.handoff_text)

    async def shell(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
        a = list(argv)
        self.shell_calls.append((tuple(a), cwd))
        if a[0] == "git":
            return self._git(a[1:])
        if a[0] == "make":
            self.events.append(f"gate:{' '.join(a)}@{cwd.name if cwd else None}")
            return CommandResult(self.gate_rc, "", "gate failed" if self.gate_rc else "")
        if a[0] == "gh":
            raise AssertionError(f"gh must not run without a code host: {a}")
        raise AssertionError(f"unexpected command {a}")

    def _git(self, a: list[str]) -> CommandResult:  # noqa: C901
        sub = a[0]
        if sub == "fetch":
            return CommandResult(self.fetch_rc, "", "network down" if self.fetch_rc else "")
        if sub == "rev-parse" and a[1] == "--verify" and a[-1].removeprefix("refs/heads/") in self.local_heads:
            return CommandResult(0, f"{SHA1}\n")
        if sub == "rev-parse" and a[1] == "--verify" and a[-1] in {"refs/heads/base-branch", "refs/heads/main"}:
            return CommandResult(1)
        if sub == "rev-parse" and len(a) == 2 and a[1] in self.local_heads:
            return CommandResult(0, f"{self.local_heads[a[1]]}\n")
        if sub == "rev-parse" and len(a) == 2 and a[1].startswith("origin/"):
            return CommandResult(0, f"{self.origin_heads[a[1][7:]]}\n")
        if sub == "rev-parse" and a[1] == "--verify":
            present = self.branch_exists or (
                self.branch_present_after_pr and (self.existing_pr is not None or (self.no_host and self._pushed()))
            )
            return CommandResult(0 if present else 1)
        if sub == "rev-parse" and a[1].startswith("refs/heads/"):
            return CommandResult(0, f"{SHA1}\n")
        if sub == "branch":
            self.branch_cmds.append(a)
            if a[1] == "-d":
                self.branch_present_after_pr = False
            return CommandResult(0)
        if sub == "status":
            return CommandResult(0, self.dirty)
        if sub == "log":
            self.log_calls.append(a)
            return CommandResult(self.git_log_rc, self.git_log, "boom" if self.git_log_rc else "")
        if sub == "checkout" and a[1] == "--detach" and a[-1] != "FETCH_HEAD":
            self.detached.append(a[-1])
            self.current_branch = None
            return CommandResult(self.detach_rc, "", "cannot checkout" if self.detach_rc else "")
        if sub == "checkout":
            self.checkouts.append(a[-1])
            if a[1] == "-b":
                self.current_branch = a[2]
            else:
                self.current_branch = a[1]
            return CommandResult(0)
        if sub == "rev-parse" and a[1:] == ["--abbrev-ref", "HEAD"]:
            return CommandResult(0, f"{self.current_branch}\n")
        if sub == "rev-list":
            return CommandResult(0, f"{self.ahead}\n")
        if sub == "ls-remote" and "--exit-code" in a:
            if self.ls_remote_rc is not None:
                return CommandResult(self.ls_remote_rc, "", "could not read from remote")
            return (
                CommandResult(0, f"{SHA1}\t{a[-1]}\n")
                if a[-1].removeprefix("refs/heads/") in self.origin_heads and a[-1].startswith("refs/heads/")
                else CommandResult(2)
            )
        if sub == "ls-remote":
            return CommandResult(0, f"{SHA1}\trefs/heads/{a[-1]}\n" if self.remote_exists else "")
        if sub == "merge-base":
            after_pr = self.existing_pr is not None or (self.no_host and self._pushed())
            return CommandResult(self.ancestor_rc_after_pr if after_pr else self.ancestor_rc)
        if sub == "push":
            self.events.append(f"git {' '.join(a)}")
            return CommandResult(self.push_rc, "", "denied" if self.push_rc else "")
        if sub == "rev-parse" and a[1] == "HEAD":
            return CommandResult(0, f"{self.head}\n")
        if sub == "rev-parse" and a[1] == "FETCH_HEAD":
            return CommandResult(0, f"{self.remote_head}\n")
        if sub == "diff":
            return CommandResult(0, self.changed)
        if sub == "ls-tree":  # the pre-work set listing; by default no plan Scope names a file, so the stage ends early
            self.tree_calls.append(a)
            return CommandResult(self.tree_rc, self.tree, "no such ref" if self.tree_rc else "")
        if sub == "merge":
            if self.ff_rc == 0:
                self.head = self.remote_head
            return CommandResult(self.ff_rc)
        raise AssertionError(f"unexpected git {a}")

    def _pushed(self) -> bool:
        return any(e.startswith("git push") for e in self.events)

    async def find_pr(self, branch: str) -> PullRequest | None:
        assert not self.no_host, "find_pr called without a code host"
        self.find_calls += 1
        self.events.append("find_pr")
        return self.existing_pr

    async def pr_state(self, ref: str) -> PrInfo | None:
        assert not self.no_host, "pr_state called without a code host"
        self.pr_state_refs.append(ref)
        if self.pr_state_error:
            raise self.pr_state_error
        return self.pr_info

    async def open_pr(self, branch: str, base: str, title: str, body: str) -> PullRequest:
        assert not self.no_host, "open_pr called without a code host"
        self.events.append("open_pr")
        if self.client_error:
            raise self.client_error
        self.opened.append((branch, base, title, body))
        self.existing_pr = PullRequest(42, "https://example.test/pr/42")
        return self.existing_pr

    # ---- label remover (the LabelRemover protocol)
    async def remove_label(self, number: int, label: str) -> None:
        self.label_calls.append((number, label))
        if self.label_error:
            raise self.label_error

    # ---- run
    async def run(self, lock_held: bool = False, **kw: object) -> orchestrator.RunResult:
        return await run_item(
            self.item,
            self.config(),
            self.options(**kw),
            lock_held=lock_held,
            fetch_ticket=self.fetch_ticket,
            agent_runner=self.agent,
            subprocess_runner=self.shell,
            pr_client=None if self.no_host else self,
            label_remover=None if self.no_label_remover else self,
            clock=self.clock,
            today=TODAY,
        )

    def digest_text(self) -> str:
        # a digest is never overwritten: later runs of the same day land in -2, -3...; read the latest
        first = self.tmp / "digest-2026-01-02.md"
        later = sorted(self.tmp.glob("digest-2026-01-02-*.md"), key=lambda p: int(p.stem.rsplit("-", 1)[1]))
        return (later[-1] if later else first).read_text()

    def counts(self) -> tuple[int, int, int]:
        return len(self.agent_prompts), len(self.shell_calls), self.find_calls

    def mark_log(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
        log: list[tuple[str, str]] = []
        original = RunRecord.mark_stage

        def spy(rec: RunRecord, stage: str, status: str = "in_progress") -> None:
            log.append((stage, status))
            original(rec, stage, status)

        monkeypatch.setattr(RunRecord, "mark_stage", spy)
        return log


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _needs_you_lines(digest: str, cp: str) -> list[str]:
    section = digest.split("## Needs you")[1].split("## Done")[0]
    return [line for line in section.splitlines() if f"[{cp}]" in line]


def _assert_stop(world: World, result: orchestrator.RunResult, cp: Checkpoint) -> None:
    assert result.checkpoint is cp
    assert not result.completed
    assert RunRecord.open(world.tmp / "ws", ITEM).checkpoint == cp.value
    assert len(_needs_you_lines(world.digest_text(), cp.value)) == 1


# ------------------------------------------------------------------ AC1, happy path


async def test_stage_order_and_record_writes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    log = world.mark_log(monkeypatch)
    result = await world.run()
    assert result.completed
    assert result.stages_run == ("intake", "plan", "prework", "build", "refactor", "push", "open-pr")
    expected = []
    for stage in result.stages_run:
        expected += [(stage, "in_progress"), (stage, "complete")]
    assert log == expected  # a record write before and after each stage, in order
    kinds = [e for e in world.events if e.startswith(("agent", "git push", "open_pr", "gate"))]
    assert kinds == [
        "agent:intake",
        "agent:plan",
        "agent:build",
        f"git push origin {branch_name(ITEM)}",
        "open_pr",
        "gate:make check@repo",
        "gate:make test@repo",
    ]


def _gate_record_paths() -> list[Path]:
    return sorted(data_dir().rglob("build_gate_*.json"))


def _gate_records(world: World) -> list[dict]:
    return [json.loads(p.read_text()) for p in _gate_record_paths()]


async def test_happy_path_pr_gate_and_digest(world: World) -> None:
    result = await world.run()
    assert world.opened == [(branch_name(ITEM), "base-branch", "Brief", world.opened[0][3])]  # no owned plan: brief H1
    assert result.pr == PullRequest(42, "https://example.test/pr/42")
    digest = world.digest_text()
    assert "draft PR #42 opened" in digest
    assert "gate passed" in digest
    assert "gate record" not in digest  # no digest note on a successful write (O-1 default)
    assert _gate_records(world) == [{"head_sha": SHA1}]
    assert _gate_record_paths()[0].name == "build_gate_42.json"
    assert _gate_record_paths()[0].parent.name == world.config().project.repo_slug
    assert any(c[0] == ("git", "checkout", "-b", branch_name(ITEM), "origin/base-branch") for c in world.shell_calls)
    # The fake never reports the branch as existing, so the refactor stage's prepare_branch creates it again.
    assert RunRecord.open(world.tmp / "ws", ITEM).retries.get("branch-created", 0) >= 1


def test_base_branch_is_a_parameter_not_a_literal() -> None:
    src = Path(orchestrator.__file__).read_text()
    assert "95_pr-review" not in src
    assert '"main"' not in src.replace('FALLBACK_BASE = "main"', "")  # the one named intake fallback (R3)


async def test_prompts_carry_resolved_paths(world: World) -> None:
    await world.run()
    plan, build = world.agent_prompts[1], world.agent_prompts[2]
    cheat = str(knowledge_file("spec-prism-flow/lifecycle-cheat-sheet.md"))
    assert cheat.endswith("knowledge/spec-prism-flow/lifecycle-cheat-sheet.md")
    for prompt, stage in ((plan, "plan"), (build, "build")):
        assert f"Stage to run now: `{stage}`" in prompt
        assert cheat in prompt
        assert str(knowledge_file("spec-prism-flow/plan-generation-prompt.md")) in prompt
        assert str(knowledge_file("spec-prism-flow/build-execution-prompt.md")) in prompt
        assert f"Target branch (already checked out in that checkout): {branch_name(ITEM)}" in prompt
        assert not re.search(r"<(stage|brief path|handoff dir|target repo dir|target branch|stop report path)>", prompt)


def test_build_prompt_carries_the_test_only_deviation_rule() -> None:
    text = " ".join(knowledge_file("spec-prism-flow/build-execution-prompt.md").read_text().split())
    assert re.search(r"A test-only deviation does not trigger the rules above\.", text)
    assert re.search(r"A test-only deviation contains only new or changed test files", text)
    assert re.search(r"If a phase's deviations include anything besides such tests, the rules above apply", text)
    assert re.search(r"Context for later phases: .*list the tests you added or changed", text)


async def test_build_prompt_handoff_dir_is_the_items_plan_dir_not_the_workspace_root(world: World) -> None:
    await world.run()
    build = world.agent_prompts[2]
    workspace_root = world.tmp / "ws"
    plan_dir = workspace_root / plan_dir_name(ITEM)
    assert str(plan_dir / "handoffs") in build
    # the shared root's handoffs dir must not appear as a path (anchored so it is not a prefix of something else)
    assert not re.search(re.escape(str(workspace_root / "handoffs")) + r"(?![\w.-])", build)


async def test_two_items_get_distinct_handoff_dirs(world: World) -> None:
    other = "#2"
    assert plan_dir_name(other) != plan_dir_name(ITEM)
    await world.run()
    first_prompt = world.agent_prompts[2]
    world.agent_prompts.clear()
    # second item against the same workspace root, through the real run_item with the same fakes
    await run_item(
        other,
        world.config(),
        world.options(),
        lock_held=False,
        fetch_ticket=fake_fetch_ticket,
        agent_runner=world.agent,
        subprocess_runner=world.shell,
        pr_client=world,
        clock=world.clock,
        today=TODAY,
    )
    build_prompts = [p for p in world.agent_prompts if "Stage to run now: `build`" in p]
    assert build_prompts
    workspace_root = world.tmp / "ws"
    first = workspace_root / plan_dir_name(ITEM) / "handoffs"
    second = workspace_root / plan_dir_name(other) / "handoffs"
    assert first != second
    assert str(first) in first_prompt
    assert str(second) not in first_prompt
    assert str(second) in build_prompts[0]
    assert str(first) not in build_prompts[0]


async def test_build_stage_creates_handoff_dir_without_asking_the_agent_to_(world: World) -> None:
    await world.run()
    plan_dir = world.tmp / "ws" / plan_dir_name(ITEM)
    assert (plan_dir / "handoffs").is_dir()
    build = world.agent_prompts[2]
    assert not re.search(r"mkdir", build, re.IGNORECASE)
    for sentence in re.split(r"(?<=[.!?])\s+|\n", build):
        if re.search(r"handoff", sentence, re.IGNORECASE):
            assert not re.search(r"\bcreate\b", sentence, re.IGNORECASE), sentence


# ---------------------------------------------------------------- AC2: checkpoints


async def test_c1_brief_open_decisions(world: World) -> None:
    world.brief_text = BRIEF_OPEN
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C1)
    assert result.stages_run == ()  # intake did not finish its stage in this run
    assert world.events == ["agent:intake"]  # no plan agent, no git


async def test_c2_open_questions_after_overview(world: World) -> None:
    world.plan_stop = {"checkpoint": "C2", "leaf": "", "detail": "Which API version?"}
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C2)
    assert "agent:build" not in world.events
    assert "Which API version?" in world.digest_text()
    assert [c[0] for c in world.shell_calls if c[0][:2] == ("git", "fetch")] == [
        ("git", "fetch", "origin", "base-branch")
    ]  # intake only


async def test_c3_leaf_open_question(world: World) -> None:
    world.build_stops = [{"checkpoint": "C3", "leaf": "13-foo", "detail": "Use A or B?"}]
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C3)
    assert "Use A or B?" in result.detail
    assert not any(c[0][:2] == ("git", "push") for c in world.shell_calls)
    assert world.find_calls == 0


async def test_c4_deviation_changes_later_leaf(world: World) -> None:
    world.build_stops = [{"checkpoint": "C4", "leaf": "13-foo", "detail": "cannot tell"}]
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C4)
    assert not any(c[0][:2] == ("git", "push") for c in world.shell_calls)


async def test_c5_leaf_scope_violation_from_agent(world: World) -> None:
    world.build_stops = [{"checkpoint": "C5", "leaf": "13-foo", "detail": "touched config.py"}]
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C5)
    assert RunRecord.open(world.tmp / "ws", ITEM).retries["build:retry-cycles"] == 1
    assert world.find_calls == 0


async def test_gate_command_failure_completes_and_reports_in_digest(world: World) -> None:
    world.gate_rc = 2
    result = await world.run()
    assert result.completed
    assert result.checkpoint is None
    assert result.pr is not None
    assert _stop(world) is None
    digest = world.digest_text()
    assert re.search(r"gate failed: make check in \S+ \(exit 2\)", digest)
    assert "gate passed" not in digest
    assert "gate command 'make check' failed in" in digest  # Deviations note: command, dir, exit code, tail
    assert "(exit 2): gate failed" in digest
    assert digest.split("## Needs you")[1].lstrip().startswith("None")  # no Needs you entry
    assert world.events.count("gate:make check@repo") == 1  # stopped at the first failure


async def test_gate_failure_writes_no_gate_record(world: World) -> None:
    world.gate_rc = 2
    await world.run()
    assert _gate_record_paths() == []


async def test_gate_record_holds_the_sha_read_before_the_gate_ran(world: World) -> None:
    world.head = SHA2
    await world.run()
    assert _gate_records(world) == [{"head_sha": SHA2}]
    rev_parse = [i for i, c in enumerate(world.shell_calls) if c[0] == ("git", "rev-parse", "HEAD")]
    gate_cmd = [i for i, c in enumerate(world.shell_calls) if c[0][0] == "make"]
    assert any(i < gate_cmd[0] for i in rev_parse)


async def test_gate_record_write_oserror_is_noted_and_does_not_change_the_gate(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(slug: str, number: int, sha: str) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(orchestrator, "write_gate_record", boom)
    result = await world.run()
    assert result.completed
    digest = world.digest_text()
    assert "gate passed" in digest  # self.gated stays true
    assert "gate record not written for PR #42: disk full" in digest
    assert _gate_record_paths() == []


async def test_resumed_open_pr_leaves_exactly_one_valid_gate_record(world: World) -> None:
    await world.run()
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    rec.mark_stage("push", "complete")  # resume at open-pr
    world.existing_pr = PullRequest(42, "https://example.test/pr/42")
    await world.run()
    assert _gate_records(world) == [{"head_sha": SHA1}]


_NOT_RUN_NOTE = "gate not run for PR #42: {}"
_ROOT_UNTOUCHED = "build.commands runs only at the repo root, which this change did not touch"


async def test_gate_not_run_writes_no_record_and_digest_note(world: World) -> None:
    (world.repo / ".spec-prism-flow.toml").write_text("[build]\n")
    result = await world.run()
    assert result.completed
    assert _gate_record_paths() == []
    digest = world.digest_text()
    assert _NOT_RUN_NOTE.format("no build.commands in ") in digest
    assert "gate passed" not in digest


async def test_gate_not_run_no_changed_files_writes_no_record(world: World) -> None:
    world.changed = ""
    assert (await world.run()).completed
    assert _gate_record_paths() == []
    assert _NOT_RUN_NOTE.format("no changed files to gate") in world.digest_text()


async def test_gate_not_run_no_applicable_entry_writes_no_record(world: World) -> None:
    _gate_world(world, '[[build.gate]]\nrun = "make scoped"\npackages = ["elsewhere"]\n')
    assert (await world.run()).completed
    assert _gate_record_paths() == []
    reason = "no [[build.gate]] entry applies to the touched package directories"
    assert _NOT_RUN_NOTE.format(reason) in world.digest_text()


async def test_c5_intake_boundary_violation(world: World) -> None:
    world.touch_repo_in_intake = True
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C5)
    assert world.events == ["agent:intake"]
    assert "tracked.txt" in result.detail
    assert "tracked.txt" in _stop(world).detail
    action = _stop(world).action
    assert "The intake agent changed the target repository" in action
    assert f"sisyphus resume {QITEM}" in action
    assert "retry budget" not in action
    assert "--reset-retries" not in action


async def test_c5_intake_resume_after_manual_revert_reruns_intake(world: World) -> None:
    world.touch_repo_in_intake = True
    _assert_stop(world, await world.run(), Checkpoint.C5)
    _git(world.repo, "checkout", "--", "tracked.txt")  # the user reverts the offending path by hand
    world.touch_repo_in_intake = False
    result = await world.run()
    assert result.checkpoint is not Checkpoint.C5
    assert world.events.count("agent:intake") == 2


async def test_c6_five_leaves(world: World) -> None:
    world.limits = LimitsConfig(max_leaves_per_run=4)
    world.leaves = 5
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C6)
    assert "5 leaves" in result.detail
    assert "agent:build" not in world.events
    assert "Limits hit" in world.digest_text()
    assert "max_leaves_per_run" in world.digest_text().split("## Limits hit")[1]


async def test_four_leaves_is_allowed(world: World) -> None:
    world.limits = LimitsConfig(max_leaves_per_run=4)
    world.leaves = 4
    assert (await world.run()).completed


async def test_c6_leaf_limit_rerun_does_not_replan(world: World) -> None:
    world.limits = LimitsConfig(max_leaves_per_run=4)
    world.leaves = 5
    await world.run()
    plans_before = world.events.count("agent:plan")
    result = await world.run()
    assert result.checkpoint is Checkpoint.C6
    assert world.events.count("agent:plan") == plans_before
    world.limits = LimitsConfig(max_leaves_per_run=5)  # the human raised the limit
    result = await world.run()
    assert result.completed
    assert world.events.count("agent:plan") == plans_before


async def test_c6_run_time_limit(world: World) -> None:
    original = world.agent

    async def slow(prompt: str) -> None:
        await original(prompt)
        world.clock.now += 3 * 3600

    world.agent_prompts = []
    result = await run_item(
        ITEM,
        world.config(),
        world.options(),
        fetch_ticket=fake_fetch_ticket,
        agent_runner=slow,
        subprocess_runner=world.shell,
        pr_client=world,
        clock=world.clock,
        today=TODAY,
    )
    _assert_stop(world, result, Checkpoint.C6)
    assert "agent:plan" not in world.events


async def test_c7_branch_needs_rebase(world: World) -> None:
    world.remote_exists = True
    world.ancestor_rc = 1
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C7)
    assert not any(c[0][:2] == ("git", "push") for c in world.shell_calls)
    assert world.find_calls == 0


async def test_c8_pr_client_failure(world: World) -> None:
    world.client_error = CodeHostError("auth failed")
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C8)
    assert "auth failed" in result.detail
    assert not any(e.startswith("gate") for e in world.events)


async def test_c8_push_failure(world: World) -> None:
    world.push_rc = 1
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C8)
    assert world.find_calls == 0


# ------------------------------------------------- intake base resolution (#177)


def _git_calls(world: World) -> list[tuple[str, ...]]:
    return [c[0][1:] for c in world.shell_calls if c[0][0] == "git"]


async def test_intake_detaches_at_origin_base_before_the_agent(world: World) -> None:
    result = await world.run()
    assert result.completed
    assert world.detached == ["origin/base-branch"]
    calls = _git_calls(world)
    assert calls.index(("status", "--porcelain", "--untracked-files=all")) < calls.index((
        "ls-remote",
        "--exit-code",
        "origin",
        "refs/heads/base-branch",
    ))
    assert ("fetch", "origin", "base-branch") in calls
    assert "git ls-remote" not in world.digest_text()


async def test_intake_starts_from_base_branch_option(world: World) -> None:
    world.origin_heads["develop"] = SHA1
    await world.run(base_branch="develop")
    assert world.detached == ["origin/develop"]


async def test_intake_falls_back_to_local_base(world: World) -> None:
    del world.origin_heads["base-branch"]
    world.local_heads["base-branch"] = SHA2
    assert (await world.run()).completed
    assert world.detached == ["base-branch"]
    assert ("ls-remote", "--exit-code", "origin", "refs/heads/main") not in _git_calls(world)


async def test_intake_falls_back_to_origin_main(world: World) -> None:
    del world.origin_heads["base-branch"]
    assert (await world.run()).completed
    assert world.detached == ["origin/main"]
    assert ("fetch", "origin", "main") in _git_calls(world)


async def test_intake_probe_uses_full_ref_not_tail_pattern(world: World) -> None:
    world.origin_heads.clear()
    world.origin_heads["release/main"] = SHA1
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C8)
    assert ("fetch", "origin", "main") not in _git_calls(world)


async def test_intake_no_candidate_stops_c8_naming_all_three(world: World) -> None:
    world.origin_heads.clear()
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C8)
    for ref in ("origin/base-branch", "local base-branch", "origin/main"):
        assert ref in result.detail
    assert "agent:intake" not in world.events


@pytest.mark.parametrize("source", ["--base flag", "[project].base_branch", "host default branch", "final fallback"])
async def test_intake_c8_names_base_source(world: World, source: str) -> None:
    world.origin_heads.clear()
    result = await world.run(base_source=source)
    _assert_stop(world, result, Checkpoint.C8)
    for ref in ("origin/base-branch", "local base-branch", "origin/main", source):
        assert ref in result.detail


async def test_intake_probe_network_error_stops_c8_without_fallback(world: World) -> None:
    world.ls_remote_rc = 128
    world.local_heads["base-branch"] = SHA1
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C8)
    assert "git ls-remote --exit-code origin refs/heads/base-branch failed (exit 128): could not read" in result.detail
    assert world.detached == []
    assert "agent:intake" not in world.events


async def test_intake_checkout_failure_stops_c8(world: World) -> None:
    world.detach_rc = 1
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C8)
    assert "git checkout --detach origin/base-branch failed (exit 1)" in result.detail


async def test_intake_divergence_is_a_note_not_a_stop(world: World) -> None:
    world.local_heads["base-branch"] = SHA2
    world.origin_heads["base-branch"] = SHA1
    assert (await world.run()).completed
    assert world.detached == ["origin/base-branch"]
    assert (
        "intake base: local base-branch (2222222) differs from origin/base-branch (1111111); using origin/base-branch"
        in (world.digest_text())
    )


async def test_intake_equal_local_and_origin_is_silent(world: World) -> None:
    world.local_heads["base-branch"] = SHA1
    assert (await world.run()).completed
    assert "differs from" not in world.digest_text()


async def test_intake_preparation_skipped_on_c1_reparse(world: World) -> None:
    world.brief_text = BRIEF_OPEN
    assert (await world.run()).checkpoint is Checkpoint.C1
    assert world.detached == ["origin/base-branch"]
    world.detached.clear()
    world.shell_calls.clear()
    assert (await world.run()).checkpoint is Checkpoint.C1
    assert world.detached == []
    assert not any(c[0][:2] in {("git", "ls-remote"), ("git", "fetch")} for c in world.shell_calls)


async def test_intake_real_git_ignores_a_stale_local_branch(world: World) -> None:
    """R17(d): the agent sees origin/<base>, not the stale branch checked out in the clone."""
    origin = world.tmp / "origin.git"
    _git(world.tmp, "init", "-q", "--bare", str(origin))
    _git(world.repo, "add", ".")
    _git(world.repo, "commit", "-q", "-m", "config")  # ensure_clean needs a clean tree
    _git(world.repo, "checkout", "-q", "-b", "base-branch")
    _git(world.repo, "remote", "add", "origin", str(origin))
    _git(world.repo, "push", "-q", "origin", "base-branch")
    base_sha = subprocess.run(
        ["git", "-C", str(world.repo), "rev-parse", "HEAD"],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(world.repo, "checkout", "-q", "-b", "stale")
    (world.repo / "stale.txt").write_text("stale\n")
    _git(world.repo, "add", "stale.txt")
    _git(world.repo, "commit", "-q", "-m", "stale work")
    fake_shell, fake_agent = world.shell, world.agent
    seen: dict[str, object] = {}

    async def real_git(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        if argv[0] != "git":
            return await fake_shell(argv, cwd)
        done = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)
        return CommandResult(done.returncode, done.stdout, done.stderr)

    async def agent(prompt: str) -> None:
        if "Save the brief file to" in prompt:
            seen["head"] = (await real_git(["git", "rev-parse", "HEAD"], world.repo)).stdout.strip()
            seen["stale_file"] = (world.repo / "stale.txt").exists()
        await fake_agent(prompt)

    world.shell = real_git
    world.agent = agent
    world.brief_text = BRIEF_OPEN  # stop at C1 right after intake
    result = await world.run()
    assert result.checkpoint is Checkpoint.C1
    assert seen == {"head": base_sha, "stale_file": False}


async def test_c8_network_fetch_failure(world: World) -> None:
    world.fetch_rc = 1
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C8)
    assert "agent:build" not in world.events


# ------------------------------------------------------------ resume and retries


async def test_resume_after_c3_relaunches_build_without_replanning(world: World) -> None:
    world.build_stops = [{"checkpoint": "C3", "leaf": "13-foo", "detail": "Use A or B?"}]
    await world.run()
    world.branch_exists = True
    result = await world.run()
    assert result.completed
    assert result.stages_run == ("build", "refactor", "push", "open-pr")
    assert result.stages_skipped == ("intake", "plan", "prework")
    assert world.events.count("agent:plan") == 1
    assert world.events.count("agent:build") == 2
    assert RunRecord.open(world.tmp / "ws", ITEM).checkpoint is None


async def test_parked_intake_complete_record_continues_from_plan_without_touching_the_brief(world: World) -> None:
    brief = resolve_brief_path(world.config(), ITEM)
    brief.parent.mkdir(parents=True, exist_ok=True)
    brief.write_text(BRIEF_NONE)
    RunRecord.open(world.tmp / "ws", ITEM).mark_stage("intake", "complete")
    result = await world.run()
    assert result.completed
    assert result.stages_run[:2] == ("intake", "plan")  # intake is re-entered only to re-parse the brief
    assert "agent:intake" not in world.events
    assert world.events.count("agent:plan") == 1
    assert brief.read_text() == BRIEF_NONE


async def test_parked_record_with_blocking_brief_stops_at_c1_and_does_not_plan(world: World) -> None:
    brief = resolve_brief_path(world.config(), ITEM)
    brief.parent.mkdir(parents=True, exist_ok=True)
    brief.write_text(BRIEF_OPEN)
    RunRecord.open(world.tmp / "ws", ITEM).mark_stage("intake", "complete")
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C1)
    assert "agent:intake" not in world.events
    assert "agent:plan" not in world.events
    assert brief.read_text() == BRIEF_OPEN
    stop = read_stop_record(RunRecord.open(world.tmp / "ws", ITEM).path)
    assert stop is not None and stop.checkpoint == "C1"
    assert stop.questions == ("1. Which tracker?",)


async def test_build_not_relaunched_after_retry_cycles_exhausted(world: World) -> None:
    world.build_stops = [{"checkpoint": "C5", "detail": "again"}] * 3
    for _ in range(3):
        assert (await world.run()).checkpoint is Checkpoint.C5
        world.branch_exists = True
    builds = world.events.count("agent:build")
    result = await world.run()
    assert result.checkpoint is Checkpoint.C5
    assert world.events.count("agent:build") == builds == 3


async def test_bad_stop_reports_raise(world: World) -> None:
    world.plan_stop = {"checkpoint": "C3", "detail": "wrong stage"}
    with pytest.raises(OrchestratorError, match="not valid for stage plan"):
        await world.run()
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    assert (rec.stage, rec.stage_status) == ("plan", "in_progress")
    assert "# Sisyphus digest" in world.digest_text()  # digest still written when a stage raises


async def test_build_without_commits_raises(world: World) -> None:
    world.ahead = "0"
    with pytest.raises(OrchestratorError, match="no commits"):
        await world.run()


async def test_preexisting_branch_not_created_by_sisyphus_is_refused(world: World) -> None:
    world.branch_exists = True
    with pytest.raises(OrchestratorError, match="did not create it"):
        await world.run()
    assert "agent:build" not in world.events


# ------------------------------------------------------------------- AC3: idempotence


async def test_rerun_with_unchanged_inputs_repeats_nothing(world: World) -> None:
    await world.run()
    before = world.counts()
    events = list(world.events)
    result = await world.run()
    assert result.completed
    assert result.stages_run == ()
    assert result.stages_skipped == ("intake", "plan", "prework", "build", "refactor", "push", "open-pr")
    agents, _shells, finds = world.counts()
    assert (agents, finds) == (before[0], before[2])
    # the only extra call is the read-only "is the local branch still there?" probe of the branch cleanup
    assert [c[0] for c in world.shell_calls[before[1] :]] == [
        ("git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name(ITEM)}")
    ]
    assert world.events == events
    assert len(world.opened) == 1


async def test_rerun_after_gate_failure_skips_every_stage(world: World) -> None:
    world.gate_rc = 1
    await world.run()
    world.gate_rc = 0
    result = await world.run()
    assert result.completed
    assert len(world.opened) == 1  # no second PR
    assert world.events.count("agent:build") == 1
    assert world.events.count("agent:plan") == 1
    assert world.events.count("gate:make check@repo") == 1  # the gate is not rerun
    assert RunRecord.open(world.tmp / "ws", ITEM).retries["gate-failed"] == 1  # persisted, survives the skip
    assert "gate failed in an earlier run and was not rerun" in world.digest_text()
    assert "gate not run" not in world.digest_text()


async def test_rerun_after_c1_unchanged_brief_makes_no_agent_call(world: World) -> None:
    world.brief_text = BRIEF_OPEN
    await world.run()
    result = await world.run()
    assert result.checkpoint is Checkpoint.C1
    assert world.events == ["agent:intake"]  # the sidecar skip means no second intake call


# --------------------------------------------------------------- AC5: push guard


async def test_push_to_protected_branch_is_refused(world: World) -> None:
    protected = branch_name(ITEM)
    with pytest.raises(OrchestratorError, match="push refused: push to the default branch"):
        await world.run(default_branch=protected)
    assert not any(c[0][:2] == ("git", "push") for c in world.shell_calls)
    assert world.find_calls == 0


async def test_push_refused_when_branch_not_recorded_as_created(world: World) -> None:
    await world.run()
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    rec.retries.pop("branch-created")
    rec.mark_stage("refactor", "complete")
    world.shell_calls.clear()
    with pytest.raises(OrchestratorError, match="not created by Sisyphus"):
        await world.run()
    assert not any(c[0][:2] == ("git", "push") for c in world.shell_calls)


async def test_push_argv_is_plain_non_force(world: World) -> None:
    await world.run()
    pushes = [c[0] for c in world.shell_calls if c[0][:2] == ("git", "push")]
    assert pushes == [("git", "push", "origin", branch_name(ITEM))]


# ------------------------------------------------------------- AC6: Sisyphus stops at open-pr


async def test_nothing_ever_approves(world: World) -> None:
    await world.run()
    for argv, _ in world.shell_calls:
        assert "approve" not in " ".join(argv)


async def test_run_is_complete_once_the_pr_is_open_and_frees_the_clone(world: World) -> None:
    _cleanup_ready(world)  # proof (1): the pushed head is an ancestor of origin/<branch>
    result = await world.run()
    assert result.completed
    assert result.stages_run[-1] == "open-pr"
    for stage in ("ci-fix", "merge"):
        assert stage not in result.stages_run
        assert stage not in result.stages_skipped
    # the clone is back on the base with the item's local branch deleted by `-d` only
    assert world.current_branch == "base-branch"
    assert ["branch", "-d", branch_name(ITEM)] in world.branch_cmds
    assert not any("-D" in cmd for cmd in world.branch_cmds)
    assert not any(c[0][:3] in {("harness", "run", "ci-fix"), ("harness", "run", "merge")} for c in world.shell_calls)


# ---------------------------------------------------------- gate commands (FR-3.3.10)


async def test_no_build_commands_skips_gate_and_reports_in_digest(world: World) -> None:
    (world.repo / ".spec-prism-flow.toml").write_text('[plan]\nphase_dir = "x"\n')
    result = await world.run()
    assert result.completed
    assert result.checkpoint is None
    assert "gate not run for PR #42: no build.commands" in world.digest_text().split("## Deviations")[1]
    assert "gate not run" in world.digest_text().split("## Done")[1].split("## Deviations")[0]
    assert not any(e.startswith("gate") for e in world.events)


async def test_item_config_points_at_this_items_plan_dir_not_the_repos(world: World) -> None:
    stale = world.tmp / "ws" / "plan-82"
    (world.repo / ".spec-prism-flow.toml").write_text(
        f'[plan]\nworkspace_dir = "{stale}"\nphase_dir = "{stale}/phases"\n\n'
        '[build]\ncommands = ["make check", "make test"]\nworkers = 1\n'
    )
    base_before = (world.repo / ".spec-prism-flow.toml").read_text()
    plan_dir = world.tmp / "ws" / plan_dir_name(ITEM)
    world.phases = plan_dir / "phases"
    world.phases.mkdir(parents=True)
    result = await world.run(phase_dir=None)
    assert result.completed
    data = tomllib.loads((plan_dir / ".spec-prism-flow.toml").read_text())
    assert data["plan"] == {"workspace_dir": str(plan_dir), "phase_dir": str(plan_dir / "phases")}
    assert data["build"] == {"commands": ["make check", "make test"], "workers": 1}
    assert (world.repo / ".spec-prism-flow.toml").read_text() == base_before
    assert any(str(plan_dir / ".spec-prism-flow.toml") in p for p in world.agent_prompts)


def test_plan_dir_name() -> None:
    assert plan_dir_name("#118") == "plan-118"
    assert plan_dir_name("118") == "plan-118"
    assert plan_dir_name("owner/repo#7").startswith("plan-owner-repo-7-")


def test_plan_dir_name_is_case_insensitive_but_distinguishes_other_refs() -> None:
    assert plan_dir_name("ENG-1") == plan_dir_name("eng-1")
    assert plan_dir_name("Owner/Repo#7") == plan_dir_name("owner/repo#7")
    assert plan_dir_name("ENG-1") != plan_dir_name("ENG-2")
    assert plan_dir_name("ENG-1") != plan_dir_name("ENG_1")


def test_plan_dir_name_distinguishes_refs_sharing_a_long_prefix() -> None:
    prefix = "https://linear.app/acme/issue/ENG-"
    a, b = plan_dir_name(f"{prefix}1/very-long-title"), plan_dir_name(f"{prefix}2/very-long-title")
    assert a != b
    assert plan_dir_name("owner/repo#7") != plan_dir_name("other/repo#7")


def test_dump_spf_config_round_trips() -> None:
    data = {"agent": {"backend": "claude"}, "build": {"commands": ["a b", 'q"x'], "workers": 2, "on": True}}
    assert tomllib.loads(dump_spf_config(data)) == data


def test_dump_spf_config_round_trips_nested_tables_quoted_keys_and_datetimes() -> None:
    src = (
        'when = 2024-01-02T03:04:05Z\n[build]\ncommands = ["make"]\n[build.env]\nFOO = "1"\n"my key" = "x"\n"a.b" = 1\n'
        "[[steps]]\nn = 1\n[[steps]]\nn = 2\n"
    )
    data = tomllib.loads(src)
    assert tomllib.loads(dump_spf_config(data)) == data


async def test_missing_spf_config_skips_gate(world: World) -> None:
    (world.repo / ".spec-prism-flow.toml").unlink()
    result = await world.run()
    assert result.completed
    assert "gate not run for PR #42: no build.commands" in world.digest_text()


async def test_no_changed_files_skips_gate_without_checkpoint(world: World) -> None:
    world.changed = ""
    result = await world.run()
    assert result.completed
    assert result.checkpoint is None
    assert not any(e.startswith("gate") for e in world.events)
    assert "gate not run for PR #42: no changed files to gate" in world.digest_text()


async def test_gate_plain_commands_run_only_at_the_root(world: World) -> None:
    (world.repo / "other").mkdir()
    (world.repo / "other" / "Makefile").write_text("x:\n")
    world.changed = "top.md\ntools/pkg/a.py\nother/b.py\n"
    await world.run()
    gates = [c for c in world.shell_calls if c[0][0] == "make"]
    assert {(c[0], c[1].name) for c in gates if c[1]} == {
        (("make", "check"), "repo"),
        (("make", "test"), "repo"),
    }


def _gate_world(world: World, spf: str, changed: str = "tools/pkg/a.py\nother/b.py\n") -> None:
    (world.repo / "other").mkdir()
    (world.repo / "other" / "Makefile").write_text("x:\n")
    (world.repo / ".spec-prism-flow.toml").write_text(spf)
    world.changed = changed


def _gates(world: World) -> list[str]:
    return [e for e in world.events if e.startswith("gate")]


async def test_gate_entry_runs_only_in_matching_dir(world: World) -> None:
    _gate_world(world, '[[build.gate]]\nrun = "make scoped"\npackages = ["tools/pkg"]\n')
    assert (await world.run()).completed
    assert _gates(world) == ["gate:make scoped@pkg"]
    assert "gate passed" in world.digest_text()


async def test_gate_entry_not_matching_any_dir_notes_and_skips(world: World) -> None:
    _gate_world(world, '[[build.gate]]\nrun = "make scoped"\npackages = ["elsewhere"]\n')
    assert (await world.run()).completed
    assert not _gates(world)
    assert "no [[build.gate]] entry applies" in world.digest_text()
    assert "gate not run" in world.digest_text().split("## Done")[1].split("## Deviations")[0]


async def test_gate_entry_without_packages_runs_everywhere(world: World) -> None:
    _gate_world(world, '[[build.gate]]\nrun = "make all"\n')
    await world.run()
    assert _gates(world) == ["gate:make all@other", "gate:make all@pkg"]


async def test_gate_entry_dot_means_repo_root(world: World) -> None:
    _gate_world(world, '[[build.gate]]\nrun = "make root"\npackages = ["."]\n', "top.md\ntools/pkg/a.py\n")
    await world.run()
    assert _gates(world) == [f"gate:make root@{world.repo.name}"]


async def test_gate_entry_matches_normalized_and_not_by_prefix(world: World) -> None:
    _gate_world(
        world,
        '[[build.gate]]\nrun = "make a"\npackages = ["./tools/pkg/"]\n\n[[build.gate]]\nrun = "make b"\npackages = ["tools"]\n',
    )
    await world.run()
    assert _gates(world) == ["gate:make a@pkg"]


async def test_gate_plain_commands_run_at_root_before_entries_and_entries_per_dir(world: World) -> None:
    _gate_world(
        world,
        '[build]\ncommands = ["make plain"]\n\n[[build.gate]]\nrun = "make one"\n\n'
        '[[build.gate]]\nrun = "make two"\npackages = ["tools/pkg"]\n',
        "top.md\ntools/pkg/a.py\nother/b.py\n",
    )
    await world.run()
    assert _gates(world) == [
        "gate:make plain@repo",
        "gate:make one@repo",
        "gate:make one@other",
        "gate:make one@pkg",
        "gate:make two@pkg",
    ]


async def test_gate_entries_unmatched_with_plain_commands_and_root_untouched_notes_not_run(world: World) -> None:
    # Mixed case (O-1): the default reason blames build.commands, which did not run.
    _gate_world(world, '[build]\ncommands = ["make plain"]\n\n[[build.gate]]\nrun = "make x"\npackages = ["nope"]\n')
    assert (await world.run()).completed
    assert not _gates(world)
    assert f"gate not run for PR #42: {_ROOT_UNTOUCHED}" in world.digest_text()


async def test_gate_plain_commands_only_root_untouched_writes_no_record(world: World) -> None:
    _gate_world(world, '[build]\ncommands = ["make plain"]\n')
    assert (await world.run()).completed
    assert not _gates(world)
    assert _gate_record_paths() == []
    assert _NOT_RUN_NOTE.format(_ROOT_UNTOUCHED) in world.digest_text()


async def test_gate_entry_failure_is_recorded_without_a_checkpoint(world: World) -> None:
    _gate_world(world, '[[build.gate]]\nrun = "make scoped"\n')
    world.gate_rc = 2
    result = await world.run()
    assert result.completed
    assert "gate failed: make scoped in" in world.digest_text()


async def test_gate_entry_unknown_key_raises(world: World) -> None:
    _gate_world(world, '[[build.gate]]\nrun = "make x"\ncwd = "a"\n')
    with pytest.raises(OrchestratorError, match=r"build\.gate\[0\] has unknown keys: cwd"):
        await world.run()
    assert not world.opened  # validated before the PR is opened


async def test_invalid_gate_entry_fails_even_without_changed_files(world: World) -> None:
    _gate_world(world, '[[build.gate]]\nrun = ""\n', changed="")
    with pytest.raises(OrchestratorError, match="run must be a non-empty string"):
        await world.run()


def test_read_gate_entries(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    assert read_gate_entries(p) is None
    p.write_text('[build]\ncommands = ["make"]\n')
    assert read_gate_entries(p) is None
    p.write_text('[[build.gate]]\nrun = "make x"\n\n[[build.gate]]\nrun = "make y"\npackages = ["a", "."]\n')
    entries = read_gate_entries(p)
    assert entries is not None
    assert [(e.run, e.packages) for e in entries] == [("make x", None), ("make y", ("a", "."))]


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("run = 1", r"build\.gate\[0\]\.run must be a non-empty string"),
        ('packages = ["a"]', r"build\.gate\[0\]\.run must be a non-empty string"),
        ('run = "  "', "run must be a non-empty string"),
        ('run = "x"\npackages = "a"', "packages must be a non-empty list of non-empty strings"),
        ('run = "x"\npackages = [1]', "packages must be a non-empty list of non-empty strings"),
        ('run = "x"\npackages = [""]', "packages must be a non-empty list of non-empty strings"),
        ('run = "x"\npackages = []', "packages must be a non-empty list of non-empty strings"),
        ('run = "x"\npackages = ["/abs"]', "repo-relative"),
        ('run = "x"\npackages = ["a/../b"]', "repo-relative"),
        ('run = "x"\nbogus = 1', "unknown keys: bogus"),
    ],
)
def test_read_gate_entries_rejects_invalid(tmp_path: Path, body: str, match: str) -> None:
    p = tmp_path / "c.toml"
    p.write_text(f"[[build.gate]]\n{body}\n")
    with pytest.raises(OrchestratorError, match=match):
        read_gate_entries(p)


def test_read_gate_entries_rejects_non_table_array(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text('[build]\ngate = ["make"]\n')
    with pytest.raises(OrchestratorError, match="array of tables"):
        read_gate_entries(p)


async def test_gate_entries_round_trip_through_item_config(world: World) -> None:
    src = '[build]\ncommands = ["make plain"]\n\n[[build.gate]]\nrun = "make x"\npackages = ["tools/pkg"]\n\n[[build.gate]]\nrun = "make y"\n'
    _gate_world(world, src)
    assert tomllib.loads(dump_spf_config(tomllib.loads(src)))["build"]["gate"] == [
        {"run": "make x", "packages": ["tools/pkg"]},
        {"run": "make y"},
    ]
    await world.run()
    plan_dir = world.tmp / "ws" / plan_dir_name(ITEM)
    assert tomllib.loads((plan_dir / ".spec-prism-flow.toml").read_text())["build"] == tomllib.loads(src)["build"]


def test_package_dirs(tmp_path: Path) -> None:
    (tmp_path / "a" / "deep").mkdir(parents=True)
    (tmp_path / "a" / "Makefile").write_text("")
    (tmp_path / "b").mkdir()
    assert package_dirs(tmp_path, ["a/deep/x.py", "a/y.py", "b/z.txt", "top.md"]) == [tmp_path, tmp_path / "a"]


def test_read_build_commands(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    assert read_build_commands(p) is None
    p.write_text('[build]\ncommands = ["make check"]\n')
    assert read_build_commands(p) == ["make check"]
    p.write_text("[build]\ncommands = []\n")
    assert read_build_commands(p) is None
    p.write_text("[build]\ncommands = [1]\n")
    with pytest.raises(OrchestratorError, match="list of non-empty strings"):
        read_build_commands(p)
    p.write_text('build = "make"\n')
    with pytest.raises(OrchestratorError, match="build must be a table"):
        read_build_commands(p)
    p.write_text("= bad")
    with pytest.raises(OrchestratorError, match="cannot read"):
        read_build_commands(p)


# ---------------------------------------------------- lock, digest and misc surfaces


async def test_lock_held_propagates_before_any_state(world: World) -> None:
    with clone_lock(world.repo, world.tmp / "locks"), pytest.raises(LockHeld):
        await world.run()
    assert world.events == []
    assert not (world.tmp / "ws").exists()
    assert not (world.tmp / "digest-2026-01-02.md").exists()


async def test_lock_held_by_caller_skips_locking(world: World) -> None:
    with clone_lock(world.repo, world.tmp / "locks"):
        result = await world.run(lock_held=True)
    assert result.stages_run
    with clone_lock(world.repo, world.tmp / "locks"):
        pass


async def test_default_still_locks_and_releases_on_error(world: World) -> None:
    with clone_lock(world.repo, world.tmp / "locks"), pytest.raises(LockHeld):
        await world.run(lock_held=False)
    assert world.events == []


async def test_lock_released_after_run(world: World) -> None:
    await world.run()
    with clone_lock(world.repo, world.tmp / "locks"):
        pass


async def test_digest_write_error_surfaces(world: World) -> None:
    blocker = world.tmp / "file"
    blocker.write_text("x")
    config = replace(world.config(), digest=DigestConfig(path_template=str(blocker / "d.md")))
    with pytest.raises(DigestWriteError):
        await run_item(
            ITEM,
            config,
            world.options(),
            fetch_ticket=fake_fetch_ticket,
            agent_runner=world.agent,
            subprocess_runner=world.shell,
            pr_client=world,
            clock=world.clock,
            today=TODAY,
        )


async def test_digest_error_is_chained_to_stage_error(world: World) -> None:
    blocker = world.tmp / "file"
    blocker.write_text("x")
    world.ahead = "0"
    config = replace(world.config(), digest=DigestConfig(path_template=str(blocker / "d.md")))
    with pytest.raises(DigestWriteError) as info:
        await run_item(
            ITEM,
            config,
            world.options(),
            fetch_ticket=fake_fetch_ticket,
            agent_runner=world.agent,
            subprocess_runner=world.shell,
            pr_client=world,
            clock=world.clock,
            today=TODAY,
        )
    assert isinstance(info.value.__cause__, OrchestratorError)


async def test_digest_can_be_deferred_to_the_caller(world: World) -> None:
    result = await run_item(
        ITEM,
        world.config(),
        world.options(),
        fetch_ticket=fake_fetch_ticket,
        agent_runner=world.agent,
        subprocess_runner=world.shell,
        pr_client=world,
        clock=world.clock,
        write_digest_file=False,
    )
    assert result.digest_path is None
    assert result.report.done


async def test_required_config_is_validated(world: World) -> None:
    config = replace(world.config(), project=ProjectConfig())
    with pytest.raises(OrchestratorError, match="repo_dir"):
        await run_item(
            ITEM,
            config,
            world.options(),
            fetch_ticket=fake_fetch_ticket,
            agent_runner=world.agent,
            subprocess_runner=world.shell,
            pr_client=world,
        )
    with pytest.raises(OrchestratorError, match="base_branch"):
        await world.run(base_branch="")


def test_branch_name_is_deterministic_and_safe() -> None:
    assert branch_name("ENG-1") == branch_name("ENG-1")
    assert branch_name("ENG-1") == branch_name("eng-1")
    assert branch_name("ENG-1") != branch_name("ENG-2")
    assert re.fullmatch(r"sisyphus/eng-1-[0-9a-f]{8}", branch_name("ENG-1"))
    assert re.fullmatch(r"sisyphus/item-[0-9a-f]{8}", branch_name("###"))


def test_stop_report_path_sits_next_to_record(world: World) -> None:
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    assert stop_report_path(rec).parent == rec.path.parent


async def test_default_subprocess_runner_captures_output(tmp_path: Path) -> None:
    res = await default_subprocess_runner([sys.executable, "-c", "import sys; print('out'); sys.exit(3)"], tmp_path)
    assert (res.returncode, res.stdout.strip()) == (3, "out")
    assert (await default_subprocess_runner(["definitely-not-a-real-binary-xyz"], tmp_path)).returncode == 127


async def test_pr_client_protocol_is_satisfied_by_the_fake(world: World) -> None:
    client: orchestrator.PullRequestClient = world
    assert await client.find_pr("b") is None


# -------------------------------------------------- AC7 / checklist: static guarantees


def test_orchestrator_does_not_import_harness_or_spec_prism_flow() -> None:
    text = Path(orchestrator.__file__).read_text()
    assert not forbidden_imports(text)
    assert "import harness" not in text
    assert "spec_prism_flow" not in text


async def test_tests_never_invoke_real_tools(world: World) -> None:
    await world.run()
    for argv, _ in world.shell_calls:
        assert argv[0] in {"git", "harness", "make"}  # all through the fake, none executed for real
    assert world.events  # the fake saw every call


# ------------------------------------------------------------ AC10: prompt file

PROMPT = Path(__file__).parents[2] / "src" / "dotharness" / "knowledge" / "sisyphus" / "orchestration-prompt.md"
PARAMS = [
    "stage",
    "work-item reference",
    "brief path",
    "handoff dir",
    "target repo dir",
    "target branch",
    "phase config path",
    "cheat sheet path",
    "plan prompt path",
    "build prompt path",
    "max retry cycles",
    "stop report path",
    "prework scope block",
]


def test_prompt_has_exactly_the_documented_placeholders() -> None:
    found = set(re.findall(r"<([^<>\n]+)>", PROMPT.read_text()))
    assert found == set(PARAMS)


def test_prompt_substitution_leaves_no_parameter() -> None:
    text = build_orchestration_prompt(PROMPT.read_text(), {p: f"VALUE[{p}]" for p in PARAMS})
    assert set(re.findall(r"<([^<>\n]+)>", text)) == set()
    assert all(f"VALUE[{p}]" in text for p in PARAMS)


def test_prompt_is_tool_agnostic() -> None:
    text = PROMPT.read_text().lower()
    for word in (
        "claude",
        "anthropic",
        "codex",
        "cursor",
        "gemini",
        "copilot",
        "openai",
        "gpt",
        "harness",
        "spec-prism",
    ):
        assert word not in text
    assert re.search(r"\bgh\b", text) is None
    assert "build run" not in text


def test_prompt_references_but_does_not_restate() -> None:
    text = PROMPT.read_text()
    assert "Delegating plan and build to sub-agents" in " ".join(text.split())
    assert "plan prompt" in text.lower()
    assert "build prompt" in text.lower()
    sources = [
        knowledge_file("spec-prism-flow/plan-generation-prompt.md"),
        knowledge_file("spec-prism-flow/build-execution-prompt.md"),
        knowledge_file("spec-prism-flow/lifecycle-cheat-sheet.md"),
    ]
    corpus = "\n".join(s.read_text() for s in sources)
    for line in text.splitlines():
        stripped = line.strip(" -*>")
        if len(stripped) > 40:
            assert stripped not in corpus, line


def test_prompt_states_the_required_behaviours() -> None:
    text = " ".join(PROMPT.read_text().split())
    for needle in (
        "save it under the phase file's own name, keeping the `.md` extension",
        "one after the other",
        "never in parallel",
        "C3",
        "C4",
        "C5",
        "C2",
    ):
        assert needle in text


def test_prompt_does_not_nest_handoffs_inside_the_handoff_dir() -> None:
    # <handoff dir> is already <plan_dir>/handoffs; a "handoffs/" prefix would write to handoffs/handoffs/,
    # where prbody.select_handoffs (top level only) would miss the summaries
    text = " ".join(PROMPT.read_text().split())
    assert "`handoffs/NN-" not in text


def test_prompts_ask_for_the_long_handoff_name_with_leaf_suffix() -> None:
    build = PROMPT.parents[2] / "knowledge" / "spec-prism-flow" / "build-execution-prompt.md"
    for path in (PROMPT, build):
        text = " ".join(path.read_text().split())
        assert "phase file's own name, keeping the `.md` extension" in text, path
        assert "05-c-docs-wording-leaf.md" in text, path


# ------------------------------------------------- follow-up 18: stop record and resume


def _stop(world: World):
    from dotharness.sisyphus.stoprecord import read_stop_record

    return read_stop_record(RunRecord.open(world.tmp / "ws", ITEM).path)


def _stop_c1(world: World) -> None:
    world.brief_text = BRIEF_OPEN


def _stop_c2(world: World) -> None:
    world.plan_stop = {"checkpoint": "C2", "leaf": "", "detail": "Which API version?"}


def _stop_c3(world: World) -> None:
    world.build_stops = [{"checkpoint": "C3", "leaf": "13-foo", "detail": "Use A or B?"}]


def _stop_c4(world: World) -> None:
    world.build_stops = [{"checkpoint": "C4", "leaf": "13-foo", "detail": "deviation"}]


def _stop_c5(world: World) -> None:
    world.build_stops = [{"checkpoint": "C5", "leaf": "13-foo", "detail": "out of scope"}]


def _stop_c6(world: World) -> None:
    world.limits = LimitsConfig(max_leaves_per_run=4)
    world.leaves = 5


def _stop_c7(world: World) -> None:
    world.remote_exists = True
    world.ancestor_rc = 1


def _stop_c8(world: World) -> None:
    world.fetch_rc = 1


@pytest.mark.parametrize(
    ("setup", "cp", "clears_by"),
    [
        (_stop_c1, "C1", "brief"),
        (_stop_c2, "C2", "answer"),
        (_stop_c3, "C3", "answer"),
        (_stop_c4, "C4", "answer"),
        (_stop_c5, "C5", "explicit"),
        (_stop_c6, "C6", "explicit"),
        (_stop_c7, "C7", "explicit"),
        (_stop_c8, "C8", "retry"),
    ],
)
async def test_stop_record_written_for_each_checkpoint(world: World, setup, cp: str, clears_by: str) -> None:
    setup(world)
    await world.run()
    stop = _stop(world)
    assert stop is not None
    assert (stop.kind, stop.checkpoint, stop.item, stop.clears_by) == ("checkpoint", cp, ITEM, clears_by)
    assert stop.stage is not None
    assert stop.questions
    assert stop.action
    assert stop.resume_command == f"sisyphus resume {QITEM} --config <your .sisyphus.toml>"
    line = _needs_you_lines(world.digest_text(), cp)[0]
    assert "Action:" in line
    assert f"Resume: `{stop.resume_command}`" in line


async def test_c3_stop_record_carries_leaf_and_detail_prefix(world: World) -> None:
    _stop_c3(world)
    await world.run()
    stop = _stop(world)
    assert stop is not None
    assert stop.leaf == "13-foo"
    assert stop.detail == "leaf 13-foo: Use A or B?"


@pytest.mark.parametrize("setup", [_stop_c1, _stop_c2, _stop_c6, _stop_c8])
async def test_stops_without_a_leaf_record_null(world: World, setup) -> None:
    setup(world)
    await world.run()
    stop = _stop(world)
    assert stop is not None
    assert stop.leaf is None


@pytest.mark.parametrize("report", [{"leaf": None}, {"leaf": ""}, {}])
async def test_null_empty_or_missing_leaf_in_report_records_none(world: World, report: dict) -> None:
    world.build_stops = [{"checkpoint": "C3", "detail": "Use A or B?", **report}]
    await world.run()
    stop = _stop(world)
    assert stop is not None
    assert stop.leaf is None
    assert stop.detail == "Use A or B?"


async def test_non_string_leaf_in_report_is_coerced(world: World) -> None:
    world.build_stops = [{"checkpoint": "C3", "leaf": 7, "detail": "d"}]
    await world.run()
    stop = _stop(world)
    assert stop is not None
    assert stop.leaf == "7"
    assert stop.detail == "leaf 7: d"


async def test_c1_stop_record_lists_each_open_decision(world: World) -> None:
    world.brief_text = "# B\n\n## Open decisions log\n\n1. Which tracker?\n2. Which base?\n"
    await world.run()
    stop = _stop(world)
    assert stop is not None
    assert stop.questions == ("1. Which tracker?", "2. Which base?")
    assert str(_brief(world)) in stop.action


async def test_stop_record_written_for_an_unexpected_error(world: World) -> None:
    world.ahead = "0"
    with pytest.raises(OrchestratorError):
        await world.run()
    stop = _stop(world)
    assert stop is not None
    assert (stop.kind, stop.checkpoint, stop.stage, stop.stage_status) == ("error", None, "build", "in_progress")
    assert "no commits" in stop.detail
    assert stop.clears_by == "explicit"
    line = _needs_you_lines(world.digest_text(), "error")[0]
    assert "no commits" in line
    assert "Resume:" in line


async def test_stop_record_removed_when_the_run_completes(world: World) -> None:
    world.brief_text = BRIEF_OPEN
    await world.run()
    assert _stop(world) is not None
    _brief(world).write_text(BRIEF_NONE)
    assert (await world.run()).completed
    assert _stop(world) is None


async def test_options_resume_command_is_stored(world: World) -> None:
    world.brief_text = BRIEF_OPEN
    await world.run(resume_command="sisyphus resume {item} --config /c.toml --base b")
    stop = _stop(world)
    assert stop is not None
    assert stop.resume_command == f"sisyphus resume {QITEM} --config /c.toml --base b"


def _brief(world: World) -> Path:
    from dotharness.sisyphus.intake import resolve_brief_path

    return resolve_brief_path(world.config(), ITEM)


async def test_c1_resume_with_edited_brief_proceeds_to_plan(world: World) -> None:
    world.brief_text = BRIEF_OPEN
    await world.run()
    _brief(world).write_text(BRIEF_NONE)
    result = await world.run()
    assert result.completed
    assert world.events.count("agent:intake") == 1  # not redrafted
    assert world.events.count("agent:plan") == 1
    assert RunRecord.open(world.tmp / "ws", ITEM).checkpoint is None
    assert _stop(world) is None


async def test_c1_resume_never_redrafts_a_human_edited_brief_even_if_the_prompt_changed(world: World) -> None:
    world.brief_text = BRIEF_OPEN
    await world.run()
    _brief(world).write_text(BRIEF_OPEN + "\n2. Resolved: ok\n")
    _brief(world).with_name("brief.md.intake.json").write_text(
        "{}"
    )  # prompt hash mismatch: a plain re-run would call the intake agent again
    result = await world.run()
    assert result.checkpoint is Checkpoint.C1
    assert world.events == ["agent:intake"]


async def test_c1_resume_without_edit_stops_again_with_same_question_and_repeats_nothing(world: World) -> None:
    world.brief_text = BRIEF_OPEN
    await world.run()
    first = _stop(world)
    counts = world.counts()
    result = await world.run()
    second = _stop(world)
    assert result.checkpoint is Checkpoint.C1
    assert first is not None
    assert second is not None
    assert second.questions == first.questions
    assert world.events == ["agent:intake"]
    assert world.counts()[0] == counts[0]  # no new agent call
    assert not any(c[0][:2] == ("git", "fetch") for c in world.shell_calls[counts[1] :])  # the reparse fetches nothing


async def test_resume_skips_a_stage_completed_before_a_between_stage_limit_stop(world: World) -> None:
    original = world.agent

    async def slow(prompt: str) -> None:
        await original(prompt)
        world.clock.now += 3 * 3600

    kw = {
        "fetch_ticket": fake_fetch_ticket,
        "agent_runner": slow,
        "subprocess_runner": world.shell,
        "pr_client": world,
        "clock": world.clock,
        "today": TODAY,
    }
    first = await run_item(ITEM, world.config(), world.options(), **kw)  # ty: ignore[invalid-argument-type]
    assert first.checkpoint is Checkpoint.C6
    result = await world.run()  # fresh clock budget (Clock keeps now, so reset)
    assert result.stages_skipped == ("intake",)
    assert world.events.count("agent:intake") == 1


async def test_resume_keeps_retry_budgets_and_branch(world: World) -> None:
    world.build_stops = [{"checkpoint": "C5", "detail": "x"}]
    await world.run()
    world.branch_exists = True
    await world.run()
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    assert rec.retries["build:retry-cycles"] == 1
    assert rec.retries["branch-created"] == 1
    assert not any(c[0][:3] == ("git", "checkout", "-b") for c in world.shell_calls[-6:])


async def test_answer_file_is_given_to_the_agent_once_then_consumed(world: World) -> None:
    from dotharness.sisyphus.resume import answer_path

    world.build_stops = [{"checkpoint": "C3", "leaf": "13-foo", "detail": "A or B?"}]
    await world.run()
    rec_path = RunRecord.open(world.tmp / "ws", ITEM).path
    answer_path(rec_path).write_text("Use B.\n")
    world.branch_exists = True
    assert (await world.run()).completed
    build_prompts = [p for p in world.agent_prompts if "Stage to run now: `build`" in p]
    assert "Use B." in build_prompts[-1]
    assert "Use B." not in build_prompts[0]
    assert not answer_path(rec_path).exists()
    assert answer_path(rec_path).with_name(answer_path(rec_path).name + ".used").exists()


def _answers_log(world: World) -> list[dict]:
    from dotharness.sisyphus.resume import answers_log_path

    path = answers_log_path(RunRecord.open(world.tmp / "ws", ITEM).path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_consumption_after_a_non_answer_stop_is_logged(world: World) -> None:
    from dotharness.sisyphus.resume import answer_path

    _stop_c5(world)
    await world.run()
    rec_path = RunRecord.open(world.tmp / "ws", ITEM).path
    answer_path(rec_path).write_text("go ahead\n")
    world.branch_exists = True
    assert (await world.run()).completed
    (line,) = _answers_log(world)
    assert line["checkpoint"] == "C5"
    assert line["answer"] == "go ahead"
    assert line["item"] == ITEM


async def test_c1_clearing_through_the_brief_writes_no_log(world: World) -> None:
    world.brief_text = BRIEF_OPEN
    await world.run()
    _brief(world).write_text(BRIEF_NONE)
    assert (await world.run()).completed
    assert _answers_log(world) == []


async def test_two_stop_answer_cycles_log_two_lines_in_order(world: World) -> None:
    from dotharness.sisyphus.resume import answer_path

    world.build_stops = [
        {"checkpoint": "C3", "leaf": "13-foo", "detail": "Question one?"},
        {"checkpoint": "C3", "leaf": "13-foo", "detail": "Question two?"},
    ]
    await world.run()
    rec_path = RunRecord.open(world.tmp / "ws", ITEM).path
    answer_path(rec_path).write_text("Answer one")
    world.branch_exists = True
    await world.run()
    answer_path(rec_path).write_text("Answer two")
    assert (await world.run()).completed
    lines = _answers_log(world)
    assert [line["answer"] for line in lines] == ["Answer one", "Answer two"]
    assert "Question one?" in json.dumps(lines[0]["questions"] + [lines[0]["detail"]])
    assert "Question two?" in json.dumps(lines[1]["questions"] + [lines[1]["detail"]])
    assert "Question one?" not in json.dumps(lines[1])
    used = answer_path(rec_path).with_name(answer_path(rec_path).name + ".used")
    assert used.read_text() == "Answer two"


async def test_agent_raising_writes_no_log_and_keeps_the_answer_file(world: World) -> None:
    from dotharness.sisyphus.resume import answer_path

    world.build_stops = [{"checkpoint": "C3", "leaf": "13-foo", "detail": "Use A or B?"}]
    await world.run()
    rec_path = RunRecord.open(world.tmp / "ws", ITEM).path
    answer_path(rec_path).write_text("Use B.")
    world.branch_exists = True
    original = world.agent

    async def boom(prompt: str) -> None:
        if "Stage to run now: `build`" in prompt:
            raise RuntimeError("agent died")
        await original(prompt)

    with pytest.raises(RuntimeError, match="agent died"):
        await run_item(
            ITEM,
            world.config(),
            world.options(),
            fetch_ticket=fake_fetch_ticket,
            agent_runner=boom,
            subprocess_runner=world.shell,
            pr_client=world,
            clock=world.clock,
            today=TODAY,
        )
    assert _answers_log(world) == []
    assert answer_path(rec_path).read_text() == "Use B."


# ------------------------------------------------------ single dedicated clone


async def test_dirty_clone_refuses_a_new_item_without_touching_it(world: World) -> None:
    world.dirty = " M tracked.txt\n"
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C8)
    assert "uncommitted" in result.detail
    assert world.events == []  # no agent run
    verbs = {c[0][1] for c in world.shell_calls if c[0][0] == "git"}
    assert verbs == {"status"}
    assert not verbs & {"stash", "reset", "clean", "checkout"}
    assert "uncommitted" in world.digest_text()


async def test_dirty_clone_refuses_before_the_build_checkout(world: World) -> None:
    original = world.shell

    async def dirty_after_plan(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        if list(argv)[:2] == ["git", "status"] and "agent:plan" in world.events:
            return CommandResult(0, "?? leftover.txt\n")
        return await original(argv, cwd)

    result = await run_item(
        ITEM,
        world.config(),
        world.options(),
        fetch_ticket=fake_fetch_ticket,
        agent_runner=world.agent,
        subprocess_runner=dirty_after_plan,
        pr_client=world,
        clock=world.clock,
        today=TODAY,
    )
    assert result.checkpoint is Checkpoint.C8
    assert "agent:build" not in world.events
    assert world.checkouts == []


async def test_resume_checks_out_the_items_own_branch(world: World) -> None:
    world.push_rc = 1
    assert (await world.run()).checkpoint is Checkpoint.C8  # stopped at push, branch committed
    world.push_rc = 0
    world.branch_exists = True
    world.current_branch = "sisyphus/other-item-12345678"  # another item ran meanwhile
    world.ancestor_rc_after_pr = 1  # nothing proves the branch deletable, so cleanup leaves the checkout alone
    result = await world.run()
    assert result.completed
    assert world.checkouts[-1] == branch_name(ITEM)
    assert result.stages_skipped == ("intake", "plan", "prework", "build", "refactor")
    assert world.events.count("agent:build") == 1  # committed work not redone


async def test_resume_without_the_branch_is_an_error(world: World) -> None:
    world.push_rc = 1
    await world.run()
    world.branch_exists = False
    world.current_branch = "elsewhere"
    with pytest.raises(OrchestratorError, match="does not exist"):
        await world.run()


# ------------------------------------------------- local branch cleanup after a clean finish


def _cleanup_ready(world: World) -> None:
    world.branch_present_after_pr = True
    world.remote_exists = True


async def test_clean_finish_deletes_the_branch_with_d_after_switching_to_base(world: World) -> None:
    _cleanup_ready(world)
    result = await world.run()
    assert result.completed
    assert world.branch_cmds == [
        ["branch", f"--set-upstream-to=origin/{branch_name(ITEM)}", branch_name(ITEM)],
        ["branch", "-d", branch_name(ITEM)],
    ]
    assert world.current_branch == "base-branch"
    calls = [c[0] for c in world.shell_calls]
    assert calls.index(("git", "checkout", "base-branch")) < calls.index(("git", "branch", "-d", branch_name(ITEM)))
    assert ("git", "merge", "--ff-only", "refs/remotes/origin/base-branch") in calls
    assert f"local branch {branch_name(ITEM)} deleted" in world.digest_text()


async def test_capital_d_is_used_only_on_the_proof_3_path_and_never_with_force(world: World) -> None:
    _cleanup_ready(world)  # proof 1 holds: plain -d, gh not asked
    await world.run()
    assert not any("-D" in argv or "--force" in argv for argv, _ in world.shell_calls)
    assert world.pr_state_refs == []


async def test_branch_already_gone_is_silent_and_idempotent(world: World) -> None:
    _cleanup_ready(world)
    await world.run()
    before = len(world.shell_calls)
    result = await world.run()
    assert result.completed
    assert [c[0] for c in world.shell_calls[before:]] == [
        ("git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name(ITEM)}")
    ]
    assert "Branch kept" not in world.digest_text()
    assert "deleted" not in world.digest_text()


async def test_not_pushed_keeps_the_branch_and_notes_it(world: World) -> None:
    world.branch_present_after_pr = True
    world.remote_exists = False
    world.ancestor_rc_after_pr = 1  # not on origin/<base> either
    await world.run()
    assert world.branch_cmds == []
    text = world.digest_text()
    assert f"Branch kept: {ITEM} {branch_name(ITEM)} no deletion proof held: (1) not pushed" in text
    assert "(2) head is not an ancestor of origin/base-branch" in text
    assert "(3) no PR found for 42" in text  # the run record stores the PR number


async def test_done_line_names_the_proof(world: World) -> None:
    _cleanup_ready(world)
    await world.run()
    assert f"deleted (proof 1: head {SHA1[:12]} is an ancestor of origin/{branch_name(ITEM)})" in world.digest_text()
    assert world.pr_state_refs == []  # gh is not asked when git proves it


async def test_remote_branch_gone_after_merge_is_proven_against_base(world: World) -> None:
    world.branch_present_after_pr = True
    world.remote_exists = False
    world.ancestor_rc_after_pr = 1
    await world.run()
    world.ancestor_rc_after_pr = 0  # merged into origin/base-branch, remote branch deleted
    world.pr_state_refs.clear()
    world.branch_present_after_pr = True
    await world.run()
    assert ["branch", "-d", branch_name(ITEM)] in world.branch_cmds
    assert not any(c[1].startswith("--set-upstream") for c in world.branch_cmds)
    assert "proof 2: head" in world.digest_text()
    assert world.pr_state_refs == []


async def test_squash_merge_proof_uses_the_stored_pr_number_and_gh_error_keeps(world: World) -> None:
    world.branch_present_after_pr = True
    world.remote_exists = False
    world.ancestor_rc_after_pr = 1
    world.pr_state_error = CodeHostError("gh pr view failed (exit 1): boom")
    await world.run()
    assert world.pr_state_refs == ["42"]
    assert world.branch_cmds == []
    assert "(3) code host lookup of 42 failed (CodeHostError): gh pr view failed (exit 1): boom" in world.digest_text()


async def test_commits_not_on_origin_keep_the_branch(world: World) -> None:
    _cleanup_ready(world)
    world.ancestor_rc_after_pr = 1
    world.ahead = "2"
    await world.run()
    assert world.branch_cmds == []
    assert "has 2 commit(s) not on origin" in world.digest_text()


async def test_dirty_clone_keeps_the_branch_and_touches_nothing(world: World) -> None:
    _cleanup_ready(world)
    await world.run()  # deleted; now a second item state: a dirty clone on a re-created branch
    world.branch_present_after_pr = True
    world.dirty = " M tracked.txt\n"
    before = len(world.shell_calls)
    await world.run()
    new = [c[0] for c in world.shell_calls[before:]]
    assert not any(c[:2] in (("git", "checkout"), ("git", "branch"), ("git", "merge")) for c in new)
    assert not any(c[1] in ("stash", "reset", "clean") for c in new)
    assert "the clone is dirty" in world.digest_text()


async def test_failed_base_fast_forward_keeps_the_branch(world: World) -> None:
    _cleanup_ready(world)
    world.ff_rc = 1
    await world.run()
    assert world.branch_cmds == []
    assert "cannot be fast-forwarded" in world.digest_text()


@pytest.mark.parametrize("fault", ["gate", "c1", "error"])
async def test_stopped_or_failed_item_keeps_its_branch(world: World, fault: str) -> None:
    _cleanup_ready(world)
    if fault == "gate":
        world.gate_rc = 1  # finishes (no stop), but the branch is kept
    elif fault == "c1":
        world.brief_text = BRIEF_OPEN
    else:
        world.ahead = "0"  # build produced no commits: OrchestratorError
    if fault == "error":
        with pytest.raises(OrchestratorError):
            await world.run()
    else:
        assert (await world.run()).completed is (fault == "gate")
    assert world.branch_cmds == []
    assert not any(c[0][:2] == ("git", "checkout") and c[0][2] == "base-branch" for c in world.shell_calls)


async def test_abandoned_item_keeps_its_branch(world: World) -> None:
    await world.run()
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    write_stop_record(
        rec.path,
        build_abandoned_record(ITEM, stage="open-pr", stage_status="complete", prior_label="C7", reenable_command="x"),
    )
    _cleanup_ready(world)
    await world.run()
    assert world.branch_cmds == []


async def test_resume_before_the_pr_stage_still_needs_the_local_branch(world: World) -> None:
    await world.run()
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    rec.mark_stage("push", "in_progress")
    world.current_branch = "base-branch"
    with pytest.raises(OrchestratorError, match="does not exist"):
        await world.run()


REQUIREMENTS = (
    "# Requirements\n\n### 1. Overview\n\nCC @someone about #7 in {ws}.\n\n### 5. Glossary\n\nGlossary text.\n"
)


def _header(item: str = ITEM) -> str:
    return orchestrator.prbody.work_item_header(item)


async def test_open_pr_body_is_assembled(world: World) -> None:
    world.requirements = REQUIREMENTS.replace("{ws}", str(world.tmp / "ws"))
    world.git_log = "abc1234\t00-leaf0-leaf done\n"
    world.handoff_text = "### Handoff\n- Deviations from the plan: Used a ZIP.\n"
    result = await world.run()
    assert result.completed
    body = world.opened[0][3]
    assert body.startswith(_header())
    assert "Opened by Sisyphus. Review required; this PR is not approved." not in body
    order = [body.index(t) for t in ("## Summary", "## Phases", "## Deviations", "<details>")]
    assert order == sorted(order)
    assert "abc1234" in body
    assert "Used a ZIP" in body
    assert "Glossary text." in body
    assert str(world.tmp) not in body
    assert not pick.mentions_issue(body, 7)
    assert "@someone" not in body
    assert world.log_calls == [["log", "--reverse", "--format=%h%x09%s", "origin/base-branch..HEAD"]]


async def test_open_pr_body_missing_artifacts_still_opens(world: World) -> None:
    world.git_log_rc = 1
    result = await world.run()
    assert result.completed
    assert result.pr == PullRequest(42, "https://example.test/pr/42")
    body = world.opened[0][3]
    assert body.startswith(_header())
    assert "requirements.md" in body  # one-line note instead of the file


async def test_open_pr_body_oversize_is_capped(world: World) -> None:
    world.requirements = "# Requirements\n\n### 1. Overview\n\n" + "word " * 20000
    await world.run()
    body = world.opened[0][3]
    assert len(body) <= 60000
    assert body.startswith(_header())


async def test_open_pr_body_default_limit_without_max_body_chars(world: World) -> None:
    assert not hasattr(world, "max_body_chars")  # C3: the hand-written fake declares no limit
    world.requirements = REQUIREMENTS.replace("{ws}", str(world.tmp / "ws"))
    world.handoff_text = "### Handoff\n- Deviations from the plan: " + "word " * 5000 + "\n"
    await world.run()
    body = world.opened[0][3]
    assert 20000 < len(body) <= orchestrator.prbody.MAX_BODY_CHARS
    assert orchestrator.prbody.TRUNCATED_NOTE not in body


async def test_open_pr_body_honours_declared_limit(world: World, caplog: pytest.LogCaptureFixture) -> None:
    limit = len(_header()) + 2 + len(orchestrator.prbody.TRUNCATED_NOTE) + 300
    world.max_body_chars = limit  # ty: ignore[missing-attribute]
    world.requirements = REQUIREMENTS.replace("{ws}", str(world.tmp / "ws"))
    world.handoff_text = "### Handoff\n- Deviations from the plan: " + "word " * 5000 + "\n"
    with caplog.at_level("WARNING", logger=orchestrator.logger.name):
        await world.run()
    body = world.opened[0][3]
    assert len(body) <= limit
    assert body.startswith(_header())
    assert orchestrator.prbody.TRUNCATED_NOTE in body
    assert caplog.records == []


async def test_open_pr_body_tiny_limit_warns_once(world: World, caplog: pytest.LogCaptureFixture) -> None:
    below = len(_header()) + 2 + len(orchestrator.prbody.TRUNCATED_NOTE) - 1
    world.max_body_chars = below  # ty: ignore[missing-attribute]
    with caplog.at_level("WARNING", logger=orchestrator.logger.name):
        result = await world.run()
    assert result.completed
    warnings = [r for r in caplog.records if r.name == orchestrator.logger.name and r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert world.opened[0][3].startswith(_header())


async def test_open_pr_body_non_positive_limit_warns_and_never_raises(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.max_body_chars = -5  # ty: ignore[missing-attribute]
    with caplog.at_level("WARNING", logger=orchestrator.logger.name):
        result = await world.run()
    assert result.completed
    assert len([r for r in caplog.records if r.name == orchestrator.logger.name]) == 1
    assert world.opened[0][3] == append_disclaimer(_header())


async def test_assembly_failure_does_not_stop_the_run(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(orchestrator.prbody, "compose_body", boom)
    result = await world.run()
    assert result.completed
    assert world.opened[0][3] == append_disclaimer(_header())


async def test_assembly_failure_fallback_has_no_disclaimer_when_switched_off(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(orchestrator.prbody, "compose_body", boom)
    world.disclaimer = False
    await world.run()
    assert world.opened[0][3] == _header()


async def test_open_pr_body_ends_with_disclaimer_by_default(world: World) -> None:
    await world.run()
    assert world.opened[0][3].endswith(DISCLAIMER)
    assert world.opened[0][3].count(DISCLAIMER) == 1


async def test_open_pr_body_without_disclaimer_when_switched_off(world: World) -> None:
    world.disclaimer = False
    await world.run()
    assert DISCLAIMER not in world.opened[0][3]


async def test_open_pr_body_at_declared_limit_with_disclaimer_fits(world: World) -> None:
    limit = len(_header()) + 2 + len(orchestrator.prbody.TRUNCATED_NOTE) + 2 + DISCLAIMER_SUFFIX_LEN + 300
    world.max_body_chars = limit  # ty: ignore[missing-attribute]
    world.requirements = REQUIREMENTS.replace("{ws}", str(world.tmp / "ws"))
    world.handoff_text = "### Handoff\n- Deviations from the plan: " + "word " * 5000 + "\n"
    await world.run()
    body = world.opened[0][3]
    assert len(body) <= limit
    assert body.endswith(DISCLAIMER)
    assert orchestrator.prbody.TRUNCATED_NOTE in body


async def test_open_pr_body_guard_counts_the_disclaimer_reserve(world: World, caplog: pytest.LogCaptureFixture) -> None:
    base = len(_header()) + 2 + 2 + len(orchestrator.prbody.TRUNCATED_NOTE)
    world.max_body_chars = base  # ty: ignore[missing-attribute]
    with caplog.at_level("WARNING", logger=orchestrator.logger.name):
        await world.run()
    assert len([r for r in caplog.records if r.name == orchestrator.logger.name]) == 1


async def test_open_pr_body_guard_ignores_the_reserve_when_switched_off(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.disclaimer = False
    world.max_body_chars = len(_header()) + 2 + 2 + len(orchestrator.prbody.TRUNCATED_NOTE)  # ty: ignore[missing-attribute]
    with caplog.at_level("WARNING", logger=orchestrator.logger.name):
        await world.run()
    assert [r for r in caplog.records if r.name == orchestrator.logger.name] == []


async def test_existing_pr_does_not_assemble_a_body(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.existing_pr = PullRequest(42, "https://example.test/pr/42")
    calls: list[str] = []
    monkeypatch.setattr(orchestrator.prbody, "compose_body", lambda *a, **k: calls.append("x") or "")
    await world.run()
    assert world.opened == []
    assert calls == []
    assert world.log_calls == []


async def test_open_pr_title_is_the_requirements_h1(world: World) -> None:
    world.requirements = "# Descriptive requirements title\n\n### 1. Overview\n\nText.\n"
    result = await world.run()
    assert result.completed
    assert world.opened[0][2] == "Descriptive requirements title"


async def test_open_pr_title_missing_artifacts_is_the_fallback(world: World) -> None:
    world.brief_text = "## Open decisions log\n\nNone\n"  # no H1 anywhere
    result = await world.run()
    assert result.completed
    assert world.opened[0][2] == f"Sisyphus: {ITEM}"


async def test_title_failure_does_not_stop_the_run(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(orchestrator.prbody, "derive_title", boom)
    result = await world.run()
    assert result.completed
    assert world.opened[0][2] == f"Sisyphus: {ITEM}"


async def test_existing_pr_does_not_open_or_retitle(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.existing_pr = PullRequest(42, "https://example.test/pr/42")
    calls: list[str] = []
    monkeypatch.setattr(orchestrator.prbody, "derive_title", lambda *a, **k: calls.append("x") or "t")
    await world.run()
    assert world.opened == []
    assert calls == []


# ------------------------------------------------------------ pick-label removal when settled


def _github(world: World, remove: bool | None = True) -> None:
    world.item = "#7"
    world.source = WorkItemSource(kind="github", pick_label="bot-pick", remove_label_when_settled=remove)


async def test_label_removed_once_on_clean_finish_with_configured_label(world: World) -> None:
    _github(world)
    result = await world.run()
    assert result.completed
    assert world.label_calls == [(7, "bot-pick")]


async def test_linear_world_runs_through_run_item_without_a_ticket_fetcher(world: World) -> None:
    # The non-host path is unchanged: a Linear key, a linear source and no fetcher (Linear is read by the intake agent).
    world.item = "ENG-1"
    world.source = WorkItemSource(kind="linear")
    world.fetch_ticket = None
    result = await world.run()
    assert result.completed
    assert world.events[0] == "agent:intake"
    assert world.label_calls == []
    assert RunRecord.open(world.tmp / "ws", "ENG-1").checkpoint is None
    assert branch_name("ENG-1") in " ".join(map(str, world.events))


async def test_no_tracker_call_for_linear(world: World) -> None:
    # A #N ref with pick_label and removal on, so only the kind check can prevent a removal call.
    # (The ``file`` kind rejects a ``#N`` ref at intake; its kind gate is covered in test_pick.)
    world.item = "#7"
    world.source = WorkItemSource(kind="linear", pick_label="bot-pick", remove_label_when_settled=True)
    assert (await world.run()).completed
    assert world.label_calls == []


async def test_no_call_when_removal_is_off(world: World) -> None:
    _github(world, remove=False)
    assert (await world.run()).completed
    assert world.label_calls == []


async def test_absent_key_on_a_host_that_cannot_remove_makes_no_call_and_no_note(world: World) -> None:
    _github(world, remove=None)
    world.no_label_remover = True
    world.label_error = CodeHostError("would fail if called")
    assert (await world.run()).completed
    assert world.label_calls == []
    assert "Label kept" not in world.digest_text()


async def test_absent_key_on_a_capable_host_removes_the_label(world: World) -> None:
    _github(world, remove=None)
    assert (await world.run()).completed
    assert world.label_calls == [(7, "bot-pick")]


async def test_label_removed_once_when_gate_failed(world: World) -> None:
    _github(world)
    world.gate_rc = 2
    assert (await world.run()).completed
    assert world.label_calls == [(7, "bot-pick")]
    rec = RunRecord.open(world.tmp / "ws", "#7")
    assert rec.retries["gate-failed"] == 1


async def test_removal_failure_with_gate_failed_is_a_digest_note_only(world: World) -> None:
    _github(world)
    world.gate_rc = 2
    world.label_error = CodeHostError("permission denied")
    assert (await world.run()).completed
    assert "Label kept: #7 label 'bot-pick' removal failed" in world.digest_text()


async def test_no_call_when_a_checkpoint_is_set(world: World) -> None:
    _github(world)
    world.build_stops = [{"checkpoint": "C3", "leaf": "13-foo", "detail": "Use A or B?"}]
    assert (await world.run()).checkpoint is Checkpoint.C3
    assert world.label_calls == []


async def test_removal_failure_is_a_digest_note_only(world: World) -> None:
    _github(world)
    world.label_error = CodeHostError("permission denied")
    result = await world.run()
    assert result.completed
    assert result.checkpoint is None
    rec = RunRecord.open(world.tmp / "ws", "#7")
    assert rec.checkpoint is None
    assert read_stop_record(rec.path) is None
    assert "Label kept: #7 label 'bot-pick' removal failed: CodeHostError: permission denied" in world.digest_text()


async def test_unexpected_removal_error_is_also_swallowed(world: World) -> None:
    _github(world)
    world.label_error = OSError("network down")
    assert (await world.run()).completed
    assert "removal failed: OSError: network down" in world.digest_text()


async def test_repeated_invocation_is_harmless(world: World) -> None:
    _github(world)
    await world.run()
    again = await world.run()
    assert again.completed
    assert world.label_calls == [(7, "bot-pick")] * 2  # one per invocation; removal is idempotent on the tracker


async def test_build_with_short_handoff_names_completes(world: World) -> None:
    world.short_handoff_names = True
    result = await world.run()
    assert result.completed
    assert "no handoff for leaves" not in world.digest_text()


async def _c5_text_with_handoff_files(world: World, names: list[str]) -> str:
    world.write_handoffs = False
    handoffs = world.tmp / "ws" / orchestrator.plan_dir_name(world.item) / "handoffs"
    handoffs.mkdir(parents=True, exist_ok=True)
    for name in names:
        (handoffs / name).write_text("x")
    result = await world.run()
    assert not result.completed
    return world.digest_text()


async def test_c5_lists_unmatched_handoff_files(world: World) -> None:
    text = await _c5_text_with_handoff_files(world, ["notes.md"])
    assert "no handoff for leaves" in text
    assert "handoff files not matched to any leaf: notes.md" in text


async def test_c5_notes_empty_handoff_dir(world: World) -> None:
    text = await _c5_text_with_handoff_files(world, [])
    assert "no handoff for leaves" in text
    assert "handoff directory has no unmatched .md files" in text


async def test_c5_truncates_unmatched_handoff_files(world: World) -> None:
    text = await _c5_text_with_handoff_files(world, [f"extra{i:02d}.md" for i in range(25)])
    assert "extra19.md" in text
    assert "extra20.md" not in text
    assert " and 5 more" in text


async def test_build_without_every_handoff_stops_at_c5(world: World) -> None:
    world.write_handoffs = False  # the agent exited 0 with leaves unbuilt (background sub-agent killed)
    result = await world.run()
    assert not result.completed
    assert "no handoff for leaves" in world.digest_text()
    assert "agent:push" not in world.events
    assert RunRecord.open(world.tmp / "ws", ITEM).retries["build:retry-cycles"] == 1


async def test_build_with_uncommitted_changes_stops_at_c5(world: World) -> None:
    world.dirty_after_build = True  # a killed sub-agent leaves its edits behind
    result = await world.run()
    assert not result.completed
    assert "uncommitted changes" in world.digest_text()
    assert "agent:push" not in world.events


# ------------------------------------------------------------- refactor stage plumbing (#208)


async def test_legacy_build_complete_record_resumes_into_refactor(world: World) -> None:
    world.push_rc = 1
    assert (await world.run()).checkpoint is Checkpoint.C8
    world.push_rc = 0
    world.branch_exists = True
    world.current_branch = "sisyphus/other-item-12345678"
    world.ancestor_rc_after_pr = 1
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    rec.mark_stage("build", "complete")  # a record written before the refactor stage existed
    result = await world.run()
    assert result.completed
    assert result.stages_skipped == ("intake", "plan", "prework", "build")
    assert result.stages_run == ("refactor", "push", "open-pr")
    assert branch_name(ITEM) in world.checkouts  # a resume at refactor returns the clone to the item branch
    assert world.events.count("agent:build") == 1


def _bare_run(world: World) -> orchestrator._Run:
    run = object.__new__(orchestrator._Run)
    run.rec = RunRecord.open(world.tmp / "ws", ITEM)
    return run


def test_refactor_stop_checkpoints_and_c5_counter(world: World) -> None:
    run = _bare_run(world)
    path = world.tmp / "stop.json"
    path.write_text(json.dumps({"checkpoint": "C5", "detail": "again"}))
    with pytest.raises(orchestrator._Stop) as exc:
        run.raise_stop_report("refactor", path)
    assert exc.value.checkpoint is Checkpoint.C5
    assert run.rec.retries == {orchestrator.REFACTOR_RETRY_KEY: 1}
    for cp in ("C3", "C4"):
        path.write_text(json.dumps({"checkpoint": cp, "detail": "x"}))
        with pytest.raises(orchestrator._Stop):
            run.raise_stop_report("refactor", path)
    assert run.rec.retries == {orchestrator.REFACTOR_RETRY_KEY: 1}  # only C5 counts


def test_c2_stop_in_the_refactor_stage_is_rejected(world: World) -> None:
    path = world.tmp / "stop.json"
    path.write_text(json.dumps({"checkpoint": "C2", "detail": "x"}))
    with pytest.raises(OrchestratorError, match="not valid for stage refactor"):
        _bare_run(world).raise_stop_report("refactor", path)


async def test_stages_lists_refactor_in_order(world: World) -> None:
    run = _bare_run(world)
    assert run.stages() == list(orchestrator.STAGE_ORDER)
    assert run.stages().index("refactor") == 4


async def test_every_stage_has_a_row_in_each_stage_table(world: World) -> None:
    from dotharness.sisyphus.resume import RESET_KEYS

    run = _bare_run(world)
    handlers = run.stage_handlers()
    for stage in orchestrator.STAGE_ORDER:
        assert stage in RESET_KEYS
        assert stage in handlers
        assert stage in run.stages()
    assert handlers[orchestrator.PREWORK_STAGE] == run.stage_prework
    assert orchestrator._STOP_CHECKPOINTS[orchestrator.PREWORK_STAGE] == {"C3", "C4", "C5"}


# ------------------------------------------------------------- disabled refactor stage skip (#208)


def _forbid_refactor(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def boom(self: orchestrator._Run) -> None:
        calls.append("handler")

    real = orchestrator._Run.check_time

    def check(self: orchestrator._Run) -> None:
        calls.append("check_time")
        real(self)

    monkeypatch.setattr(orchestrator._Run, "stage_refactor", boom)
    monkeypatch.setattr(orchestrator._Run, "check_time", check)
    return calls


async def test_disabled_refactor_is_skipped_on_a_fresh_run(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.refactor_enabled = False
    calls = _forbid_refactor(monkeypatch)
    marks = world.mark_log(monkeypatch)
    result = await world.run()
    assert result.completed
    assert result.stages_skipped == ("refactor",)
    assert result.stages_run == ("intake", "plan", "prework", "build", "push", "open-pr")
    assert calls == ["check_time"] * 6  # one per stage that ran; none for refactor, no handler call
    assert "agent:refactor" not in world.events
    assert f"git push origin {branch_name(ITEM)}" in world.events
    assert "open_pr" in world.events
    assert not [m for m in marks if m[0] == "refactor"]


async def test_enabled_default_does_not_skip_refactor(world: World) -> None:
    result = await world.run()
    assert result.completed
    assert "refactor" not in result.stages_skipped
    assert "refactor" in result.stages_run


async def test_disabled_refactor_resume_after_complete_build_skips_once(world: World) -> None:
    world.push_rc = 1
    assert (await world.run()).checkpoint is Checkpoint.C8
    world.refactor_enabled = False
    world.push_rc = 0
    world.branch_exists = True
    world.current_branch = "sisyphus/other-item-12345678"
    world.ancestor_rc_after_pr = 1
    RunRecord.open(world.tmp / "ws", ITEM).mark_stage("build", "complete")
    result = await world.run()
    assert result.completed
    assert result.stages_skipped == ("intake", "plan", "prework", "build", "refactor")
    assert result.stages_run == ("push", "open-pr")


async def test_disabled_refactor_resume_past_it_has_no_duplicate(world: World) -> None:
    world.push_rc = 1
    assert (await world.run()).checkpoint is Checkpoint.C8
    world.refactor_enabled = False
    world.push_rc = 0
    world.branch_exists = True
    world.current_branch = "sisyphus/other-item-12345678"
    world.ancestor_rc_after_pr = 1
    result = await world.run()  # record is at push: refactor is before start
    assert result.stages_skipped.count("refactor") == 1


# ------------------------------------------- pre-work PR, stacked (effective) base, pre-work inputs

PREWORK_BRANCH = f"{branch_name(ITEM)}-prework"
STACKED = "pw-branch"


def _new_run(world: World) -> orchestrator._Run:
    return orchestrator._Run(ITEM, world.config(), world.options(), world.agent, world.shell, world, world.clock, world)


def _calls(world: World, *prefix: str) -> list[tuple[str, ...]]:
    return [c for c, _cwd in world.shell_calls if c[1 : 1 + len(prefix)] == prefix]


def _stack(world: World, base: str = STACKED) -> None:
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    rec.base_branch = base
    rec.save()


def test_effective_base_is_the_resolved_base_until_a_stored_one_exists(world: World) -> None:
    run = _new_run(world)
    assert run.effective_base == "base-branch"
    _stack(world)
    assert _new_run(world).effective_base == STACKED  # a fresh run (resume) reads the stored value
    assert _new_run(world).opt.base_branch == "base-branch"


async def test_prepare_branch_cuts_the_feature_from_the_resolved_base_without_a_stack(world: World) -> None:
    await _new_run(world).prepare_branch()
    assert _calls(world, "fetch") == [("git", "fetch", "origin", "base-branch")]
    assert _calls(world, "checkout") == [("git", "checkout", "-b", branch_name(ITEM), "origin/base-branch")]


async def test_prepare_branch_cuts_the_feature_from_the_prework_branch(world: World) -> None:
    _stack(world, PREWORK_BRANCH)
    run = _new_run(world)
    await run.prepare_branch()
    assert _calls(world, "fetch") == [("git", "fetch", "origin", PREWORK_BRANCH)]
    assert _calls(world, "checkout") == [("git", "checkout", "-b", branch_name(ITEM), f"origin/{PREWORK_BRANCH}")]
    assert run.created_branches() == {branch_name(ITEM)}  # the pre-work branch is not in the created set


async def test_every_base_reader_sees_the_effective_base(world: World) -> None:
    _stack(world)
    run = _new_run(world)
    world.changed = "M\0tools/pkg/x.py\0"
    await run._name_status()
    await run.list_modified_code_units()
    await run.build_gate_plan()
    diffs = _calls(world, "diff")
    assert ("git", "diff", "--name-status", "-z", f"origin/{STACKED}...HEAD") in diffs
    assert ("git", "diff", "--numstat", f"origin/{STACKED}...HEAD", "--", "tools/pkg/x.py") in diffs
    assert ("git", "diff", "--name-only", f"origin/{STACKED}...HEAD") in diffs
    assert not [d for d in diffs if "origin/base-branch" in " ".join(d)]


@pytest.mark.parametrize(("stored", "expected"), [(None, "base-branch"), (STACKED, STACKED)])
async def test_gate_plan_diffs_against_the_pre_work_branch_after_the_switch(
    world: World, stored: str | None, expected: str
) -> None:
    if stored:
        _stack(world, stored)
    plan, reason = await _new_run(world).build_gate_plan()
    assert reason is None
    assert plan
    assert _calls(world, "diff") == [("git", "diff", "--name-only", f"origin/{expected}...HEAD")]


async def test_resume_with_a_stored_base_stacks_build_gate_pr_and_phase_list(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.requirements = "# Requirements: thing\n\nSummary.\n"  # an owned plan, so the phase list runs git log
    world.build_stops = [{"checkpoint": "C3", "leaf": "13-foo", "detail": "Use A or B?"}]
    await world.run()
    _stack(world, PREWORK_BRANCH)
    world.branch_exists = False  # the feature branch is cut again, now from the pre-work branch
    world.shell_calls.clear()
    world.log_calls.clear()

    async def find(branch: str) -> PullRequest | None:
        return PullRequest(7, "https://example.test/pr/7") if branch == PREWORK_BRANCH else None

    monkeypatch.setattr(world, "find_pr", find)
    result = await world.run(base_branch="fresh-base")  # a freshly resolved base never overrides the stored one
    assert result.completed
    cut = ("git", "checkout", "-b", branch_name(ITEM), f"origin/{PREWORK_BRANCH}")
    assert _calls(world, "checkout", "-b") == [cut, cut]  # build, then refactor (the fake never keeps the branch)
    assert ("git", "rev-list", "--count", f"origin/{PREWORK_BRANCH}..HEAD") in [c for c, _ in world.shell_calls]
    assert ("git", "diff", "--name-only", f"origin/{PREWORK_BRANCH}...HEAD") in [c for c, _ in world.shell_calls]
    # The build stage reads what prework changed (resolved base .. prework branch), then the phase list runs.
    assert [c[-1] for c in world.log_calls] == [
        f"origin/fresh-base..{PREWORK_BRANCH}",
        f"origin/{PREWORK_BRANCH}..HEAD",
    ]
    assert world.log_calls[1] == ["log", "--reverse", "--format=%h%x09%s", f"origin/{PREWORK_BRANCH}..HEAD"]
    branch, base, _title, body = world.opened[0]
    assert (branch, base) == (branch_name(ITEM), PREWORK_BRANCH)
    assert body.count("Stacked on the pre-work PR: https://example.test/pr/7") == 1
    assert sum("pre-work PR" in line for line in body.splitlines()) == 1


async def test_no_stored_base_means_no_back_link_and_the_resolved_base(world: World) -> None:
    await world.run()
    _branch, base, _title, body = world.opened[0]
    assert base == "base-branch"
    assert "pre-work" not in body
    assert RunRecord.open(world.tmp / "ws", ITEM).base_branch is None


def _request(branch: str) -> object:
    return parse_push_argv(["push", "origin", branch], history_rewrite=False, needs_rebase=False)


def test_push_guard_protects_the_resolved_base_not_the_effective_one(world: World) -> None:
    _stack(world)
    run = _new_run(world)
    with pytest.raises(OrchestratorError, match="push to the default branch 'base-branch' is forbidden"):
        run.check_push_guard(_request("base-branch"), extra_created=("base-branch",))
    run.check_push_guard(_request(STACKED), extra_created=(STACKED,))  # the pre-work branch itself is pushable


def test_push_guard_refuses_a_prework_branch_nobody_declared_created(world: World) -> None:
    with pytest.raises(OrchestratorError, match="was not created by Sisyphus"):
        _new_run(world).check_push_guard(_request(PREWORK_BRANCH))


async def test_publish_pushes_and_opens_one_draft_pr_against_the_resolved_base(world: World) -> None:
    run = _new_run(world)
    world.ahead = "2"
    world.git_log = "abc1234\tvibe_heal fix a.py\n"
    await run.prework_publish(("tools/pkg/a.py",))
    assert world.events == ["git push origin " + PREWORK_BRANCH, "find_pr", "open_pr"]
    branch, base, title, body = world.opened[0]
    assert (branch, base) == (PREWORK_BRANCH, "base-branch")
    assert title.startswith("Prework: ")
    assert body.splitlines()[0].startswith(f"Code-health preparation for {ITEM[0]}\u200b{ITEM[1:]}")
    assert "tools/pkg/a.py" in body
    assert RunRecord.open(world.tmp / "ws", ITEM).base_branch == PREWORK_BRANCH
    assert run.effective_base == PREWORK_BRANCH


async def test_publish_with_no_commits_pushes_nothing_and_keeps_the_base(world: World) -> None:
    run = _new_run(world)
    world.ahead = "0"
    await run.prework_publish(("tools/pkg/a.py",))
    assert world.events == []
    assert world.opened == []
    assert run.effective_base == "base-branch"
    assert RunRecord.open(world.tmp / "ws", ITEM).base_branch is None


async def test_publish_reuses_an_existing_pr(world: World) -> None:
    world.existing_pr = PullRequest(9, "https://example.test/pr/9")
    run = _new_run(world)
    await run.prework_publish(("tools/pkg/a.py",))
    await run.prework_publish(("tools/pkg/a.py",))
    assert world.opened == []
    assert run.prework_pr == world.existing_pr
    assert world.events.count("find_pr") == 2
    assert run.effective_base == PREWORK_BRANCH


async def test_publish_stops_at_c8_when_the_host_fails_and_keeps_the_base(world: World) -> None:
    world.client_error = CodeHostError("host down")
    run = _new_run(world)
    with pytest.raises(orchestrator._Stop) as exc:
        await run.prework_publish(("tools/pkg/a.py",))
    assert exc.value.checkpoint is Checkpoint.C8
    assert run.effective_base == "base-branch"


async def test_publish_stops_at_c8_when_the_push_fails(world: World) -> None:
    world.push_rc = 1
    run = _new_run(world)
    with pytest.raises(orchestrator._Stop) as exc:
        await run.prework_publish(("tools/pkg/a.py",))
    assert exc.value.checkpoint is Checkpoint.C8
    assert world.opened == []


async def test_publish_body_honours_a_body_limited_client(world: World) -> None:
    class Limited(World):
        max_body_chars = 140

    (world.tmp / "limited").mkdir()
    limited = Limited(world.tmp / "limited")
    run = orchestrator._Run(
        ITEM, limited.config(), limited.options(), limited.agent, limited.shell, limited, limited.clock, limited
    )
    await run.prework_publish(tuple(f"tools/pkg/file{i}.py" for i in range(30)))
    assert len(limited.opened[0][3]) <= 140
    assert limited.opened[0][3].startswith("Code-health preparation")


@pytest.mark.parametrize("disclaimer", [True, False])
async def test_publish_assembly_failure_fallback_follows_the_disclaimer_setting(
    world: World, monkeypatch: pytest.MonkeyPatch, disclaimer: bool
) -> None:
    def boom(*_a: object, **_k: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(orchestrator.prbody, "compose_prework_body", boom)
    world.disclaimer = disclaimer
    world.ahead = "2"
    run = _new_run(world)
    await run.prework_publish(("tools/pkg/a.py",))
    statement = orchestrator.prbody.prework_statement(ITEM)
    assert world.opened[0][3] == (append_disclaimer(statement) if disclaimer else statement)


def _scope_leaf(world: World, scope: str) -> None:
    (world.phases / "00-leaf0-leaf.md").write_text(f"## Scope\n{scope}\n\n## Requirements\nx\n")


async def test_load_inputs_reads_scope_from_the_resolved_base_tree(world: World) -> None:
    _scope_leaf(world, "- tools/pkg/x.py\n- tools/pkg/missing.py\n- tools/pkg/test_x.py")
    world.tree = "tools/pkg/x.py\0tools/pkg/test_x.py\0"
    run = _new_run(world)
    await run.load_prework_inputs()
    assert run.prework_files == ("tools/pkg/x.py",)
    assert world.tree_calls == [["ls-tree", "-r", "--name-only", "-z", "origin/base-branch"]]
    assert run.prework_vibeheal is False
    assert run.prework_vibeheal_env_file is None


async def test_load_inputs_detects_vibe_heal_configuration(world: World) -> None:
    _scope_leaf(world, "- tools/pkg/x.py")
    (world.repo / ".env.vibeheal").write_text("SONARQUBE_URL=https://example.test\n")
    run = _new_run(world)
    await run.load_prework_inputs()
    assert run.prework_vibeheal is True
    assert run.prework_vibeheal_env_file == world.repo / ".env.vibeheal"


async def test_load_inputs_stores_a_variant_env_file(world: World) -> None:
    _scope_leaf(world, "- tools/pkg/x.py")
    (world.repo / ".env.vibeheal.self").write_text("SONARQUBE_URL=https://example.test\n")
    run = _new_run(world)
    await run.load_prework_inputs()
    assert run.prework_vibeheal is True
    assert run.prework_vibeheal_env_file == world.repo / ".env.vibeheal.self"


async def test_load_inputs_looks_in_the_config_dir_too(world: World) -> None:
    _scope_leaf(world, "- tools/pkg/x.py")
    config_dir = world.tmp / "cfg"
    config_dir.mkdir()
    (config_dir / ".env.vibeheal").write_text("SONARQUBE_URL=https://example.test\n")
    run = orchestrator._Run(
        ITEM,
        world.config(),
        world.options(config_dir=config_dir),
        world.agent,
        world.shell,
        world,
        world.clock,
        world,
    )
    await run.load_prework_inputs()
    assert run.prework_vibeheal is True
    assert run.prework_vibeheal_env_file == config_dir / ".env.vibeheal"


@pytest.mark.parametrize("scope", ["- /etc/passwd", "- ../outside.py"])
async def test_invalid_scope_entry_is_an_orchestrator_error(world: World, scope: str) -> None:
    _scope_leaf(world, scope)
    with pytest.raises(OrchestratorError, match="prework: cannot read the pre-work set"):
        await _new_run(world).load_prework_inputs()


async def test_failing_tree_listing_is_an_orchestrator_error(world: World) -> None:
    _scope_leaf(world, "- tools/pkg/x.py")
    world.tree_rc = 128
    with pytest.raises(OrchestratorError, match="prework: cannot read the pre-work set"):
        await _new_run(world).load_prework_inputs()


async def test_bad_scope_ends_the_run_with_an_error_stop_record_and_no_agent_for_build(world: World) -> None:
    world.leaves = 1
    original = world.agent

    async def agent(prompt: str) -> None:
        await original(prompt)
        if "Stage to run now: `plan`" in prompt:
            _scope_leaf(world, "- ../outside.py")

    world.agent = agent  # type: ignore[method-assign]
    with pytest.raises(OrchestratorError, match="prework"):
        await world.run()
    assert "agent:build" not in world.events
    stop = read_stop_record(RunRecord.open(world.tmp / "ws", ITEM).path)
    assert stop is not None
    assert stop.checkpoint is None
    assert "prework" in stop.detail


# ------------------------------------------------------------ no code host (pull request steps skipped)

NO_HOST_NOTE = "no code host configured: pull request skipped"


async def test_no_host_run_completes_with_one_note_and_no_pr_state(world: World) -> None:
    world.no_host = True
    result = await world.run()
    assert result.completed
    assert result.pr is None
    assert result.stages_run[-1] == "open-pr"
    assert world.find_calls == 0
    assert world.opened == []
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    assert rec.checkpoint is None
    assert orchestrator.PR_NUMBER_KEY not in rec.retries
    digest = world.digest_text()
    assert digest.count(NO_HOST_NOTE) == 1
    assert f"{ITEM}: no pull request (no code host)" in digest
    assert "draft PR" not in digest
    assert "local branch removed" not in digest


async def test_no_host_gate_still_runs_but_writes_no_gate_record(world: World) -> None:
    world.no_host = True
    await world.run()
    assert [e for e in world.events if e.startswith("gate")] == ["gate:make check@repo", "gate:make test@repo"]
    assert _gate_record_paths() == []
    assert "gate passed" in world.digest_text()


async def test_no_host_gate_failure_is_still_a_recorded_failure(world: World) -> None:
    world.no_host = True
    world.gate_rc = 1
    result = await world.run()
    assert result.completed
    rec = RunRecord.open(world.tmp / "ws", ITEM)
    assert rec.retries.get(orchestrator.GATE_FAILED_KEY) == 1
    digest = world.digest_text()
    assert "gate failed" in digest
    assert digest.count(NO_HOST_NOTE) == 1
    assert _gate_record_paths() == []


async def test_no_host_gate_not_run_note_has_no_pr_number(world: World) -> None:
    world.no_host = True
    world.changed = ""
    await world.run()
    digest = world.digest_text()
    assert "gate not run" in digest
    assert "PR #" not in digest


async def test_no_host_invalid_gate_config_still_fails_before_the_skip(world: World) -> None:
    world.no_host = True
    (world.repo / ".spec-prism-flow.toml").write_text('[build]\ncommands = ["make check"]\n[[build.gate]]\nbogus = 1\n')
    with pytest.raises(OrchestratorError):
        await world.run()


async def test_no_host_note_is_never_repeated_across_a_resume(world: World) -> None:
    world.no_host = True
    await world.run()
    await world.run()
    assert world.digest_text().count(NO_HOST_NOTE) <= 1


async def test_no_host_status_check_prs_sees_no_pr_number(world: World) -> None:
    from dotharness.sisyphus.cli import _pr_closed

    world.no_host = True
    await world.run()
    rec = RunRecord.open(world.tmp / "ws", ITEM)

    async def boom(number: int) -> str:
        raise AssertionError("no lookup without a PR number")

    assert await _pr_closed(rec, None, boom) is False


async def test_no_host_cleanup_deletes_the_branch_when_git_proves_the_merge(world: World) -> None:
    world.no_host = True
    _cleanup_ready(world)  # proof (1) is git only: the pushed head is an ancestor of origin/<branch>
    result = await world.run()
    assert result.completed
    assert ["branch", "-d", branch_name(ITEM)] in world.branch_cmds
    digest = world.digest_text()
    assert f"{ITEM}: no pull request (no code host)" in digest


async def test_no_host_cleanup_keeps_branch_when_only_a_pr_lookup_could_prove_it(world: World) -> None:
    world.no_host = True
    world.ancestor_rc_after_pr = 1  # proofs 1 and 2 fail; proof 3 needs a lookup, which does not exist
    _cleanup_ready(world)
    result = await world.run()
    assert result.completed
    assert not any(c[:2] == ["branch", "-d"] for c in world.branch_cmds)
    assert world.pr_state_refs == []


async def test_no_host_push_failure_still_stops_at_c8(world: World) -> None:
    world.no_host = True
    world.push_rc = 1
    result = await world.run()
    _assert_stop(world, result, Checkpoint.C8)


async def test_stage_intake_passes_fetch_ticket_to_run_intake(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    real = orchestrator.run_intake

    async def spy(item, config, runner, record=None, **kwargs):
        seen.update(kwargs)
        return await real(item, config, runner, record, **kwargs)

    monkeypatch.setattr(orchestrator, "run_intake", spy)
    await world.run()
    assert seen["fetch_ticket"] is fake_fetch_ticket
