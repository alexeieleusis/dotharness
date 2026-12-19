"""CLI tests: typer CliRunner, fake services, a fake ``run_item`` and tmp dirs.

No test runs an agent, the harness, gh, spec-prism-flow or ``git push``.
"""

# ruff: noqa: TRY003
from __future__ import annotations

import ast
import asyncio
import re
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import typer
from typer.testing import CliRunner

from dotharness.ai_backend import RunResult
from dotharness.backends.claude import ClaudeOptions
from dotharness.backends.opencode import OpencodeOptions
from dotharness.code_host import (
    Capability,
    ChangeRequestState,
    CodeHostError,
    ConfigurationError,
    UnsupportedCapabilityError,
)
from dotharness.code_host.testing import InMemoryCodeHost
from dotharness.sisyphus import cli, doctor
from dotharness.sisyphus import intake as intake_module
from dotharness.sisyphus import intake_io as intake_io_module
from dotharness.sisyphus.agent import AgentError, make_agent_runner
from dotharness.sisyphus.cleanup import PrInfo
from dotharness.sisyphus.cli import Services, app
from dotharness.sisyphus.config import ConfigError, ProjectConfig, SisyphusConfig, WorkItemSource, load_config
from dotharness.sisyphus.hostticket import host_ticket_path, make_ticket_fetcher
from dotharness.sisyphus.intake import IntakeGitFailed, IntakeResult, OpenDecision
from dotharness.sisyphus.lock import LockHeld, clone_lock
from dotharness.sisyphus.orchestrator import (
    BRANCH_CREATED_KEY,
    GATE_FAILED_KEY,
    OPEN_PR_STAGE,
    PR_NUMBER_KEY,
    GitCommandFailed,
    PullRequest,
    _Run,
    branch_name,
)
from dotharness.sisyphus.pick import (
    Candidate,
    HostIssueTracker,
    HostLabelRemover,
    HostPullRequestLookup,
    HostRepository,
    LinkedPr,
)
from dotharness.sisyphus.rails import Checkpoint
from dotharness.sisyphus.resume import is_parked
from dotharness.sisyphus.runrecord import RunRecord, encode_item, record_path
from dotharness.sisyphus.stoprecord import (
    build_abandoned_record,
    build_stop_record,
    is_abandoned,
    read_stop_record,
    write_stop_record,
)
from dotharness.sisyphus.subproc import CommandFailed, CommandResult

TODAY = datetime(2026, 1, 2, tzinfo=UTC)


async def _noop_agent(_prompt: str) -> None:
    return None


async def _main_branch() -> str:
    return "main"


class FakeTracker:
    def __init__(self, refs: Sequence[str] = ()) -> None:
        self.refs = list(refs)
        self.error: Exception | None = None

    async def list_candidates(self, source: WorkItemSource) -> Sequence[Candidate]:
        if self.error:
            raise self.error
        return [Candidate(r, r, None, "", ("me@x.io",), (), "Todo") for r in self.refs]


class FakeLookup:
    async def linked_prs(self, issue_number: int) -> Sequence[LinkedPr]:
        return []

    async def open_pr_bodies(self) -> Sequence[str]:
        return []


class FakePrs:
    def __init__(self, open_branches: dict[str, PullRequest] | None = None) -> None:
        self.open = open_branches or {}

    async def find_pr(self, branch: str) -> PullRequest | None:
        return self.open.get(branch)

    async def pr_state(self, ref: str) -> PrInfo | None:
        return None

    async def open_pr(self, branch: str, base: str, title: str, body: str) -> PullRequest:
        raise AssertionError("not used")


@dataclass
class Env:
    root: Path
    config: Path
    services: Services

    def invoke(self, *args: str):
        return CliRunner().invoke(app, list(args), obj=lambda _cfg: self.services)

    @property
    def digest(self) -> str:
        return (self.root / "digests" / "2026-01-02.md").read_text()


class FakeLabelRemover:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    async def remove_label(self, number: int, label: str) -> None:
        self.calls.append((number, label))


def make_env(
    tmp_path: Path,
    refs: Sequence[str] = (),
    prs: FakePrs | None = None,
    digest: str | None = None,
    extra: str = "",
    with_digest_section: bool = True,
    agent: bool = True,
) -> Env:
    (tmp_path / "repo").mkdir()
    digest_t = digest if digest is not None else str(tmp_path / "digests" / "<date>.md")
    text = f"""[project]
repo_dir = "{tmp_path / "repo"}"
workspace_dir = "{tmp_path / "ws"}"
brief_path_template = "<workspace_dir>/<item-id>.md"

[source.work_item]
kind = "linear"
assignee = "me@x.io"
pick_state = "Todo"
"""
    if agent:
        text += '\n[agent]\nbackend = "claude"\n'
    if with_digest_section:
        text += f'\n[digest]\npath_template = "{digest_t}"\n'
    cfg = tmp_path / ".sisyphus.toml"
    cfg.write_text(text + extra)
    services = Services(
        tracker=FakeTracker(refs),
        lookup=FakeLookup(),
        pr_client=prs or FakePrs(),
        label_remover=FakeLabelRemover(),
        agent_runner=_noop_agent,
        lock_dir=tmp_path / "locks",
        today=TODAY,
        repo_info=_main_branch,
    )
    return Env(tmp_path, cfg, services)


def items(state: dict[str, Any]) -> list[str]:
    return [c[0] for c in state["calls"]]


def test_help_lists_run_and_intake() -> None:
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "run" in result.output
    assert "intake" in result.output


def test_nothing_to_do_exits_zero_silently(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path)
    result = env.invoke("run", "--config", str(env.config))
    assert (result.exit_code, result.output) == (0, "")
    assert fake_run_item["calls"] == []
    assert not (tmp_path / "digests").exists()


def test_nothing_to_do_needs_no_base_digest_or_backend(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, with_digest_section=False, agent=False)
    result = env.invoke("run", "--config", str(env.config))
    assert (result.exit_code, result.output) == (0, "")


def test_picks_and_runs_item_with_base_and_writes_digest(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    result = env.invoke("run", "--config", str(env.config), "--base", "feature-base")
    assert result.exit_code == 0, result.output
    ((item, options, kwargs),) = fake_run_item["calls"]
    assert item == "ENG-1"
    assert options.base_branch == "feature-base"
    assert options.default_branch == "main"
    assert options.lock_dir == tmp_path / "locks"
    assert kwargs["write_digest_file"] is False
    assert kwargs["pr_client"] is env.services.pr_client
    assert kwargs["label_remover"] is env.services.label_remover
    assert "ENG-1: draft PR #7" in result.output
    assert "## Needs you" in env.digest


def test_base_flag_wins_over_config(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    env.config.write_text(env.config.read_text().replace("[project]\n", '[project]\nbase_branch = "cfg-base"\n', 1))
    assert env.invoke("run", "--config", str(env.config), "--base", "flag-base").exit_code == 0
    assert fake_run_item["calls"][0][1].base_branch == "flag-base"


def test_config_base_wins_over_main(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    env.config.write_text(env.config.read_text().replace("[project]\n", '[project]\nbase_branch = "cfg-base"\n', 1))
    assert env.invoke("run", "--config", str(env.config)).exit_code == 0
    assert fake_run_item["calls"][0][1].base_branch == "cfg-base"


def test_base_defaults_to_main_when_neither_given(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    assert env.invoke("run", "--config", str(env.config)).exit_code == 0
    assert fake_run_item["calls"][0][1].base_branch == cli.DEFAULT_BASE_BRANCH == "main"


def test_max_tickets_per_run_caps_picks(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["A-1", "A-2", "A-3"], extra="\n[limits]\nmax_tickets_per_run = 2\n")
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 0
    assert items(fake_run_item) == ["A-1", "A-2"]
    assert len(list((tmp_path / "digests").iterdir())) == 1


def test_default_is_one_ticket(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["A-1", "A-2"])
    env.invoke("run", "--config", str(env.config), "--base", "b")
    assert items(fake_run_item) == ["A-1"]


def test_started_item_is_skipped(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["A-1", "A-2"])
    RunRecord.open(tmp_path / "ws", "A-1")
    env.invoke("run", "--config", str(env.config), "--base", "b")
    assert items(fake_run_item) == ["A-2"]


def test_max_run_minutes_stops_before_next_item(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["A-1", "A-2"], extra="\n[limits]\nmax_tickets_per_run = 2\nmax_run_minutes = 1\n")
    now = [0.0]
    env.services.clock = lambda: now[0]
    fake_run_item["hook"] = lambda _c, _o: now.__setitem__(0, 120.0)
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 0
    assert items(fake_run_item) == ["A-1"]
    assert "max_run_minutes (1) reached before starting A-2" in env.digest


def test_open_pr_of_earlier_item_does_not_block_pick(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    prs = FakePrs({branch_name("OLD-1"): PullRequest(3, "http://pr/3")})
    env = make_env(tmp_path, ["NEW-1"], prs=prs)
    rec = RunRecord.open(tmp_path / "ws", "OLD-1")
    rec.mark_stage(OPEN_PR_STAGE, "complete")
    rec.increment_retry(BRANCH_CREATED_KEY)
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 0
    assert items(fake_run_item) == ["NEW-1"]
    assert "awaiting-review" not in env.digest
    assert "awaits review" not in env.digest


def test_status_of_finished_item_with_open_pr_is_none_without_pr_lookup(tmp_path: Path) -> None:
    looked_up: list[str] = []

    class SpyPrs(FakePrs):
        async def find_pr(self, branch: str) -> PullRequest | None:
            looked_up.append(branch)
            return await super().find_pr(branch)

    env = make_env(tmp_path, prs=SpyPrs({branch_name("OLD-1"): PullRequest(3, "http://pr/3")}))
    rec = RunRecord.open(tmp_path / "ws", "OLD-1")
    rec.mark_stage(OPEN_PR_STAGE, "complete")
    rec.increment_retry(BRANCH_CREATED_KEY)
    result = env.invoke("status", "--all", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert "awaiting: none" in result.output
    assert looked_up == []


def _status_workspace(tmp_path: Path) -> Any:
    """An env with one record per status case: abandoned, finished, checkpoint, error stop, in progress."""
    env = make_env(tmp_path)
    ws = tmp_path / "ws"
    abandoned = RunRecord.open(ws, "AB-1")
    abandoned.mark_stage("build")
    write_stop_record(
        abandoned.path,
        build_abandoned_record(
            "AB-1", stage="build", stage_status="in_progress", prior_label="l", reenable_command="r"
        ),
    )
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    # Legacy `ci-fix` stage (dropped in #129) still loads from old run records.
    RunRecord.open(ws, "LEG-1").mark_stage("ci-fix", "complete")
    leg_cp = RunRecord.open(ws, "LEG-CP-1")
    leg_cp.mark_stage("ci-fix", "complete")
    leg_cp.set_checkpoint("C1")
    leg_err = RunRecord.open(ws, "LEG-ERR-1")
    leg_err.mark_stage("ci-fix", "complete")
    write_stop_record(
        leg_err.path,
        build_stop_record(
            "LEG-ERR-1", checkpoint=None, stage="ci-fix", stage_status="complete", detail="x", resume_command="r"
        ),
    )
    leg_ab = RunRecord.open(ws, "LEG-AB-1")
    leg_ab.mark_stage("ci-fix", "complete")
    write_stop_record(
        leg_ab.path,
        build_abandoned_record(
            "LEG-AB-1", stage="ci-fix", stage_status="complete", prior_label="l", reenable_command="r"
        ),
    )
    fin_err = RunRecord.open(ws, "FIN-ERR-1")
    fin_err.mark_stage(OPEN_PR_STAGE, "complete")
    write_stop_record(
        fin_err.path,
        build_stop_record(
            "FIN-ERR-1",
            checkpoint=None,
            stage=OPEN_PR_STAGE,
            stage_status="complete",
            detail="x",
            resume_command="r",
        ),
    )
    fin_cp = RunRecord.open(ws, "FIN-CP-1")
    fin_cp.mark_stage(OPEN_PR_STAGE, "complete")
    fin_cp.set_checkpoint("C1")
    # Not reachable through normal operation (abandoning clears the checkpoint); built directly to pin 7.3's
    # checkpoint-first precedence in `_is_settled` and the awaiting label.
    ab_cp = RunRecord.open(ws, "AB-CP-1")
    ab_cp.mark_stage("build")
    ab_cp.set_checkpoint("C1")
    write_stop_record(
        ab_cp.path,
        build_abandoned_record(
            "AB-CP-1", stage="build", stage_status="in_progress", prior_label="l", reenable_command="r"
        ),
    )
    cp = RunRecord.open(ws, "CP-1")
    cp.mark_stage("plan")
    cp.set_checkpoint("C1")
    err = RunRecord.open(ws, "ERR-1")
    err.mark_stage("build")
    write_stop_record(
        err.path,
        build_stop_record(
            "ERR-1", checkpoint=None, stage="build", stage_status="in_progress", detail="x", resume_command="r"
        ),
    )
    RunRecord.open(ws, "RUN-1").mark_stage("build", "in_progress")
    # PR-state cases (`--check-prs`): C5-stopped at open-pr with a recorded PR, plus the ones that must stay shown.
    for ref, number in (("PR-MERGED-1", 11), ("PR-CLOSED-1", 12), ("PR-OPEN-1", 13), ("PR-FAIL-1", 14)):
        pr_rec = RunRecord.open(ws, ref)
        pr_rec.mark_stage(OPEN_PR_STAGE, "in_progress")
        pr_rec.retries[PR_NUMBER_KEY] = number
        pr_rec.set_checkpoint("C5")
        write_stop_record(
            pr_rec.path,
            build_stop_record(
                ref, checkpoint="C5", stage=OPEN_PR_STAGE, stage_status="in_progress", detail="x", resume_command="r"
            ),
        )
    pr_unknown = RunRecord.open(ws, "PR-UNKNOWN-1")  # checkpoint, no recorded PR number
    pr_unknown.mark_stage(OPEN_PR_STAGE, "in_progress")
    pr_unknown.set_checkpoint("C5")
    pr_run = RunRecord.open(ws, "PR-RUN-1")  # in progress, no stop record, PR already merged
    pr_run.mark_stage("build", "in_progress")
    pr_run.retries[PR_NUMBER_KEY] = 15
    pr_run.save()
    return env


PR_STATES = {11: "MERGED", 12: "CLOSED", 13: "OPEN", 15: "MERGED"}
PR_SHOWN = ["PR-FAIL-1", "PR-OPEN-1", "PR-RUN-1", "PR-UNKNOWN-1"]


def _spy_pr_state(env: Any) -> list[int]:
    looked_up: list[int] = []

    async def pr_state(number: int) -> str:
        looked_up.append(number)
        if number not in PR_STATES:
            raise CodeHostError(f"gh pr view failed (exit 1): no PR {number}")
        return PR_STATES[number]

    env.services.pr_state = pr_state
    return looked_up


def _shown(output: str) -> list[str]:
    return [line for line in output.splitlines() if line and not line.startswith((" ", "no items"))]


def _awaiting(output: str) -> dict[str, str]:
    found: dict[str, str] = {}
    item = ""
    for line in output.splitlines():
        if line and not line.startswith(" "):
            item = line
        elif line.strip().startswith("awaiting: "):
            found[item] = line.strip().removeprefix("awaiting: ")
    return found


PR_RECORDS = ["PR-CLOSED-1", "PR-FAIL-1", "PR-MERGED-1", "PR-OPEN-1", "PR-RUN-1", "PR-UNKNOWN-1"]


def test_status_hides_settled_items_by_default(tmp_path: Path) -> None:
    env = _status_workspace(tmp_path)
    looked_up = _spy_pr_state(env)
    result = env.invoke("status", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert sorted(_shown(result.output)) == [
        "AB-CP-1",
        "CP-1",
        "ERR-1",
        "FIN-CP-1",
        "FIN-ERR-1",
        "LEG-CP-1",
        "LEG-ERR-1",
        *PR_RECORDS,
        "RUN-1",
    ]
    assert _awaiting(result.output) == {
        "AB-CP-1": "you",
        "CP-1": "you",
        "ERR-1": "error",
        "FIN-CP-1": "you",
        "FIN-ERR-1": "error",
        "LEG-CP-1": "you",
        "LEG-ERR-1": "error",
        "PR-CLOSED-1": "you",
        "PR-FAIL-1": "you",
        "PR-MERGED-1": "you",
        "PR-OPEN-1": "you",
        "PR-RUN-1": "none",
        "PR-UNKNOWN-1": "you",
        "RUN-1": "none",
    }
    assert "no items needing attention" not in result.output
    assert looked_up == []  # no network without --check-prs


def test_status_check_prs_hides_merged_and_closed_and_fails_open(tmp_path: Path) -> None:
    env = _status_workspace(tmp_path)
    looked_up = _spy_pr_state(env)
    result = env.invoke("status", "--check-prs", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    shown = _shown(result.output)
    assert "PR-MERGED-1" not in shown
    assert "PR-CLOSED-1" not in shown
    # open PR, failing lookup, no recorded PR and in-progress-without-stop stay shown
    assert set(PR_SHOWN) <= set(shown)
    # one lookup per candidate; the in-progress record without a stop is never looked up
    assert sorted(looked_up) == [11, 12, 13, 14]
    assert "cannot check PR #14 for PR-FAIL-1" in result.stderr
    assert result.stderr.count("warning:") == 1


def test_status_check_prs_hidden_count_includes_pr_state_records(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    ws = tmp_path / "ws"
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    for ref, number in (("PR-MERGED-1", 11), ("PR-CLOSED-1", 12)):
        rec = RunRecord.open(ws, ref)
        rec.mark_stage(OPEN_PR_STAGE, "in_progress")
        rec.retries[PR_NUMBER_KEY] = number
        rec.set_checkpoint("C5")
    _spy_pr_state(env)
    result = env.invoke("status", "--check-prs", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "no items needing attention (3 hidden; use --all)"


def test_status_check_prs_skipped_for_all_and_explicit_ref(tmp_path: Path) -> None:
    env = _status_workspace(tmp_path)
    looked_up = _spy_pr_state(env)
    all_result = env.invoke("status", "--all", "--check-prs", "--config", str(env.config))
    assert all_result.exit_code == 0, all_result.output
    assert {"PR-MERGED-1", "PR-CLOSED-1"} <= set(_shown(all_result.output))
    ref_result = env.invoke("status", "PR-MERGED-1", "--check-prs", "--config", str(env.config))
    assert ref_result.exit_code == 0, ref_result.output
    assert _shown(ref_result.output) == ["PR-MERGED-1"]
    assert looked_up == []


def test_status_all_shows_every_item(tmp_path: Path) -> None:
    env = _status_workspace(tmp_path)
    result = env.invoke("status", "--all", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert sorted(_shown(result.output)) == [
        "AB-1",
        "AB-CP-1",
        "CP-1",
        "ERR-1",
        "FIN-1",
        "FIN-CP-1",
        "FIN-ERR-1",
        "LEG-1",
        "LEG-AB-1",
        "LEG-CP-1",
        "LEG-ERR-1",
        *PR_RECORDS,
        "RUN-1",
    ]
    awaiting = _awaiting(result.output)
    assert (awaiting["FIN-ERR-1"], awaiting["FIN-CP-1"], awaiting["AB-CP-1"]) == ("error", "you", "you")


def test_status_explicit_ref_shows_settled_item_without_all(tmp_path: Path) -> None:
    env = _status_workspace(tmp_path)
    for ref in ("AB-1", "FIN-1", "LEG-1", "LEG-AB-1"):
        result = env.invoke("status", ref, "--config", str(env.config))
        assert result.exit_code == 0, result.output
        assert _shown(result.output) == [ref]
    missing = env.invoke("status", "NOPE-1", "--config", str(env.config))
    assert missing.exit_code == 1
    assert "no run record for NOPE-1" in missing.output


def test_status_hides_finished_item_with_failed_gate_by_default_but_all_and_ref_show_it(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    ws = tmp_path / "ws"
    failed = RunRecord.open(ws, "GATE-1")
    failed.mark_stage(OPEN_PR_STAGE, "complete")
    failed.retries[GATE_FAILED_KEY] = 1
    failed.save()
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    default = env.invoke("status", "--config", str(env.config))
    assert default.exit_code == 0, default.output
    assert default.output.strip() == "no items needing attention (2 hidden; use --all)"
    shown_all = env.invoke("status", "--all", "--config", str(env.config))
    assert sorted(_shown(shown_all.output)) == ["FIN-1", "GATE-1"]
    ref = env.invoke("status", "GATE-1", "--config", str(env.config))
    assert ref.exit_code == 0, ref.output
    assert _shown(ref.output) == ["GATE-1"]


def test_status_all_hidden_reports_count_and_empty_says_no_items(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    empty = env.invoke("status", "--config", str(env.config))
    assert (empty.exit_code, empty.output.strip()) == (0, "no items")
    ws = tmp_path / "ws"
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    RunRecord.open(ws, "FIN-2").mark_stage(OPEN_PR_STAGE, "complete")
    RunRecord.open(ws, "LEG-1").mark_stage("ci-fix", "complete")
    result = env.invoke("status", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "no items needing attention (3 hidden; use --all)"


def test_lock_held_exits_zero_and_orchestrator_not_called(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    with clone_lock(tmp_path / "repo", tmp_path / "locks"):
        result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert (result.exit_code, result.output) == (0, "")
    assert fake_run_item["calls"] == []


def _is_locked(tmp_path: Path) -> bool:
    """True when a second open cannot take the clone lock right now."""
    try:
        with clone_lock(tmp_path / "repo", tmp_path / "locks"):
            return False
    except LockHeld:
        return True


def test_lock_held_for_whole_invocation_with_no_gap(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1", "ENG-2", "ENG-3"], extra="\n[limits]\nmax_tickets_per_run = 3\n")
    seen: dict[str, list[bool]] = {"pick": [], "items": []}
    real_pick = cli.pick_items

    def pick(*a: Any, **k: Any) -> Any:
        seen["pick"].append(_is_locked(tmp_path))
        return real_pick(*a, **k)

    fake_run_item["hook"] = lambda _c, _o: seen["items"].append(_is_locked(tmp_path))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "pick_items", pick)
        result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 0, result.output
    assert items(fake_run_item) == ["ENG-1", "ENG-2", "ENG-3"]
    assert seen == {"pick": [True], "items": [True, True, True]}
    assert all(c[2]["lock_held"] is True for c in fake_run_item["calls"])
    assert not _is_locked(tmp_path)


def test_lock_held_while_writing_digest(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    seen: list[bool] = []
    real = cli.write_digest

    def spy(*a: Any, **k: Any) -> Any:
        seen.append(_is_locked(tmp_path))
        return real(*a, **k)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "write_digest", spy)
        env.invoke("run", "--config", str(env.config), "--base", "b")
    assert seen == [True]


def test_lock_released_after_error(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    fake_run_item["raise"]["ENG-1"] = RuntimeError("boom")
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    assert not _is_locked(tmp_path)


def test_lock_released_after_success(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    env.invoke("run", "--config", str(env.config), "--base", "b")
    assert not _is_locked(tmp_path)


def test_lock_held_means_no_pick_or_run(
    tmp_path: Path, fake_run_item: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    touched: list[str] = []

    async def fake_pick(*_a: Any, **_k: Any) -> list[Any]:
        touched.append("p")
        return []

    monkeypatch.setattr(cli, "pick_items", fake_pick)
    with clone_lock(tmp_path / "repo", tmp_path / "locks"):
        result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert (result.exit_code, result.output) == (0, "")
    assert touched == []
    assert fake_run_item["calls"] == []


def test_checkpoint_stop_exits_zero_with_digest(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    fake_run_item["checkpoint"]["ENG-1"] = Checkpoint.C3
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 0
    assert "stopped at C3" in result.output
    assert "[C3] ENG-1" in env.digest


def test_unhandled_error_is_nonzero_and_digest_still_written(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    fake_run_item["raise"]["ENG-1"] = RuntimeError("agent exploded")
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    assert "agent exploded" in result.output
    assert "ENG-1: run failed: agent exploded" in env.digest


def test_tracker_failure_is_nonzero_and_digest_written(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    tracker = FakeTracker(["ENG-1"])
    tracker.error = RuntimeError("tracker down")
    env.services.tracker = tracker
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    assert "tracker down" in result.output
    assert "tracker down" in env.digest


def test_digest_write_failure_is_nonzero_with_stderr(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("file")
    env = make_env(tmp_path, ["ENG-1"], digest=str(blocker / "d.md"))
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    assert "cannot write digest" in result.stderr


def test_default_digest_path_when_no_digest_section(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"], with_digest_section=False)
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 0, result.output
    expected = tmp_path / "ws" / f"digest-{TODAY:%Y-%m-%d}.md"
    assert expected.is_file()
    assert f"digest: {expected}" in result.output
    assert "not set" not in result.output
    assert "not set" not in result.stderr


def test_empty_digest_path_template_is_config_error(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"], digest="")
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    assert "config error" in result.stderr
    assert "[digest] path_template" in result.stderr
    assert fake_run_item["calls"] == []


def test_config_error_is_nonzero(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[nope]\n")
    result = CliRunner().invoke(app, ["run", "--config", str(bad)])
    assert result.exit_code == 1
    assert "config error" in result.stderr
    missing = CliRunner().invoke(app, ["run", "--config", str(tmp_path / "missing.toml")])
    assert missing.exit_code == 1
    assert "not found" in missing.stderr


def test_missing_backend_when_work_exists(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"], agent=False)
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    assert "backend is not set" in result.output
    assert result.stderr.count("Error:") == 1
    assert fake_run_item["calls"] == []


# ----------------------------------------------------------------- intake


def test_intake_runs_intake_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)
    seen: dict[str, Any] = {}

    async def fake_intake(item, config, runner, record=None, **_kw):
        seen.update(item=item, record=record)
        return IntakeResult(tmp_path / "b.md", False, (OpenDecision(1, "Which tracker?"),))

    monkeypatch.setattr(cli, "run_intake", fake_intake)
    result = env.invoke("intake", "ENG-9", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert seen["item"] == "ENG-9"
    assert seen["record"].item == "ENG-9"
    assert f"brief: {tmp_path / 'b.md'}" in result.output
    assert "Which tracker?" in result.output


def test_intake_clean_prints_next_resume_hint_after_brief(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)

    async def fake_intake(item, config, runner, record=None, **_kw):
        assert record is not None
        record.mark_stage("intake", "complete")
        return IntakeResult(tmp_path / "b.md", False, ())

    monkeypatch.setattr(cli, "run_intake", fake_intake)
    result = env.invoke("intake", "ENG-9", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == f"brief: {tmp_path / 'b.md'}"
    assert lines[1] == f"next: sisyphus resume ENG-9 --config {shlex.quote(str(env.config.resolve()))}"
    assert len(lines) == 2


def test_intake_blocked_prints_no_next_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)

    async def fake_intake(item, config, runner, record=None, **_kw):
        assert record is not None
        record.mark_stage("intake", "complete")
        return IntakeResult(tmp_path / "b.md", True, (OpenDecision(1, "Which tracker?"),))

    monkeypatch.setattr(cli, "run_intake", fake_intake)
    result = env.invoke("intake", "ENG-9", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert "open decision (C1)" in result.output
    assert "next:" not in result.output


def test_status_shows_next_line_only_for_a_parked_record(tmp_path: Path) -> None:
    env = _status_workspace(tmp_path)
    ws = tmp_path / "ws"
    RunRecord.open(ws, "PARK-1").mark_stage("intake", "complete")
    result = env.invoke("status", "--all", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    blocks: dict[str, list[str]] = {}
    item = ""
    for line in result.output.splitlines():
        if line and not line.startswith(" "):
            item = line
        blocks.setdefault(item, []).append(line)
    with_next = [i for i, b in blocks.items() if any(line.strip().startswith("next:") for line in b)]
    assert with_next == ["PARK-1"]
    park = blocks["PARK-1"]
    expected = f"  next: sisyphus resume PARK-1 --config {shlex.quote(str(env.config.resolve()))}"
    assert park[park.index("  awaiting: none") + 1] == expected


def test_intake_lock_held_and_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("bad brief")

    monkeypatch.setattr(cli, "run_intake", boom)
    failed = env.invoke("intake", "ENG-9", "--config", str(env.config))
    assert failed.exit_code == 1
    assert "bad brief" in failed.output
    with clone_lock(tmp_path / "repo", tmp_path / "locks"):
        held = env.invoke("intake", "ENG-9", "--config", str(env.config))
    assert (held.exit_code, held.output) == (0, "")
    assert not _is_locked(tmp_path)


# ------------------------------------------------------ real service builders


class Proc:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout


def _result(returncode: int = 0, *, timed_out: bool = False, not_found: bool = False, stderr: str = "") -> RunResult:
    return RunResult(returncode, "", stderr, timed_out=timed_out, not_found=not_found)


async def test_agent_runner_launch_arguments(tmp_path: Path) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def fake_run(*args: Any, **kw: Any) -> RunResult:
        calls.append((args, kw))
        return _result()

    await make_agent_runner("claude", tmp_path, fake_run, timeout_minutes=3)("do it")
    await make_agent_runner("opencode", tmp_path, fake_run, timeout_minutes=3)("do it")
    assert calls[0][0] == ("claude", "do it")
    assert calls[0][1]["backend_options"] == ClaudeOptions(skip_permissions=True)
    assert calls[1][0] == ("opencode", "do it")
    assert calls[1][1]["backend_options"] == OpencodeOptions()  # no --standalone (D-4)
    assert calls[0][1]["cwd"] == tmp_path
    assert calls[0][1]["timeout"] == 180


async def test_agent_runner_failures(tmp_path: Path) -> None:
    def runner(result: RunResult) -> Any:
        async def launch(*_a: Any, **_k: Any) -> RunResult:
            return result

        return make_agent_runner("claude", tmp_path, launch, timeout_minutes=1)

    with pytest.raises(AgentError, match="the claude backend exited with status 3"):
        await runner(_result(3))("x")
    with pytest.raises(AgentError, match="cannot start the claude backend: no such file"):
        await runner(_result(127, not_found=True, stderr="no such file"))("x")
    with pytest.raises(AgentError, match="the claude backend timed out after 1 minutes"):
        await runner(_result(124, timed_out=True))("x")
    with pytest.raises(ConfigError):
        make_agent_runner(None, tmp_path, timeout_minutes=1)


def test_agent_runner_requires_timeout(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        make_agent_runner("claude", tmp_path)  # ty: ignore[missing-argument]


def _host_config(tmp_path: Path, host_toml: str) -> Any:
    tmp_path.mkdir(exist_ok=True)
    env = make_env(tmp_path)
    env.config.write_text(env.config.read_text() + "\n[source.host]\n" + host_toml)
    return load_config(env.config)


def test_create_host_no_token_cmd(tmp_path: Path) -> None:
    host, token = cli.create_host(_host_config(tmp_path, ""), tmp_path)
    assert token is None
    assert host is not None


def test_create_host_runs_token_cmd_eagerly(tmp_path: Path) -> None:
    cfg = _host_config(tmp_path, f"token_cmd = \"{sys.executable} -c 'print(1234)'\"\n")
    _host, token = cli.create_host(cfg, tmp_path)
    assert token == "1234"  # noqa: S105


def test_create_host_token_cmd_failure_text(tmp_path: Path) -> None:
    cfg = _host_config(tmp_path, f"token_cmd = \"{sys.executable} -c 'import sys; sys.exit(3)'\"\n")
    with pytest.raises(ConfigError) as ei:
        cli.create_host(cfg, tmp_path)
    assert str(ei.value) == "[source.host] token_cmd failed (exit 3) or printed no token"
    empty = _host_config(tmp_path / "second", f'token_cmd = "{sys.executable} -c pass"\n')
    with pytest.raises(ConfigError, match=r"failed \(exit 0\) or printed no token"):
        cli.create_host(empty, tmp_path)


def test_create_host_token_cmd_cannot_run_hides_argv(tmp_path: Path) -> None:
    cfg = _host_config(tmp_path, 'token_cmd = "/nonexistent/s3cret-prog"\n')
    with pytest.raises(ConfigError, match=r"failed to run \(OSError\)") as ei:
        cli.create_host(cfg, tmp_path)
    assert "s3cret" not in str(ei.value)


def test_create_host_token_cmd_timeout_is_config_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("dotharness.code_host.reference._seconds", lambda _operation: 0.2)
    cfg = _host_config(tmp_path, f"token_cmd = \"{sys.executable} -c 'import time; time.sleep(30)'\"\n")
    with pytest.raises(ConfigError) as ei:
        cli.create_host(cfg, tmp_path)
    assert str(ei.value) == "[source.host] token_cmd timed out"


@pytest.mark.parametrize(
    ("toml", "expected"), [("", True), ("disclaimer = true\n", True), ("disclaimer = false\n", False)]
)
def test_create_host_passes_disclaimer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml: str, expected: bool
) -> None:
    seen: list[Any] = []

    def fake(selection: Any) -> Any:
        seen.append(selection)
        return object()

    monkeypatch.setattr(cli, "create_code_host", fake)
    env = make_env(tmp_path)
    text = env.config.read_text()
    if toml:
        assert "[project]" in text
        text = text.replace("[project]\n", "[project]\n" + toml, 1)
    env.config.write_text(text)
    cli.create_host(load_config(env.config), tmp_path)
    assert seen[0].disclaimer is expected


def test_create_host_unknown_name(tmp_path: Path) -> None:
    cfg = _host_config(tmp_path, 'name = "nope"\n')
    with pytest.raises(ConfigError) as ei:
        cli.create_host(cfg, tmp_path)
    assert str(ei.value) == 'code host setting [source.host] name = "nope": host is not found'


def test_create_host_options_without_name(tmp_path: Path) -> None:
    cfg = _host_config(tmp_path, "[source.host.options]\nx = 1\n")
    with pytest.raises(
        ConfigError, match=r'name = "<unset>": options are set but \[source.host\] name has no host name'
    ):
        cli.create_host(cfg, tmp_path)


def test_default_services_unknown_host_exits_1(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.config.write_text(env.config.read_text() + '\n[source.host]\nname = "nope"\n')
    cfg = load_config(env.config)
    with pytest.raises(ConfigError, match="code host setting"):
        cli.default_services(cfg)


def _client(**kwargs: Any) -> tuple[InMemoryCodeHost, cli.HostPullRequestClient, HostRepository]:
    fake = InMemoryCodeHost(**kwargs)
    repo = HostRepository(fake.code_host())
    return fake, cli.HostPullRequestClient(repo), repo


@pytest.mark.parametrize("declared", [60_000, 1234, 0, -7, 10**9])
def test_host_pull_request_client_max_body_chars_is_the_declared_limit(declared: int) -> None:
    limits = SimpleNamespace(max_change_request_body_chars=declared)
    repo = SimpleNamespace(host=SimpleNamespace(declaration=SimpleNamespace(limits=limits)))
    client = cli.HostPullRequestClient(cast(HostRepository, repo))
    assert client.max_body_chars == declared


def test_host_pull_request_client_max_body_chars_reference_host() -> None:
    _, client, _ = _client()
    assert client.max_body_chars == client.repo.host.declaration.limits.max_change_request_body_chars


async def test_host_pull_request_client_find_and_open() -> None:
    fake, client, repo = _client()
    ref = await repo.ref()
    assert await client.find_pr("b") is None
    opened = await client.open_pr("b", "base", "T", "B")
    created = fake.change_requests[ref][0]
    assert opened == PullRequest(created.number, created.url)
    assert (created.head_reference, created.base_reference, created.title, created.body, created.is_draft) == (
        "b", "base", "T", "B", True
    )  # fmt: skip
    assert await client.find_pr("b") == opened
    fake.fail_next("ChangeRequests.create_draft", CodeHostError("exit 1: no auth"))
    with pytest.raises(CodeHostError, match="no auth"):
        await client.open_pr("c", "base", "T", "B")
    fake.fail_next("ChangeRequests.find_by_branch", CodeHostError("exit 1: no auth"))
    with pytest.raises(CodeHostError):
        await client.find_pr("b")


async def test_host_client_draft_pr_is_found_and_reported_open() -> None:
    fake, client, repo = _client()
    cr = fake.add_change_request(await repo.ref(), head_reference="b", is_draft=True, head_revision="abc")
    assert await client.find_pr("b") == PullRequest(cr.number, cr.url)
    assert await client.pr_state(str(cr.number)) == PrInfo(cr.number, "OPEN", "abc")


async def test_host_client_pr_state_by_number_or_branch_any_state() -> None:
    fake, client, repo = _client()
    ref = await repo.ref()
    fake.add_change_request(ref, head_reference="old", state=ChangeRequestState.CLOSED, head_revision="c1")
    merged = fake.add_change_request(ref, head_reference="b", state=ChangeRequestState.MERGED, head_revision="abc")
    assert await client.pr_state(str(merged.number)) == PrInfo(merged.number, "MERGED", "abc")
    assert await client.pr_state("b") == PrInfo(merged.number, "MERGED", "abc")  # a branch ref sees any state
    assert await client.pr_state("nobranch") is None  # an empty result is None, not an error
    with pytest.raises(CodeHostError):
        await client.pr_state("99")  # a missing number raises; cleanup keeps the branch with a note


async def test_host_client_without_change_requests_raises() -> None:
    _fake, client, _repo = _client(capabilities=frozenset(Capability) - {Capability.CHECKS, Capability.CHANGE_REQUESTS})
    for call in (client.find_pr("b"), client.open_pr("b", "m", "T", "B"), client.pr_state("b")):
        with pytest.raises(UnsupportedCapabilityError):
            await call


def _fake_host_services(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_fake: InMemoryCodeHost) -> cli.Services:
    monkeypatch.setenv("LINEAR_API_KEY", "k")
    env = make_env(tmp_path)
    monkeypatch.setattr(cli, "create_host", lambda _config, _repo_dir: (host_fake.code_host(), None))
    return cli.default_services(load_config(env.config))


def _github_config(tmp_path: Path) -> SisyphusConfig:
    env = make_env(tmp_path)
    text = env.config.read_text().replace(
        'kind = "linear"\nassignee = "me@x.io"\npick_state = "Todo"',
        'kind = "github"\nassignee = "me"\npick_label = "bot"',
    )
    env.config.write_text(text)
    return load_config(env.config)


def test_default_services_wires_the_created_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    services = _fake_host_services(tmp_path, monkeypatch, InMemoryCodeHost())
    assert isinstance(services.lookup, HostPullRequestLookup)
    assert isinstance(services.pr_client, cli.HostPullRequestClient)
    assert isinstance(services.label_remover, HostLabelRemover)
    assert services.repo_info is not None
    assert services.pr_state is not None


async def test_default_services_repo_info_and_pr_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = InMemoryCodeHost()
    fake.set_default_branch("trunk")
    services = _fake_host_services(tmp_path, monkeypatch, fake)
    assert services.repo_info is not None and services.pr_state is not None
    assert await services.repo_info() == "trunk"
    repo_ref = await fake.code_host().repository.current()
    cr = fake.add_change_request(repo_ref, head_reference="b", state=ChangeRequestState.MERGED)
    assert await services.pr_state(cr.number) == "MERGED"
    # Policy: a failing default-branch lookup degrades to None; a failing state lookup raises (status warns).
    fake.fail_always("Repository.default_branch", CodeHostError("boom"))
    assert await services.repo_info() is None
    fake.fail_always("ChangeRequests.state", CodeHostError("boom"))
    with pytest.raises(CodeHostError):
        await services.pr_state(cr.number)


def _no_host_config(tmp_path: Path, tracker: str = "linear") -> SisyphusConfig:
    env = make_env(tmp_path)
    text = env.config.read_text().replace("[project]\n", "[project]\ncode_host = false\n", 1)
    if tracker == "file":
        text = text.replace(
            'kind = "linear"\nassignee = "me@x.io"\npick_state = "Todo"', f'kind = "file"\ndir = "{tmp_path / "items"}"'
        )
    env.config.write_text(text)
    return load_config(env.config)


@pytest.mark.parametrize("tracker", ["linear", "file"])
def test_default_services_no_code_host_makes_no_host_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str
) -> None:
    monkeypatch.setenv("LINEAR_API_KEY", "k")
    cfg = _no_host_config(tmp_path, tracker)
    fake = InMemoryCodeHost()

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("code host touched")

    monkeypatch.setattr(cli, "create_host", boom)
    monkeypatch.setattr(cli, "HostRepository", boom)
    monkeypatch.setattr(cli, "default_subprocess_runner", boom)
    services = cli.default_services(cfg)
    assert services.lookup is None
    assert services.pr_client is None
    assert services.repo_info is None
    assert services.pr_state is None
    assert services.label_remover is None
    assert isinstance(services.tracker, cli.LinearTracker if tracker == "linear" else cli.FileTracker)
    assert _current_calls(fake) == []


async def test_resolve_options_no_code_host_uses_default_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LINEAR_API_KEY", "k")
    monkeypatch.setattr(cli, "create_host", lambda *_a, **_k: pytest.fail("code host touched"))
    cfg = _no_host_config(tmp_path)
    services = cli.default_services(cfg)
    options = await cli._resolve_options(cfg, services, None)
    assert options.base_branch == "main"
    assert options.default_branch is None


def _current_calls(fake: InMemoryCodeHost) -> list[Any]:
    return [call for call in fake.calls if "Repository.current" in str(call)]


def test_default_services_github_kind_needs_work_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _github_config(tmp_path)
    fake = InMemoryCodeHost(capabilities=frozenset(Capability) - {Capability.CHECKS, Capability.WORK_ITEMS})
    monkeypatch.setattr(cli, "create_host", lambda _config, _repo_dir: (fake.code_host(), None))
    with pytest.raises(ConfigurationError, match=r'kind = "github"'):
        cli.default_services(cfg)
    assert fake.calls == []  # stops before the first host call
    # With WorkItems the same config starts and uses the host tracker.
    ok = InMemoryCodeHost()
    monkeypatch.setattr(cli, "create_host", lambda _config, _repo_dir: (ok.code_host(), None))
    assert isinstance(cli.default_services(cfg).tracker, HostIssueTracker)


def test_default_services_default_tracker_needs_work_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _github_config(tmp_path)
    cfg = replace(cfg, source=replace(cfg.source, work_item=None))
    fake = InMemoryCodeHost(capabilities=frozenset(Capability) - {Capability.CHECKS, Capability.WORK_ITEMS})
    monkeypatch.setattr(cli, "create_host", lambda _config, _repo_dir: (fake.code_host(), None))
    with pytest.raises(ConfigurationError, match=r"WorkItems capability"):
        cli.default_services(cfg)
    assert fake.calls == []


def test_services_turns_configuration_error_into_config_error_exit(tmp_path: Path) -> None:
    def factory(_config: SisyphusConfig) -> cli.Services:
        raise ConfigurationError('[source.work_item] kind = "github" needs WorkItems')

    with pytest.raises(typer.Exit) as exc:
        cli._services(factory, _github_config(tmp_path))
    assert exc.value.exit_code == 1


def _no_remove_label_host() -> InMemoryCodeHost:
    base = InMemoryCodeHost().declaration
    return InMemoryCodeHost(declaration=replace(base, unsupported_operations=frozenset({"WorkItems.remove_label"})))


def _github_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_fake: InMemoryCodeHost, key: str | None
) -> cli.Services:
    cfg = _github_config(tmp_path)
    flag = None if key is None else key == "true"
    assert cfg.source.work_item is not None
    cfg = replace(
        cfg, source=replace(cfg.source, work_item=replace(cfg.source.work_item, remove_label_when_settled=flag))
    )
    monkeypatch.setattr(cli, "create_host", lambda _config, _repo_dir: (host_fake.code_host(), None))
    return cli.default_services(cfg)


@pytest.mark.parametrize(
    ("key", "capable", "removes", "warns"),
    [
        (None, True, True, False),
        (None, False, False, False),
        ("false", True, False, False),  # off through the gate; the remover itself stays wired
        ("false", False, False, False),
        ("true", True, True, False),
        ("true", False, False, True),
    ],
)
def test_default_services_label_remover_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    key: str | None,
    capable: bool,
    removes: bool,
    warns: bool,
) -> None:
    fake = InMemoryCodeHost() if capable else _no_remove_label_host()
    services = _github_services(tmp_path, monkeypatch, fake, key)
    err = capsys.readouterr().err
    if capable:
        assert isinstance(services.label_remover, HostLabelRemover)
    else:
        assert services.label_remover is None
    assert (services.label_remover is not None and key != "false") is removes
    if warns:
        assert err.count("warning:") == 1
        assert "remove_label_when_settled" in err and "cannot remove a label" in err
    else:
        assert err == ""


def test_default_services_non_github_kinds_keep_the_remover_without_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    services = _fake_host_services(tmp_path, monkeypatch, _no_remove_label_host())  # linear source
    assert isinstance(services.label_remover, HostLabelRemover)
    assert capsys.readouterr().err == ""


def test_default_services_file_kind_builds_file_tracker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    env = make_env(tmp_path)
    text = env.config.read_text().replace(
        'kind = "linear"\nassignee = "me@x.io"\npick_state = "Todo"', f'kind = "file"\ndir = "{tmp_path / "inbox"}"'
    )
    env.config.write_text(text)
    monkeypatch.setattr(cli, "create_host", lambda _config, _repo_dir: (InMemoryCodeHost().code_host(), None))
    services = cli.default_services(load_config(env.config))
    assert isinstance(services.tracker, cli.FileTracker)


FORBIDDEN_IMPORTS = ("dotharness.pr_review", "dotharness.vibe_heal", "dotharness.spec_prism_flow")


def _forbidden_imports(source: str) -> list[str]:
    names: list[str] = []
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, ast.Import):
            names += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
            names += [n.module, *(f"{n.module}.{a.name}" for a in n.names)]
    return [n for n in names if any(n == p or n.startswith(p + ".") for p in FORBIDDEN_IMPORTS)]


@pytest.mark.parametrize("path", sorted(Path(cli.__file__).parent.glob("*.py")), ids=lambda p: p.name)
def test_no_pr_review_vibe_heal_or_spec_prism_flow_import(path: Path) -> None:
    assert _forbidden_imports(path.read_text()) == []


@pytest.mark.parametrize(
    "snippet",
    [
        "import dotharness.pr_review",
        "from dotharness.spec_prism_flow import config",
        "from dotharness import vibe_heal",
    ],
)
def test_import_guard_detects_forbidden_import(snippet: str) -> None:
    assert _forbidden_imports(snippet)


def test_default_path_without_linear_key_is_a_config_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    env = make_env(tmp_path)
    result = CliRunner().invoke(app, ["run", "--config", str(env.config)])
    assert result.exit_code == 1
    assert "LINEAR_API_KEY" in result.stderr


async def test_agent_runner_timeout(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def hung(*_a: Any, **kw: Any) -> RunResult:
        seen.update(kw)
        return _result(124, timed_out=True)

    with pytest.raises(AgentError, match="timed out after 2 minutes"):
        await make_agent_runner("claude", tmp_path, hung, timeout_minutes=2)("x")
    assert seen["timeout"] == 120


# --------------------------------------------------------------------- archive


def _archive_records(ws: Path) -> None:
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    ab = RunRecord.open(ws, "AB-1")
    ab.mark_stage("build")
    write_stop_record(
        ab.path,
        build_abandoned_record(
            "AB-1", stage="build", stage_status="in_progress", prior_label="l", reenable_command="r"
        ),
    )
    RunRecord.open(ws, "RUN-1").mark_stage("build", "in_progress")
    cp = RunRecord.open(ws, "CP-1")
    cp.mark_stage(OPEN_PR_STAGE, "complete")
    cp.set_checkpoint("C1")
    err = RunRecord.open(ws, "ERR-1")
    err.mark_stage(OPEN_PR_STAGE, "complete")
    write_stop_record(
        err.path,
        build_stop_record(
            "ERR-1", checkpoint=None, stage=OPEN_PR_STAGE, stage_status="complete", detail="x", resume_command="r"
        ),
    )
    gf = RunRecord.open(ws, "GF-1")
    gf.mark_stage(OPEN_PR_STAGE, "complete")
    gf.retries[GATE_FAILED_KEY] = 1
    gf.save()


def _ws_files(ws: Path) -> set[str]:
    return {p.name for p in ws.iterdir()}


def test_archive_moves_only_settled_items(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    ws = tmp_path / "ws"
    _archive_records(ws)
    result = env.invoke("archive", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    arch = ws / "archive"
    assert sorted(result.stdout.splitlines()) == sorted([
        f"AB-1 -> {arch}",
        f"FIN-1 -> {arch}",
        f"GF-1 -> {arch}",
        "archived 3 item(s)",
    ])
    for ref in ("AB-1", "FIN-1", "GF-1"):
        assert not record_path(ws, ref).exists()
        assert (arch / record_path(ws, ref).name).exists()
    for ref in ("RUN-1", "CP-1", "ERR-1"):
        assert record_path(ws, ref).exists()
        assert not (arch / record_path(ws, ref).name).exists()


def test_archive_empty_run_is_quiet(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    RunRecord.open(tmp_path / "ws", "RUN-1").mark_stage("build", "in_progress")
    result = env.invoke("archive", "--config", str(env.config))
    assert (result.exit_code, result.output) == (0, "")
    assert not (tmp_path / "ws" / "archive").exists()


def test_archive_second_run_is_quiet(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    RunRecord.open(tmp_path / "ws", "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    assert env.invoke("archive", "--config", str(env.config)).exit_code == 0
    result = env.invoke("archive", "--config", str(env.config))
    assert (result.exit_code, result.output) == (0, "")


def test_archive_collision_refuses_item_others_continue(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    ws = tmp_path / "ws"
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    RunRecord.open(ws, "FIN-2").mark_stage(OPEN_PR_STAGE, "complete")
    name = record_path(ws, "FIN-1").name
    (ws / "archive").mkdir()
    (ws / "archive" / name).write_text("existing")
    result = env.invoke("archive", "--config", str(env.config))
    assert result.exit_code == 1
    assert f"FIN-1: not archived: {name} already exists in" in result.stderr
    assert result.stdout.splitlines() == [f"FIN-2 -> {ws / 'archive'}", "archived 1 item(s)"]
    assert record_path(ws, "FIN-1").exists()
    assert (ws / "archive" / name).read_text() == "existing"
    assert not record_path(ws, "FIN-2").exists()


def test_archive_oserror_per_item_continues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)
    ws = tmp_path / "ws"
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    RunRecord.open(ws, "FIN-2").mark_stage(OPEN_PR_STAGE, "complete")
    real = cli.archive_item

    def flaky(config: Any, rec: Any, archive_dir: Path) -> Any:
        if rec.item == "FIN-1":
            raise PermissionError("denied")
        return real(config, rec, archive_dir)

    monkeypatch.setattr(cli, "archive_item", flaky)
    result = env.invoke("archive", "--config", str(env.config))
    assert result.exit_code == 1
    assert "FIN-1: not archived: denied" in result.stderr
    assert "FIN-2 ->" in result.stdout
    assert record_path(ws, "FIN-1").exists()


def test_archive_lock_held_exits_zero_and_moves_nothing(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    ws = tmp_path / "ws"
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    with clone_lock(tmp_path / "repo", tmp_path / "locks"):
        result = env.invoke("archive", "--config", str(env.config))
    assert (result.exit_code, result.output) == (0, "")
    assert record_path(ws, "FIN-1").exists()


def test_archive_makes_no_pr_lookup(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    RunRecord.open(tmp_path / "ws", "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")

    async def boom(_n: int) -> str:
        raise AssertionError("gh called")

    env.services.pr_state = boom  # type: ignore[assignment]
    assert env.invoke("archive", "--config", str(env.config)).exit_code == 0


@pytest.mark.parametrize("archive_dir", ["{ws}", "{root}", "."])
def test_archive_dir_equal_or_containing_workspace_fails(tmp_path: Path, archive_dir: str) -> None:
    ws = tmp_path / "ws"
    value = archive_dir.format(ws=ws, root=tmp_path)
    env = make_env(tmp_path, extra=f'\n[archive]\ndir = "{value}"\n')
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    result = env.invoke("archive", "--config", str(env.config))
    assert result.exit_code == 1
    assert "config error" in result.stderr
    assert record_path(ws, "FIN-1").exists()


def test_archive_custom_absolute_dir(tmp_path: Path) -> None:
    dest = tmp_path / "elsewhere"
    env = make_env(tmp_path, extra=f'\n[archive]\ndir = "{dest}"\n')
    ws = tmp_path / "ws"
    RunRecord.open(ws, "FIN-1").mark_stage(OPEN_PR_STAGE, "complete")
    result = env.invoke("archive", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert (dest / record_path(ws, "FIN-1").name).exists()


def test_archive_requires_workspace_dir(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.config.write_text(env.config.read_text().replace(f'workspace_dir = "{tmp_path / "ws"}"\n', ""))
    result = env.invoke("archive", "--config", str(env.config))
    assert result.exit_code == 1
    assert "workspace_dir is required" in result.stderr


def test_run_passes_resolved_archive_dir_to_pick(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    seen: dict[str, Any] = {}
    real_pick = cli.pick_items

    def pick(*a: Any, **k: Any) -> Any:
        seen.update(k)
        return real_pick(*a, **k)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "pick_items", pick)
        result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 0, result.output
    assert seen["archive_dir"] == tmp_path / "ws" / "archive"


def test_run_does_not_repick_archived_item(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    ws = tmp_path / "ws"
    RunRecord.open(ws, "ENG-1").mark_stage(OPEN_PR_STAGE, "complete")
    assert env.invoke("archive", "--config", str(env.config)).exit_code == 0
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 0, result.output
    assert fake_run_item["calls"] == []


def test_no_args_prints_help() -> None:
    result = CliRunner().invoke(app, [])
    assert "Usage" in result.output
    assert "status" in result.output


def test_missing_config_option_exits_2() -> None:
    assert CliRunner().invoke(app, ["run"]).exit_code == 2
    assert CliRunner().invoke(app, ["status"]).exit_code == 2


def test_config_directory_rejected_exits_2(tmp_path: Path) -> None:
    assert CliRunner().invoke(app, ["run", "--config", str(tmp_path)]).exit_code == 2


def test_dotharness_cli_exposes_sisyphus() -> None:
    from dotharness import cli as top

    assert top.sisyphus is app


def test_status_unknown_ref_exact_stderr(tmp_path: Path) -> None:
    env = _status_workspace(tmp_path)
    result = env.invoke("status", "NOPE-1", "--config", str(env.config))
    assert result.exit_code == 1
    assert result.stderr == "Error: no run record for NOPE-1\n"
    assert result.stdout == ""


def test_missing_config_exact_stderr_prefix(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["run", "--config", str(tmp_path / "missing.toml")])
    assert result.exit_code == 1
    assert result.stderr.startswith("Error: config error: ")
    assert result.stderr.count("Error:") == 1


@pytest.mark.parametrize(
    ("flag", "config_base", "default", "base", "source"),
    [
        ("rel", "cfg", "trunk", "rel", cli.BASE_SOURCE_FLAG),
        (None, "cfg", "trunk", "cfg", cli.BASE_SOURCE_CONFIG),
        (None, None, "trunk", "trunk", cli.BASE_SOURCE_HOST),
        (None, None, None, "main", cli.BASE_SOURCE_FALLBACK),
        (None, None, "main", "main", cli.BASE_SOURCE_HOST),
    ],
)
async def test_resolve_options_base_chain(
    tmp_path: Path, flag: str | None, config_base: str | None, default: str | None, base: str, source: str
) -> None:
    calls: list[int] = []

    async def repo_info() -> str | None:
        calls.append(1)
        return default

    env = make_env(tmp_path, [])
    cfg = load_config(env.config)
    cfg = replace(cfg, project=replace(cfg.project, base_branch=config_base))
    options = await cli._resolve_options(cfg, replace(env.services, repo_info=repo_info), flag, env.config)
    assert (options.base_branch, options.base_source, options.default_branch) == (base, source, default)
    assert len(calls) == 1  # one default-branch read per run
    assert options.resume_command is not None
    assert f"--base {base}" in options.resume_command


async def test_resolve_options_host_error_degrades_to_main(tmp_path: Path) -> None:
    env = make_env(tmp_path, [])
    cfg = load_config(env.config)

    # Services.repo_info (built by the CLI) turns CodeHostError into None; the chain then reaches the fallback
    async def repo_info() -> str | None:
        return None

    options = await cli._resolve_options(cfg, replace(env.services, repo_info=repo_info), None)
    assert (options.base_branch, options.base_source) == ("main", cli.BASE_SOURCE_FALLBACK)


async def test_resolve_options_no_repo_info_uses_fallback(tmp_path: Path) -> None:
    env = make_env(tmp_path, [])
    cfg = load_config(env.config)
    options = await cli._resolve_options(cfg, replace(env.services, repo_info=None), None)
    assert (options.base_branch, options.default_branch) == ("main", None)


def test_resume_template_embeds_host_default_base() -> None:
    assert "--base develop" in cli._resume_template("/x/.sisyphus.toml", "develop")


@pytest.mark.parametrize("command", ["run", "resume"])
def test_base_help_states_the_chain(command: str) -> None:
    out = " ".join(CliRunner().invoke(app, [command, "--help"]).output.split())
    assert "[project].base_branch" in out
    assert "repository default branch" in out
    assert "'main'" in out


def test_raw_flag_in_run_and_resume_help() -> None:
    for command in ("run", "resume"):
        result = CliRunner().invoke(app, [command, "--help"])
        assert result.exit_code == 0
        assert "--raw" in result.output


@pytest.mark.parametrize(
    ("switch", "raw", "expected"),
    [(True, False, True), (True, True, False), (False, False, False), (False, True, False)],
)
def test_present_enabled_combines_switch_and_raw(switch: bool, raw: bool, expected: bool) -> None:
    from dotharness.sisyphus.config import PresentationConfig, ProjectConfig, SisyphusConfig

    config = SisyphusConfig(project=ProjectConfig(), presentation=PresentationConfig(present_stops=switch))
    assert cli.present_enabled(config, raw) is expected


@pytest.mark.parametrize(
    ("extra", "args", "expected"),
    [
        ("", (), True),
        ("", ("--raw",), False),
        ("[presentation]\npresent_stops = false\n", (), False),
        ("[presentation]\npresent_stops = false\n", ("--raw",), False),
    ],
)
def test_run_and_resume_set_present_on_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str, args: tuple[str, ...], expected: bool
) -> None:
    seen: list[bool] = []

    async def fake_run_phase(picked: Any, config: Any, services: Any, base: Any, state: Any, config_path: Any) -> None:
        seen.append(state.present)

    async def fake_pick(config: Any, services: Any, state: Any) -> list[Any]:
        return []

    monkeypatch.setattr(cli, "_run_phase", fake_run_phase)
    monkeypatch.setattr(cli, "_pick_phase", fake_pick)
    monkeypatch.setattr(cli, "_prepare_resume", lambda *a, **k: None)
    env = make_env(tmp_path, extra=extra)
    assert env.invoke("run", "--config", str(env.config), *args).exit_code == 0
    assert env.invoke("resume", "#1", "--config", str(env.config), *args).exit_code == 0
    assert seen == [expected, expected]


# ------------------------------------------------------ parked record in the run digest


def test_run_digest_lists_a_parked_record_once_without_empty_brackets(
    tmp_path: Path, fake_run_item: dict[str, Any]
) -> None:
    env = make_env(tmp_path)
    RunRecord.open(tmp_path / "ws", "PARK-1").mark_stage("intake", "complete")
    result = env.invoke("run", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert fake_run_item["calls"] == []
    assert "digest:" in result.output
    digest = env.digest
    needs = digest.split("## Needs you", 1)[1].split("\n## ", 1)[0]
    resume = f"sisyphus resume PARK-1 --config {shlex.quote(str(env.config.resolve()))}"
    assert needs.count(": Waiting to be continued") == 1
    assert f"PARK-1: Waiting to be continued after a clean intake. Resume: `{resume}`" in needs
    assert "[]" not in digest
    assert is_parked(RunRecord.open(tmp_path / "ws", "PARK-1"), None)


def test_run_digest_has_no_parked_line_without_a_parked_record(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    rec = RunRecord.open(tmp_path / "ws", "DONE-1")
    rec.mark_stage("intake", "complete")
    rec.mark_stage("plan", "complete")
    assert env.invoke("run", "--config", str(env.config)).exit_code == 0
    assert "Waiting to be continued" not in env.digest
    assert "DONE-1" not in env.digest.split("## Needs you", 1)[1].split("\n## ", 1)[0]


@pytest.mark.parametrize(
    ("kind", "expected"), [(None, True), ("host", True), ("github", True), ("linear", False), ("file", False)]
)
def test_uses_host_items_predicate(kind: str | None, expected: bool) -> None:
    work_item = None if kind is None else WorkItemSource(kind=kind)
    assert cli._uses_host_items(work_item) is expected


@pytest.mark.parametrize("kind", ["host", "github"])
def test_default_services_stop_message_names_written_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    env = make_env(tmp_path)
    env.config.write_text(
        env.config.read_text().replace(
            'kind = "linear"\nassignee = "me@x.io"\npick_state = "Todo"', f'kind = "{kind}"\nassignee = "me"'
        )
    )
    cfg = load_config(env.config)
    fake = InMemoryCodeHost(capabilities=frozenset(Capability) - {Capability.CHECKS, Capability.WORK_ITEMS})
    monkeypatch.setattr(cli, "create_host", lambda _config, _repo_dir: (fake.code_host(), None))
    with pytest.raises(ConfigurationError, match=f'kind = "{kind}"'):
        cli.default_services(cfg)
    assert fake.calls == []


def test_status_help_is_host_neutral() -> None:
    result = CliRunner().invoke(app, ["status", "--help"])
    assert result.exit_code == 0, result.output
    assert "GitHub" not in result.output
    assert re.search(r"\bgh\b", result.output) is None


# ------------------------------------------------- host ticket fetcher wiring


def _host_env(tmp_path: Path, fetch_ticket: Any = None) -> Env:
    """An env whose config is host-backed (kind = "github") with services carrying ``fetch_ticket``."""
    env = make_env(tmp_path)
    text = env.config.read_text().replace(
        'kind = "linear"\nassignee = "me@x.io"\npick_state = "Todo"',
        'kind = "github"\nassignee = "me"\npick_label = "bot"',
    )
    env.config.write_text(text)
    env.services.fetch_ticket = fetch_ticket
    return env


def _host_fetcher(host: InMemoryCodeHost) -> Any:
    ch = host.code_host()
    return make_ticket_fetcher(HostRepository(ch), ch.work_items, ch.discussion)


def _seeded_host() -> InMemoryCodeHost:
    host = InMemoryCodeHost()
    repo = asyncio.run(host.code_host().repository.current())
    host.add_work_item(repo, title="Fix it", body="Body", number=147)
    return host


def _writes_brief(prompts: list[str]) -> Any:
    async def agent(prompt: str) -> None:
        prompts.append(prompt)
        match = re.search(r"Save the brief file to (\S+)\.", prompt)
        assert match
        brief = Path(match.group(1))
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("# Brief\n\n## Open decisions log\n\nNone\n\n## Next step\n\nGo.\n")

    return agent


def test_default_services_fetch_ticket_set_only_for_host_backed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = InMemoryCodeHost()
    monkeypatch.setattr(cli, "create_host", lambda _config, _repo_dir: (host.code_host(), None))
    (tmp_path / "gh").mkdir()
    (tmp_path / "lin").mkdir()
    (tmp_path / "file").mkdir()
    assert cli.default_services(_github_config(tmp_path / "gh")).fetch_ticket is not None
    monkeypatch.setenv("LINEAR_API_KEY", "k")
    linear = make_env(tmp_path / "lin")
    assert cli.default_services(load_config(linear.config)).fetch_ticket is None
    file_cfg = make_env(tmp_path / "file")
    file_cfg.config.write_text(
        file_cfg.config.read_text().replace(
            'kind = "linear"\nassignee = "me@x.io"\npick_state = "Todo"', 'kind = "file"\ndir = "items"'
        )
    )
    cfg = load_config(file_cfg.config)
    assert cfg.source.work_item is not None
    assert cfg.source.work_item.kind == "file"
    assert cli.default_services(cfg).fetch_ticket is None


def test_intake_passes_fetch_ticket_to_run_intake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetcher(_ref: str) -> str:
        return "text"

    env = _host_env(tmp_path, fetcher)
    seen: dict[str, Any] = {}

    async def fake_intake(item, config, runner, record=None, **kw):
        seen.update(item=item, **kw)
        return IntakeResult(tmp_path / "b.md", True, ())

    monkeypatch.setattr(cli, "run_intake", fake_intake)
    result = env.invoke("intake", "147", "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert seen["fetch_ticket"] is fetcher
    assert seen["item"] == "#147"


def test_run_one_passes_fetch_ticket_to_run_item(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    async def fetcher(_ref: str) -> str:
        return "text"

    env = _host_env(tmp_path, fetcher)
    RunRecord.open(tmp_path / "ws", "#147").mark_stage("intake", "complete")
    result = env.invoke("resume", "147", "--config", str(env.config), "--base", "main")
    assert result.exit_code == 0, result.output
    ((_item, _options, kwargs),) = fake_run_item["calls"]
    assert kwargs["fetch_ticket"] is fetcher


def test_run_passes_fetch_ticket_to_run_item(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    async def fetcher(_ref: str) -> str:
        return "text"

    env = make_env(tmp_path, ["ENG-1"])
    env.services.fetch_ticket = fetcher
    assert env.invoke("run", "--config", str(env.config), "--base", "main").exit_code == 0
    assert fake_run_item["calls"][0][2]["fetch_ticket"] is fetcher


@pytest.mark.parametrize("spelling", ["147", "#147", "#0147"])
def test_intake_ref_spellings_share_record_brief_and_ticket(tmp_path: Path, spelling: str) -> None:
    prompts: list[str] = []
    env = _host_env(tmp_path, _host_fetcher(_seeded_host()))
    env.services.agent_runner = _writes_brief(prompts)
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True)  # noqa: S607
    result = env.invoke("intake", spelling, "--config", str(env.config))
    assert result.exit_code == 0, result.output
    ws = tmp_path / "ws"
    cfg = load_config(env.config)
    assert record_path(ws, "#147").exists()
    assert RunRecord.open(ws, "#147").item == "#147"
    assert host_ticket_path(cfg, "#147").read_text().startswith("---\nnumber: 147\n")
    assert sorted(p.name for p in (ws / "tickets").iterdir()) == [host_ticket_path(cfg, "#147").name]
    assert [p.name for p in ws.glob("*.md")] == [f"{encode_item('#147')}.md"]


@pytest.mark.parametrize("spelling", ["147", "#147", "#0147"])
def test_resume_ref_spellings_run_the_canonical_item(
    tmp_path: Path, fake_run_item: dict[str, Any], spelling: str
) -> None:
    env = _host_env(tmp_path)
    RunRecord.open(tmp_path / "ws", "#147").mark_stage("intake", "complete")
    result = env.invoke("resume", spelling, "--config", str(env.config), "--base", "main")
    assert result.exit_code == 0, result.output
    assert items(fake_run_item) == ["#147"]


@pytest.mark.parametrize("spelling", ["147", "#147", "#0147"])
def test_abandon_ref_spellings_hit_the_canonical_record(tmp_path: Path, spelling: str) -> None:
    env = _host_env(tmp_path)
    ws = tmp_path / "ws"
    RunRecord.open(ws, "#147").mark_stage("intake", "complete")
    result = env.invoke("abandon", spelling, "--config", str(env.config))
    assert result.exit_code == 0, result.output
    assert "no run record" not in result.output
    assert is_abandoned(read_stop_record(record_path(ws, "#147")))
    canonical = record_path(ws, "#147").name
    assert sorted(p.name for p in ws.iterdir()) == [canonical, f"{canonical}.stopped.json"]
    assert not any("0147" in p.name for p in ws.rglob("*"))


def test_linear_ref_passes_through_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)
    seen: dict[str, Any] = {}

    async def fake_intake(item, config, runner, record=None, **kw):
        seen.update(item=item, record=record, fetch_ticket=kw.get("fetch_ticket", "missing"))
        return IntakeResult(tmp_path / "b.md", True, ())

    monkeypatch.setattr(cli, "run_intake", fake_intake)
    assert env.invoke("intake", "ENG-0147", "--config", str(env.config)).exit_code == 0
    assert seen["item"] == "ENG-0147"
    assert seen["record"].item == "ENG-0147"
    assert seen["fetch_ticket"] is None


def test_host_intake_without_fetcher_fails(tmp_path: Path) -> None:
    env = _host_env(tmp_path, None)
    result = env.invoke("intake", "147", "--config", str(env.config))
    assert result.exit_code == 1
    assert "needs a ticket fetcher" in result.output


@pytest.mark.parametrize("ref", ["0", "#0"])
@pytest.mark.parametrize("command", ["intake", "resume"])
def test_zero_host_ref_fails_cleanly(tmp_path: Path, command: str, ref: str) -> None:
    env = _host_env(tmp_path, None)
    result = env.invoke(command, ref, "--config", str(env.config))
    assert result.exit_code == 1
    assert "invalid work item reference" in result.output


def test_invalid_host_ref_fails_cleanly(tmp_path: Path) -> None:
    env = _host_env(tmp_path, None)
    result = env.invoke("intake", "ENG-1", "--config", str(env.config))
    assert result.exit_code == 1
    assert "invalid work item reference" in result.output


# ------------------------------------------------------------ target_language wiring


def _lang_config(language: str | None) -> SisyphusConfig:
    from dotharness.sisyphus.config import AgentConfig

    agent = AgentConfig(backend="claude")
    if language is None:
        return SisyphusConfig(project=ProjectConfig(), agent=agent)
    return SisyphusConfig(project=ProjectConfig(), agent=agent, target_language=language)


@pytest.mark.parametrize(("language", "expected"), [(None, "en"), ("en", "en"), ("es", "es")])
def test_make_runner_and_factory_forward_target_language(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, language: str | None, expected: str
) -> None:
    seen: list[dict[str, Any]] = []

    def fake_make(backend: str, cwd: Path, **kw: Any) -> Any:
        seen.append(kw)
        return lambda prompt: None

    monkeypatch.setattr(cli, "make_agent_runner", fake_make)
    config = _lang_config(language)
    cli._make_runner(config, tmp_path)
    cli._make_runner_factory(config, tmp_path)("plan")
    assert [kw["target_language"] for kw in seen] == [expected, expected]


def test_make_runner_factory_without_backend_still_errors(tmp_path: Path) -> None:
    config = SisyphusConfig(project=ProjectConfig(), target_language="es")
    runner = cli._make_runner_factory(config, tmp_path)("plan")
    with pytest.raises(ConfigError, match="backend is not set"):
        asyncio.run(cast(Any, runner("x")))


# ----------------------------------------------------------------------- doctor


@pytest.fixture
def doctor_registry(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Empty registry; returns the list of contexts seen by the fake registered checks."""
    monkeypatch.setattr(doctor, "_REGISTRY", [])
    return []


def _register(seen: list[Any], *statuses: doctor.Status) -> None:
    for i, status in enumerate(statuses):

        def fn(ctx: doctor.CheckContext, i: int = i, status: doctor.Status = status) -> doctor.Check:
            seen.append(ctx)
            return doctor.Check("Repo files", f"c{i}", status, "d", "do x" if status == "fail" else "")

        doctor.register("Repo files", f"c{i}")(fn)


@pytest.mark.parametrize(
    ("statuses", "code"),
    [(("pass", "pass"), 0), (("pass", "warn"), 0), (("pass", "fail"), 1)],
)
def test_doctor_exit_codes(
    tmp_path: Path, doctor_registry: list[Any], statuses: tuple[doctor.Status, ...], code: int
) -> None:
    env = make_env(tmp_path)
    _register(doctor_registry, *statuses)
    result = env.invoke("doctor", "--config", str(env.config))
    assert result.exit_code == code, result.output
    assert len(doctor_registry) == len(statuses)
    assert result.output.splitlines()[-1].endswith("warnings")
    assert "Repo files/c0" in result.output


def test_doctor_config_error_is_single_fail_line(tmp_path: Path, doctor_registry: list[Any]) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[project]\nrepo_dir = 5\n")
    _register(doctor_registry, "pass")
    result = CliRunner().invoke(app, ["doctor", "--config", str(bad)], obj=lambda _c: pytest.fail("no services"))
    assert result.exit_code == 1
    assert result.output.startswith("FAIL Config/Config loads: ")
    assert "repo_dir" in result.output
    assert "passed" not in result.output
    assert doctor_registry == []


def test_doctor_refuses_while_lock_held(tmp_path: Path, doctor_registry: list[Any]) -> None:
    env = make_env(tmp_path)
    _register(doctor_registry, "pass")
    with clone_lock(tmp_path / "repo", tmp_path / "locks"):
        result = env.invoke("doctor", "--config", str(env.config))
    assert result.exit_code == 1
    assert "holds the clone lock" in result.output
    assert len(result.output.strip().splitlines()) == 1
    assert doctor_registry == []


def test_doctor_leaves_free_lock_free(tmp_path: Path, doctor_registry: list[Any]) -> None:
    env = make_env(tmp_path)
    _register(doctor_registry, "pass")
    assert env.invoke("doctor", "--config", str(env.config)).exit_code == 0
    assert len(doctor_registry) == 1
    with clone_lock(tmp_path / "repo", tmp_path / "locks"):
        pass  # acquiring without error proves doctor released the lock


def test_doctor_passes_base_and_services_to_checks(tmp_path: Path, doctor_registry: list[Any]) -> None:
    env = make_env(tmp_path)
    _register(doctor_registry, "pass")
    assert env.invoke("doctor", "--config", str(env.config), "--base", " odd/Base ").exit_code == 0
    (ctx,) = doctor_registry
    assert ctx.base == " odd/Base "
    assert ctx.services is env.services
    assert ctx.config_path == env.config
    assert env.invoke("doctor", "--config", str(env.config)).exit_code == 0
    assert doctor_registry[-1].base is None


def test_doctor_requires_config() -> None:
    assert CliRunner().invoke(app, ["doctor"]).exit_code == 2


def test_run_and_intake_never_call_doctor_runner(
    tmp_path: Path, fake_run_item: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> list[doctor.Check]:
        raise AssertionError("doctor runner called")

    monkeypatch.setattr(doctor, "run_checks", boom)
    env = make_env(tmp_path)
    assert env.invoke("run", "--config", str(env.config)).exit_code == 0
    env.invoke("intake", "ENG-1", "--config", str(env.config))


def test_doctor_default_services_build_no_host_and_use_doctor_host(
    tmp_path: Path, doctor_registry: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an injected factory doctor must not build the host at startup: a bad token_cmd is a check result."""
    env = make_env(tmp_path)
    monkeypatch.setattr(cli, "create_host", lambda *_a, **_k: pytest.fail("create_host called at startup"))
    _register(doctor_registry, "pass")
    result = CliRunner().invoke(app, ["doctor", "--config", str(env.config)])
    assert result.exit_code == 0
    (ctx,) = doctor_registry
    assert ctx.services.host_factory is cli.doctor_host


def test_doctor_host_applies_work_items_gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from dotharness.code_host import ConfigurationError
    from dotharness.sisyphus.config import ProjectConfig, SisyphusConfig

    config = SisyphusConfig(project=ProjectConfig(repo_dir=str(tmp_path)))
    host = SimpleNamespace(declaration=SimpleNamespace(capabilities=frozenset()))
    monkeypatch.setattr(cli, "create_host", lambda *_a: (host, None))
    with pytest.raises(ConfigurationError, match="WorkItems"):
        cli.doctor_host(config, tmp_path)
    monkeypatch.setattr(cli, "_require_work_items", lambda *_a: None)
    assert cli.doctor_host(config, tmp_path) is host


def test_doctor_reports_bad_token_cmd_as_fail_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end: the real doctor group, a host factory that fails like create_host, one token_cmd run."""
    monkeypatch.setattr(doctor, "_REGISTRY", [e for e in doctor._REGISTRY if e[0] == "Git and code host"])
    env = make_env(tmp_path)
    calls: list[int] = []

    def factory(*_a: object) -> Any:
        calls.append(1)
        raise ConfigError("[source.host] token_cmd failed (exit 3) or printed no token")

    env.services.host_factory = factory
    result = env.invoke("doctor", "--config", str(env.config))
    assert result.exit_code == 1
    assert "FAIL" in result.output
    assert "token_cmd failed (exit 3)" in result.output
    assert calls == [1]


# ------------------------------------------------- doctor hint on subprocess failure

SECRET_STDERR = "fatal: SECRET-STDERR-TEXT ghp_tokentoken"  # noqa: S105


def _hint_lines(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if line.startswith("hint:")]


def _expected_hint(config: Path) -> str:
    return f"hint: run 'sisyphus doctor --config {config}' to check your setup"


@pytest.mark.parametrize("status", [128, 127, 124])
def test_run_subprocess_failure_prints_doctor_hint(tmp_path: Path, fake_run_item: dict[str, Any], status: int) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    fake_run_item["raise"]["ENG-1"] = GitCommandFailed(f"git fetch origin failed (exit {status}): {SECRET_STDERR}")
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    lines = result.stderr.splitlines()
    error_at = next(i for i, line in enumerate(lines) if line.startswith("Error: git fetch origin failed"))
    assert lines[error_at + 1] == _expected_hint(env.config)  # right after the unchanged error line
    assert _hint_lines(result.stderr) == [_expected_hint(env.config)]  # printed once


def test_hint_has_no_argv_stderr_status_or_token(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    fake_run_item["raise"]["ENG-1"] = GitCommandFailed(f"git push origin failed (exit 128): {SECRET_STDERR}")
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    (hint,) = _hint_lines(result.stderr)
    assert hint == _expected_hint(env.config)
    for leaked in ("SECRET", "ghp_", "push", "128", "exit", "fatal"):
        assert leaked not in hint


def test_run_agent_error_prints_doctor_hint(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    fake_run_item["raise"]["ENG-1"] = AgentError("the claude backend exited with status 3")
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    assert _hint_lines(result.stderr) == [_expected_hint(env.config)]


def test_run_non_subprocess_error_prints_no_hint(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    fake_run_item["raise"]["ENG-1"] = RuntimeError("agent exploded")
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    assert "hint:" not in result.output


def test_config_error_prints_no_hint(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[nope]\n")
    for args in (["run", "--config", str(bad)], ["intake", "ENG-1", "--config", str(bad)]):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1
        assert "hint:" not in result.output


def test_lock_held_and_missing_backend_print_no_hint(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"], agent=False)
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 1
    assert "hint:" not in result.output
    with clone_lock(tmp_path / "repo", tmp_path / "locks"):
        held = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert (held.exit_code, held.output) == (0, "")


def test_checkpoint_stop_prints_no_hint(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    fake_run_item["checkpoint"]["ENG-1"] = Checkpoint.C8
    result = env.invoke("run", "--config", str(env.config), "--base", "b")
    assert result.exit_code == 0
    assert "hint:" not in result.output


def test_run_raw_subprocess_failure_still_prints_hint(tmp_path: Path, fake_run_item: dict[str, Any]) -> None:
    env = make_env(tmp_path, ["ENG-1"])
    fake_run_item["raise"]["ENG-1"] = GitCommandFailed("git fetch failed (exit 128): boom")
    result = env.invoke("run", "--config", str(env.config), "--base", "b", "--raw")
    assert _hint_lines(result.stderr)  # run hints, even with --raw (the error line is not presentation)


@pytest.mark.parametrize("status", [128, 127, 124])
def test_intake_git_failure_prints_doctor_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    env = make_env(tmp_path)

    def fake_subprocess_run(argv: Any, **_k: Any) -> Any:
        return SimpleNamespace(returncode=status, stdout=b"", stderr=SECRET_STDERR.encode())

    monkeypatch.setattr(intake_io_module.subprocess, "run", fake_subprocess_run)

    def failing_intake(*_a: Any, **_k: Any) -> Any:
        intake_io_module._git(tmp_path / "repo", "status")
        raise AssertionError("unreachable")

    monkeypatch.setattr(cli, "run_intake", failing_intake)
    result = env.invoke("intake", "ENG-9", "--config", str(env.config))
    assert result.exit_code == 1
    assert f"exit status {status}" in result.stderr
    assert _hint_lines(result.stderr) == [_expected_hint(env.config)]
    assert "SECRET" not in _hint_lines(result.stderr)[0]


def test_intake_git_not_installed_prints_doctor_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)

    def missing_git(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr(intake_io_module.subprocess, "run", missing_git)

    def failing_intake(*_a: Any, **_k: Any) -> Any:
        intake_io_module._git(tmp_path / "repo", "status")

    monkeypatch.setattr(cli, "run_intake", failing_intake)
    result = env.invoke("intake", "ENG-9", "--config", str(env.config))
    assert result.exit_code == 1
    assert _hint_lines(result.stderr) == [_expected_hint(env.config)]


def test_intake_non_subprocess_error_prints_no_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)

    def failing_intake(*_a: Any, **_k: Any) -> Any:
        raise intake_module.IntakeError("the agent did not write the brief")

    monkeypatch.setattr(cli, "run_intake", failing_intake)
    result = env.invoke("intake", "ENG-9", "--config", str(env.config))
    assert result.exit_code == 1
    assert "did not write the brief" in result.stderr
    assert "hint:" not in result.output


def test_intake_lock_held_prints_no_hint(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    with clone_lock(tmp_path / "repo", tmp_path / "locks"):
        held = env.invoke("intake", "ENG-9", "--config", str(env.config))
    assert (held.exit_code, held.output) == (0, "")


def _bare_orchestrator(results: list[CommandResult]) -> _Run:
    orch = object.__new__(_Run)
    queue = list(results)

    async def sh(_argv: Sequence[str], _cwd: Path | None) -> CommandResult:
        await asyncio.sleep(0)  # the orchestrator awaits `sh`, so yield to the loop like a real subprocess call
        return queue.pop(0)

    orch.sh = sh
    orch.repo = Path("/nowhere")
    return orch


@pytest.mark.parametrize("status", [128, 127, 124])
async def test_orchestrator_git_failure_is_marked_command_failed(status: int) -> None:
    orch = _bare_orchestrator([CommandResult(status, "", SECRET_STDERR)])
    with pytest.raises(CommandFailed) as raised:
        await orch.git("status")
    assert isinstance(raised.value, GitCommandFailed)
    assert str(raised.value).startswith(f"git status failed (exit {status}): ")


async def test_orchestrator_handled_ls_remote_exit_2_is_silent() -> None:
    orch = _bare_orchestrator([CommandResult(2)])
    assert await orch._probe_and_fetch("sisyphus") is False  # no raise, so nothing for the CLI to hint about


async def test_orchestrator_unexpected_failures_are_not_marked() -> None:
    orch = _bare_orchestrator([CommandResult(1)])
    result = await orch.git("status", ok=False)
    assert result.returncode == 1


def test_agent_and_intake_errors_carry_the_marker() -> None:
    assert issubclass(AgentError, CommandFailed)
    assert issubclass(IntakeGitFailed, CommandFailed)
    assert not issubclass(intake_module.IntakeError, CommandFailed)
