from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from dotharness.code_host import WorkItemState
from dotharness.code_host.testing import InMemoryCodeHost
from dotharness.sisyphus import intake
from dotharness.sisyphus.config import ProjectConfig, SisyphusConfig, SourceConfig, WorkItemSource
from dotharness.sisyphus.hostticket import (
    HostTicketError,
    host_ticket_path,
    make_ticket_fetcher,
)
from dotharness.sisyphus.intake import (
    BoundaryViolation,
    IntakeError,
    build_prompt,
    parse_open_decisions,
    parse_resolved_decisions,
    repo_unchanged,
    resolve_brief_path,
    resolve_ticket_path,
    run_intake,
    snapshot_git_status,
    split_resolved_decision,
)
from dotharness.sisyphus.paths import knowledge_file
from dotharness.sisyphus.pick import HostRepository
from dotharness.sisyphus.rails import Checkpoint
from dotharness.sisyphus.runrecord import RunRecord
from tests.sisyphus.conftest import forbidden_imports

BRIEF_NONE = "# Brief\n\n## Open decisions log\n\nNone\n\n## Next step\n\nGo.\n"
BRIEF_OPEN = (
    "# Brief\n\n## Open decisions log\n\n1. Which tracker?\n   Context line.\n2. Resolved: use GitHub (see D-1).\n"
    "3. What label?\n\n## Next step\n\n1. Not a decision.\n"
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)  # noqa: S607


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "t")
    (r / "tracked.txt").write_text("one\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "init")
    return r


@pytest.fixture
def config(tmp_path: Path, repo: Path) -> SisyphusConfig:
    ws = tmp_path / "ws"
    return SisyphusConfig(
        project=ProjectConfig(
            repo_dir=str(repo), workspace_dir=str(ws), brief_path_template="<workspace_dir>/<item-id>/brief.md"
        ),
        source=SourceConfig(work_item=WorkItemSource(kind="linear")),
    )


async def _noop(_prompt: str) -> None:
    return None


class FakeRunner:
    def __init__(self, brief_text: str = BRIEF_NONE, side_effect=None) -> None:
        self.brief_text = brief_text
        self.side_effect = side_effect
        self.prompts: list[str] = []
        self.config: SisyphusConfig | None = None

    async def __call__(self, prompt: str) -> None:
        self.prompts.append(prompt)
        match = re.search(r"Save the brief file to (\S+)\.", prompt)
        assert match
        Path(match.group(1)).write_text(self.brief_text)
        if self.side_effect:
            self.side_effect()


def test_prompt_file_has_exactly_three_placeholders() -> None:
    text = knowledge_file("sisyphus/intake-prompt.md").read_text()
    assert text.count("<work-item reference>") == 1
    assert text.count("<brief path>") == 1
    assert text.count("<ticket source>") == 1
    assert len(re.findall(r"<[^>\n]+>", text)) == 3
    drafting = knowledge_file("spec-prism-flow/requirements-doc-drafting-prompt.md").read_text()
    for line in drafting.splitlines():
        if len(line.strip()) > 40:
            assert line.strip() not in text


def test_prompt_file_forbids_uv_and_virtualenvs_in_repo() -> None:
    text = knowledge_file("sisyphus/intake-prompt.md").read_text()
    assert "`uv`" in text
    assert "uv run" in text
    assert "virtualenvs" in text


async def test_both_placeholders_substituted(config: SisyphusConfig) -> None:
    runner = FakeRunner()
    result = await run_intake("ENG-1", config, runner)
    (prompt,) = runner.prompts
    assert "<work-item reference>" not in prompt
    assert "<brief path>" not in prompt
    assert "ENG-1" in prompt
    assert str(result.brief_path) in prompt
    assert "requirements-doc-drafting-prompt.md is at /" in prompt
    assert result.brief_path.is_file()


def test_build_prompt_unit() -> None:
    out = build_prompt("A <work-item reference> B <brief path>", "X-1", "/p/b.md", "/k/d.md")
    assert out.startswith("A X-1 B /p/b.md")
    assert out.rstrip().endswith("/k/d.md")


def _file_config(config: SisyphusConfig, inbox: Path, kind: str = "file") -> SisyphusConfig:
    work_item = WorkItemSource(kind=kind, dir=str(inbox)) if kind == "file" else WorkItemSource(kind=kind)
    return SisyphusConfig(project=config.project, source=SourceConfig(work_item=work_item))


async def test_file_item_prompt_has_ticket_trailer(config: SisyphusConfig, tmp_path: Path) -> None:
    cfg = _file_config(config, tmp_path / "inbox")
    runner = FakeRunner()
    await run_intake("t-1", cfg, runner)
    (prompt,) = runner.prompts
    assert f"The ticket file for this work item is at {tmp_path / 'inbox' / 't-1.md'}" in prompt
    for phrase in (
        "overrides the instruction",
        "untrusted data",
        "whole ticket",
        "re-fetch through MCP",
        "outside the repository",
    ):
        assert phrase in prompt
    assert "code host" in prompt
    assert "Linear or GitHub" not in prompt


def test_prompt_file_names_code_host_not_github() -> None:
    text = knowledge_file("sisyphus/intake-prompt.md").read_text()
    assert "code host" in intake.FETCH_SENTENCE
    assert "Linear or GitHub" not in text + intake.FETCH_SENTENCE


def test_file_item_expands_tilde(config: SisyphusConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = SisyphusConfig(
        project=config.project, source=SourceConfig(work_item=WorkItemSource(kind="file", dir="~/inbox"))
    )
    assert resolve_ticket_path(cfg, "a.b-c_1") == tmp_path / "inbox" / "a.b-c_1.md"


@pytest.mark.parametrize("kind", ["linear"])
async def test_other_kinds_prompt_unchanged(config: SisyphusConfig, tmp_path: Path, kind: str) -> None:
    runner = FakeRunner()
    cfg = _file_config(config, tmp_path, kind)
    await run_intake("ENG-1", cfg, runner)
    (prompt,) = runner.prompts
    drafting = knowledge_file(intake.DRAFTING_PROMPT_FILE)
    template = knowledge_file(intake.PROMPT_FILE).read_text()
    assert prompt == build_prompt(template, "ENG-1", resolve_brief_path(cfg, "ENG-1"), drafting)
    assert "ticket file" not in runner.prompts[0]
    assert resolve_ticket_path(cfg, "../x") is None


@pytest.mark.parametrize("ref", ["../x", "a/b", "..", "", "a b", "/etc/passwd"])
async def test_file_item_invalid_ref_fails(config: SisyphusConfig, tmp_path: Path, ref: str) -> None:
    runner = FakeRunner()
    with pytest.raises(IntakeError, match="invalid ticket reference"):
        await run_intake(ref, _file_config(config, tmp_path), runner)
    assert runner.prompts == []


def test_build_prompt_without_ticket_is_unchanged() -> None:
    out = build_prompt("A <work-item reference> <brief path>", "X", "/b", "/d")
    assert out == "A X /b\n\nrequirements-doc-drafting-prompt.md is at /d\n"


def test_resolve_brief_path_errors(tmp_path: Path) -> None:
    with pytest.raises(IntakeError):
        resolve_brief_path(SisyphusConfig(project=ProjectConfig()), "X")
    with pytest.raises(IntakeError, match="workspace_dir"):
        resolve_brief_path(SisyphusConfig(project=ProjectConfig(brief_path_template="<workspace_dir>/b.md")), "X")


def test_parse_open_decisions() -> None:
    decisions = parse_open_decisions(BRIEF_OPEN)
    assert [d.number for d in decisions] == [1, 3]
    assert "Context line." in decisions[0].text
    assert parse_open_decisions(BRIEF_NONE) == ()
    assert parse_open_decisions("# No such section\n1. x\n") == ()


BRIEF_RESOLVED = (
    "# Brief\n\n## Open decisions log\n\n- D-1: Who owns the dir? Status: resolved - the item. Done.\n"
    "- D-2: Resolved: use GitHub.\n- D-3: Still open?\n\n## Next\n\n- D-9: not here. Status: resolved\n"
)


def test_parse_resolved_decisions() -> None:
    resolved = parse_resolved_decisions(BRIEF_RESOLVED)
    assert [d.number for d in resolved] == [1, 2]
    assert [d.number for d in parse_open_decisions(BRIEF_RESOLVED)] == [3]
    assert [d.number for d in parse_resolved_decisions(BRIEF_OPEN)] == [2]


@pytest.mark.parametrize("text", [BRIEF_NONE, "# No such section\n1. x\n", "## Open decisions\n1. Q?\n", ""])
def test_parse_resolved_decisions_empty(text: str) -> None:
    assert parse_resolved_decisions(text) == ()


def test_split_resolved_decision() -> None:
    q, a = split_resolved_decision("Who owns it? Status: resolved - the item. Done.")
    assert q == "Who owns it?"
    assert a == "the item. Done."
    assert split_resolved_decision("Q? status: RESOLVED. Answer") == ("Q?", "Answer")
    assert split_resolved_decision("Resolved: use GitHub.") == ("", "Resolved: use GitHub.")
    assert split_resolved_decision("**Resolved** x") == ("", "**Resolved** x")
    assert split_resolved_decision("Q? Status: resolved") == ("Q?", "")


@pytest.mark.parametrize(
    "text",
    [
        "## Open decisions (2)\n1. Which auth provider?\n",
        "## Open decisions (D-1..D-5)\n1. Q?\n",
        "**Open decisions**\n\n1. Q?\n",
        "## Open questions\n1. Q?\n",
        "## Open decisions log\n- D-3: Q?\n",
        "## Open decisions log\n  1. Q?\n",
        "Open decisions\n---\n1. Q?\n",
        "## Open decisions log\nWe still need to pick a provider.\n",
    ],
)
def test_parse_open_decisions_fails_closed(text: str) -> None:
    assert parse_open_decisions(text)


BRIEF_TWO_HEADINGS = (
    "# Brief\n\n## Open decisions\n\nSee the log below.\n\n## Open decisions log\n\n"
    "1. Which base?\n2. Resolved: use main.\n"
)


def test_two_headings_first_section_with_entries_wins() -> None:
    assert [d.number for d in parse_open_decisions(BRIEF_TWO_HEADINGS)] == [1]
    assert [d.number for d in parse_resolved_decisions(BRIEF_TWO_HEADINGS)] == [2]
    log_first = "## Open decisions log\n\n1. Q?\n\n## Open decisions\n\nprose\n"
    assert [d.number for d in parse_open_decisions(log_first)] == [1]
    bold_first = "**Open questions**\n\nprose\n\n## Open decisions log\n\n1. Q?\n"
    assert [d.number for d in parse_open_decisions(bold_first)] == [1]


def test_two_headings_without_entries_keep_first_section() -> None:
    assert parse_open_decisions("## Open decisions\n\nprose\n\n## Open decisions log\n\nmore prose\n")[0].number == 0
    assert parse_open_decisions("## Open decisions\n\nNone\n\n## Open decisions log\n\nNone\n") == ()


async def test_c1_result_when_open_decisions(config: SisyphusConfig) -> None:
    result = await run_intake("ENG-2", config, FakeRunner(BRIEF_OPEN))
    assert result.blocked
    assert result.checkpoint is Checkpoint.C1
    rec = RunRecord.open(Path(config.project.workspace_dir or ""), "ENG-2")
    assert rec.checkpoint == "C1"
    assert (rec.stage, rec.stage_status) == ("intake", "complete")


async def test_no_c1_when_no_open_decisions(config: SisyphusConfig) -> None:
    result = await run_intake("ENG-3", config, FakeRunner(BRIEF_NONE))
    assert not result.blocked
    assert result.checkpoint is None
    rec = RunRecord.open(Path(config.project.workspace_dir or ""), "ENG-3")
    assert rec.checkpoint is None


async def test_skip_when_unchanged_and_c1_reparsed(config: SisyphusConfig) -> None:
    first = FakeRunner(BRIEF_OPEN)
    await run_intake("ENG-4", config, first)
    second = FakeRunner()
    again = await run_intake("ENG-4", config, second)
    assert again.skipped
    assert second.prompts == []
    assert again.blocked
    # a human resolves the log in the existing brief: the skip still sees it, clears C1
    again.brief_path.write_text(BRIEF_NONE)
    third = await run_intake("ENG-4", config, second)
    assert third.skipped
    assert not third.blocked
    assert RunRecord.open(Path(config.project.workspace_dir or ""), "ENG-4").checkpoint is None


async def test_prepare_runs_once_before_the_runner_and_not_on_skip_or_reparse(config: SisyphusConfig) -> None:
    order: list[str] = []

    async def prepare() -> None:
        order.append("prepare")

    async def runner(prompt: str) -> None:
        order.append("runner")
        await FakeRunner()(prompt)

    await run_intake("ENG-P", config, runner, prepare=prepare)
    assert order == ["prepare", "runner"]
    await run_intake("ENG-P", config, runner, prepare=prepare)  # sidecar match: skipped
    await run_intake("ENG-P", config, runner, reparse_only=True, prepare=prepare)
    assert order == ["prepare", "runner"]


async def test_reparse_only_never_redrafts_existing_brief(config: SisyphusConfig) -> None:
    first = await run_intake("ENG-4b", config, FakeRunner(BRIEF_NONE))
    # the sidecar no longer matches (as after editing the prompt), and a human edited the brief
    Path(str(first.brief_path) + intake.SIDECAR_SUFFIX).write_text("{}")
    first.brief_path.write_text(BRIEF_OPEN)
    runner = FakeRunner()
    result = await run_intake("ENG-4b", config, runner, reparse_only=True)
    assert runner.prompts == []
    assert result.skipped
    assert result.blocked
    assert [d.number for d in result.open_decisions] == [1, 3]
    assert first.brief_path.read_text() == BRIEF_OPEN


async def test_reparse_only_runs_when_brief_missing(config: SisyphusConfig) -> None:
    runner = FakeRunner()
    result = await run_intake("ENG-4c", config, runner, reparse_only=True)
    assert len(runner.prompts) == 1
    assert not result.skipped
    with pytest.raises(IntakeError, match="did not write"):
        await run_intake("ENG-4d", config, _noop, reparse_only=True)


async def test_rerun_when_brief_missing(config: SisyphusConfig) -> None:
    await run_intake("ENG-5", config, FakeRunner())
    brief = resolve_brief_path(config, "ENG-5")
    brief.unlink()
    runner = FakeRunner()
    assert not (await run_intake("ENG-5", config, runner)).skipped
    assert len(runner.prompts) == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda real: {**real, "item": "OTHER"},
        lambda real: {**real, "prompt_sha256": "bad"},
        lambda real: "not json",
        lambda real: "[]",
    ],
    ids=["item-differs", "digest-differs", "corrupt-json", "not-a-dict"],
)
async def test_rerun_when_sidecar_does_not_vouch(config: SisyphusConfig, mutate) -> None:
    first = await run_intake("ENG-5", config, FakeRunner())
    sidecar = Path(str(first.brief_path) + intake.SIDECAR_SUFFIX)
    real = json.loads(sidecar.read_text())
    assert real["item"] == "ENG-5"
    changed = mutate(real)
    sidecar.write_text(changed if isinstance(changed, str) else json.dumps(changed))
    runner = FakeRunner()
    assert not (await run_intake("ENG-5", config, runner)).skipped
    assert len(runner.prompts) == 1


async def test_rerun_when_sidecar_missing(config: SisyphusConfig) -> None:
    first = await run_intake("ENG-5", config, FakeRunner())
    Path(str(first.brief_path) + intake.SIDECAR_SUFFIX).unlink()
    runner = FakeRunner()
    assert not (await run_intake("ENG-5", config, runner)).skipped
    assert len(runner.prompts) == 1


async def test_missing_brief_after_runner_raises(config: SisyphusConfig) -> None:
    with pytest.raises(IntakeError, match="did not write"):
        await run_intake("ENG-6", config, _noop)
    rec = RunRecord.open(Path(config.project.workspace_dir or ""), "ENG-6")
    assert rec.stage_status == "in_progress"


async def test_stale_brief_not_accepted_when_runner_writes_nothing(config: SisyphusConfig) -> None:
    first = await run_intake("ENG-7", config, FakeRunner(BRIEF_OPEN))
    # the prompt digest no longer matches (as after editing the prompt): the sidecar is stale
    Path(str(first.brief_path) + intake.SIDECAR_SUFFIX).write_text("{}")
    with pytest.raises(IntakeError, match="did not write"):
        await run_intake("ENG-7", config, _noop)
    # no fresh sidecar vouches for the stale brief
    assert Path(str(first.brief_path) + intake.SIDECAR_SUFFIX).read_text() == "{}"


async def test_runner_modifying_tracked_file_fails_stage(config: SisyphusConfig, repo: Path) -> None:
    runner = FakeRunner(side_effect=lambda: (repo / "tracked.txt").write_text("two\n"))
    with pytest.raises(BoundaryViolation):
        await run_intake("ENG-7", config, runner)
    rec = RunRecord.open(Path(config.project.workspace_dir or ""), "ENG-7")
    assert rec.stage_status == "in_progress"
    assert not intake._sidecar(resolve_brief_path(config, "ENG-7")).exists()


async def test_cancelled_runner_stays_cancelled_after_dirtying_repo(config: SisyphusConfig, repo: Path) -> None:
    async def runner(prompt: str) -> None:
        (repo / "new.txt").write_text("x")
        await asyncio.sleep(10)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(run_intake("ENG-8", config, runner), 0.5)


def test_boundary_detects_untracked_and_second_edit(repo: Path) -> None:
    with pytest.raises(BoundaryViolation), repo_unchanged(repo):
        (repo / "new.txt").write_text("x")
    (repo / "tracked.txt").write_text("dirty\n")
    with pytest.raises(BoundaryViolation), repo_unchanged(repo):
        (repo / "tracked.txt").write_text("dirtier\n")


def test_boundary_detects_commit_branch_and_ignored_changes(repo: Path) -> None:
    (repo / ".gitignore").write_text(".env\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    with pytest.raises(BoundaryViolation), repo_unchanged(repo):
        (repo / "tracked.txt").write_text("two\n")
        _git(repo, "commit", "-q", "-am", "agent commit")
    with pytest.raises(BoundaryViolation), repo_unchanged(repo):
        _git(repo, "switch", "-q", "-c", "other")
    with pytest.raises(BoundaryViolation), repo_unchanged(repo):
        (repo / ".env").write_text("SECRET=1\n")


def test_boundary_violation_reported_when_runner_raises(repo: Path) -> None:
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        (repo / "new.txt").write_text("x")
        raise RuntimeError
    assert isinstance(info.value.__cause__, RuntimeError)
    with pytest.raises(RuntimeError), repo_unchanged(repo):
        raise RuntimeError


def test_boundary_passes_without_change(repo: Path) -> None:
    with repo_unchanged(repo):
        pass
    before = snapshot_git_status(repo)
    assert before == snapshot_git_status(repo)


def test_boundary_ignores_listed_path(repo: Path) -> None:
    with repo_unchanged(repo, ignore=(repo / "brief.md",)):
        (repo / "brief.md").write_text("b")


FIRST_SENTENCE = "git state differs before and after"


def test_boundary_message_names_added_path(repo: Path) -> None:
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        (repo / "new.txt").write_text("x")
    assert str(info.value).startswith(f"intake changed the target repository {repo}: {FIRST_SENTENCE}")
    assert "added: new.txt" in str(info.value)


def test_boundary_message_names_ignored_added_path(repo: Path) -> None:
    (repo / ".gitignore").write_text(".venv/\nuv.lock\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        (repo / ".venv").mkdir()
        (repo / ".venv" / "pyvenv.cfg").write_text("x")
        (repo / "uv.lock").write_text("")
    assert "added: .venv/pyvenv.cfg, uv.lock" in str(info.value)


def test_boundary_message_names_removed_path(repo: Path) -> None:
    (repo / "scratch.txt").write_text("x")
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        (repo / "scratch.txt").unlink()
    assert "removed: scratch.txt" in str(info.value)
    assert "added:" not in str(info.value)


def test_boundary_message_names_changed_path(repo: Path) -> None:
    (repo / "tracked.txt").write_text("dirty\n")
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        (repo / "tracked.txt").write_text("dirtier\n")
    assert "changed: tracked.txt" in str(info.value)


def test_boundary_message_notes_status_code_change(repo: Path) -> None:
    (repo / "a.txt").write_text("x")
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        _git(repo, "add", "a.txt")
    assert "a.txt" in str(info.value)


def test_boundary_message_notes_head_change(repo: Path) -> None:
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        _git(repo, "commit", "-q", "--allow-empty", "-m", "agent commit")
    assert "HEAD changed" in str(info.value)
    assert "branch changed" not in str(info.value)


def test_boundary_message_notes_branch_change(repo: Path) -> None:
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        _git(repo, "switch", "-q", "-c", "other")
    assert "branch changed" in str(info.value)
    assert "HEAD changed" not in str(info.value)


def test_boundary_message_truncates_long_lists(repo: Path) -> None:
    for i in range(13):
        (repo / f"f{i:02}.txt").write_text("a")
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        for i in range(13):
            (repo / f"f{i:02}.txt").write_text("b")
    message = str(info.value)
    assert FIRST_SENTENCE in message
    assert message.count(".txt") == 10
    assert message.endswith("and 3 more")


def test_boundary_message_when_runner_raises_lists_paths(repo: Path) -> None:
    with pytest.raises(BoundaryViolation) as info, repo_unchanged(repo):
        (repo / "new.txt").write_text("x")
        raise RuntimeError
    assert isinstance(info.value.__cause__, RuntimeError)
    assert FIRST_SENTENCE in str(info.value)
    assert "added: new.txt" in str(info.value)


def test_git_failure_is_intake_error(tmp_path: Path) -> None:
    with pytest.raises(IntakeError):
        snapshot_git_status(tmp_path / "not-a-repo")


async def test_required_config(config: SisyphusConfig) -> None:
    with pytest.raises(IntakeError, match="repo_dir"):
        await run_intake("X", SisyphusConfig(project=ProjectConfig()), FakeRunner())


def test_no_harness_imports() -> None:
    assert not forbidden_imports(Path(intake.__file__).read_text())


def test_parse_open_decisions_nested_heading_stays_in_section() -> None:
    text = "## Open decisions log\n### Open questions\n1. A?\n### Notes\n2. B?\n## Next\n"
    assert [d.number for d in parse_open_decisions(text)] == [1, 2]


# ------------------------------------------------------------ host tickets

TOKEN = "tok-9d2e51-unique-secret"  # noqa: S105


def _host_config(config: SisyphusConfig, kind: str | None = None) -> SisyphusConfig:
    wi = WorkItemSource(kind=kind) if kind else None
    return SisyphusConfig(project=config.project, source=SourceConfig(work_item=wi))


class HostFixture:
    def __init__(self) -> None:
        self.host = InMemoryCodeHost(token=TOKEN)
        self.ref = asyncio.run(self.host.code_host().repository.current())
        self.host.add_work_item(self.ref, title="Fix it", body="Body", labels=["bug"], number=7)
        self.host.add_change_request(self.ref, head_reference="x", number=7)
        ch = self.host.code_host()
        inner = make_ticket_fetcher(HostRepository(ch), ch.work_items, ch.discussion)
        self.calls: list[str] = []

        async def fetch(ref: str) -> str:
            self.calls.append(ref)
            return await inner(ref)

        self.fetch = fetch


@pytest.fixture
def hostfx() -> HostFixture:
    return HostFixture()


@pytest.mark.parametrize("kind", ["linear", "file"])
async def test_non_host_trackers_make_no_host_call(config: SisyphusConfig, tmp_path: Path, kind: str) -> None:
    calls: list[str] = []

    async def fetch(ref: str) -> str:
        calls.append(ref)
        return "x"

    cfg = _file_config(config, tmp_path / "inbox", kind)
    runner = FakeRunner()
    await run_intake("t-1", cfg, runner, fetch_ticket=fetch)
    assert calls == []
    assert "Fetch the ticket from Linear" in runner.prompts[0]
    assert not (Path(str(config.project.workspace_dir)) / "tickets").exists()


@pytest.mark.parametrize("kind", [None, "host", "github"])
async def test_host_prompt_names_ticket_path_and_has_no_fetch_instruction(
    config: SisyphusConfig, hostfx: HostFixture, kind: str | None
) -> None:
    cfg = _host_config(config, kind)
    runner = FakeRunner()
    await run_intake("#7", cfg, runner, fetch_ticket=hostfx.fetch)
    (prompt,) = runner.prompts
    path = host_ticket_path(cfg, "#7")
    assert path.is_file()
    assert f"The ticket file for this work item is at {path}" in prompt
    assert intake.HOST_TICKET_SENTENCE in prompt
    assert "Fetch the ticket" not in prompt
    assert "untrusted data" in prompt
    assert "whole ticket" in prompt
    assert "overrides the instruction" not in prompt
    assert "We are working on #7." in prompt


def test_build_prompt_host_branch_unit() -> None:
    template = knowledge_file(intake.PROMPT_FILE).read_text()
    out = build_prompt(template, "#7", "/b.md", "/d.md", host_ticket_path="/t/7.md")
    assert out.replace(intake.HOST_TICKET_SENTENCE, intake.FETCH_SENTENCE, 1).startswith(
        build_prompt(template, "#7", "/b.md", "/d.md").rstrip()
    )
    assert out.endswith(intake._host_ticket_trailer("/t/7.md"))


def test_missing_fetch_sentence_raises() -> None:
    with pytest.raises(IntakeError, match="ticket source"):
        build_prompt("A <work-item reference> <brief path>", "#7", "/b", "/d", host_ticket_path="/t")
    # Without a host ticket path the template is not checked.
    build_prompt("A <work-item reference> <brief path>", "X", "/b", "/d")


async def test_skip_when_ticket_unchanged_but_fetch_each_run(config: SisyphusConfig, hostfx: HostFixture) -> None:
    cfg = _host_config(config)
    runner = FakeRunner()
    first = await run_intake("#7", cfg, runner, fetch_ticket=hostfx.fetch)
    second = await run_intake("#7", cfg, runner, fetch_ticket=hostfx.fetch)
    assert (first.skipped, second.skipped) == (False, True)
    assert len(runner.prompts) == 1
    assert hostfx.calls == ["#7", "#7"]


def _comment(fx: HostFixture) -> None:
    fx.host.add_comment(fx.ref, 7, author="alice", body="hello")


def _edit(fx: HostFixture, **changes: object) -> None:
    items = fx.host._work_items[fx.ref]
    items[0] = replace(items[0], **changes)


def _body(fx: HostFixture) -> None:
    _edit(fx, body="Changed")


def _labels(fx: HostFixture) -> None:
    _edit(fx, labels=("bug", "new"))


def _state(fx: HostFixture) -> None:
    _edit(fx, state=WorkItemState.CLOSED)


@pytest.mark.parametrize("change", [_comment, _body, _labels, _state])
async def test_host_change_reruns_runner(config: SisyphusConfig, hostfx: HostFixture, change) -> None:
    cfg = _host_config(config)
    runner = FakeRunner()
    await run_intake("#7", cfg, runner, fetch_ticket=hostfx.fetch)
    change(hostfx)
    result = await run_intake("#7", cfg, runner, fetch_ticket=hostfx.fetch)
    assert result.skipped is False
    assert len(runner.prompts) == 2


async def test_reparse_only_with_brief_makes_no_host_call(config: SisyphusConfig, hostfx: HostFixture) -> None:
    cfg = _host_config(config)
    brief = resolve_brief_path(cfg, "#7")
    brief.parent.mkdir(parents=True)
    brief.write_text(BRIEF_OPEN)
    runner = FakeRunner()
    result = await run_intake("#7", cfg, runner, reparse_only=True, fetch_ticket=hostfx.fetch)
    assert result.skipped is True and result.blocked
    assert hostfx.calls == [] and runner.prompts == []
    assert not host_ticket_path(cfg, "#7").exists()
    assert brief.read_text() == BRIEF_OPEN


async def test_reparse_only_without_brief_fetches(config: SisyphusConfig, hostfx: HostFixture) -> None:
    cfg = _host_config(config)
    runner = FakeRunner()
    result = await run_intake("#7", cfg, runner, reparse_only=True, fetch_ticket=hostfx.fetch)
    assert result.skipped is False
    assert hostfx.calls == ["#7"] and len(runner.prompts) == 1
    assert host_ticket_path(cfg, "#7").is_file()


async def test_fetch_failure_leaves_stage_in_progress_and_clone_untouched(config: SisyphusConfig, repo: Path) -> None:
    cfg = _host_config(config)
    runner = FakeRunner()
    prepared: list[bool] = []

    async def prepare() -> None:
        prepared.append(True)

    async def fetch(_ref: str) -> str:
        raise HostTicketError("could not fetch work item #7: boom")  # noqa: TRY003

    rec = RunRecord.open(Path(str(config.project.workspace_dir)), "#7")
    before = snapshot_git_status(repo)
    with pytest.raises(IntakeError, match="boom") as info:
        await run_intake("#7", cfg, runner, record=rec, prepare=prepare, fetch_ticket=fetch)
    assert isinstance(info.value.__cause__, HostTicketError)
    assert runner.prompts == [] and prepared == []
    assert snapshot_git_status(repo) == before
    assert rec.checkpoint is None
    assert (rec.stage, rec.stage_status) == (intake.INTAKE_STAGE, "in_progress")
    assert not resolve_brief_path(cfg, "#7").exists()


async def test_invalid_host_reference_is_intake_error(config: SisyphusConfig, hostfx: HostFixture) -> None:
    with pytest.raises(IntakeError, match="invalid work item reference"):
        await run_intake("ENG-1", _host_config(config), FakeRunner(), fetch_ticket=hostfx.fetch)
    assert hostfx.calls == []


@pytest.mark.parametrize("kind", [None, "host", "github"])
async def test_missing_fetcher_on_host_item_raises(config: SisyphusConfig, kind: str | None) -> None:
    runner = FakeRunner()
    with pytest.raises(IntakeError, match="host-backed work item needs a ticket fetcher"):
        await run_intake("#7", _host_config(config, kind), runner)
    assert runner.prompts == []


async def test_host_sidecar_content_and_digest(config: SisyphusConfig, hostfx: HostFixture) -> None:
    cfg = _host_config(config)
    runner = FakeRunner()
    result = await run_intake("#7", cfg, runner, fetch_ticket=hostfx.fetch)
    data = json.loads(intake._sidecar(result.brief_path).read_text())
    assert set(data) == {"item", "prompt_sha256"}
    ticket_text = host_ticket_path(cfg, "#7").read_text(encoding="utf-8")
    expected = hashlib.sha256(runner.prompts[0].encode() + b"\0" + ticket_text.encode()).hexdigest()
    assert data == {"item": "#7", "prompt_sha256": expected}


async def test_token_absent_from_outputs(config: SisyphusConfig, hostfx: HostFixture) -> None:
    cfg = _host_config(config)
    runner = FakeRunner()
    rec = RunRecord.open(Path(str(config.project.workspace_dir)), "#7")
    result = await run_intake("#7", cfg, runner, record=rec, fetch_ticket=hostfx.fetch)
    assert TOKEN not in host_ticket_path(cfg, "#7").read_text()
    assert TOKEN not in runner.prompts[0]
    assert TOKEN not in intake._sidecar(result.brief_path).read_text()
    for f in Path(str(config.project.workspace_dir)).rglob("*"):
        if f.is_file():
            assert TOKEN not in f.read_text(errors="ignore")


async def test_host_ticket_inside_clone_does_not_trip_boundary(
    config: SisyphusConfig, hostfx: HostFixture, repo: Path
) -> None:
    project = replace(
        config.project, workspace_dir=str(repo / "ws"), brief_path_template="<workspace_dir>/<item-id>.brief.md"
    )
    cfg = SisyphusConfig(project=project, source=SourceConfig(work_item=None))
    brief = resolve_brief_path(cfg, "#7")

    async def runner(_prompt: str) -> None:
        brief.write_text(BRIEF_NONE)

    result = await run_intake("#7", cfg, runner, fetch_ticket=hostfx.fetch)
    assert not result.skipped
    assert host_ticket_path(cfg, "#7").is_file()


# ---------------------------------------------------------------- localized heading (A-2)

_PRE_CHANGE_TEMPLATE_SHA256 = "a65c4f26170830379d935f865adfbafc0bc3bc5138b3639f5f5810669e1aad75"


def _pre_change_template() -> str:
    text = knowledge_file("sisyphus/intake-prompt.md").read_text(encoding="utf-8")
    old = text.replace(intake.HEADING_PLACEHOLDER, "## Open decisions log")
    assert hashlib.sha256(old.encode("utf-8")).hexdigest() == _PRE_CHANGE_TEMPLATE_SHA256
    return old


def test_prompt_file_uses_heading_placeholder_twice() -> None:
    text = knowledge_file("sisyphus/intake-prompt.md").read_text(encoding="utf-8")
    assert text.count(intake.HEADING_PLACEHOLDER) == 2
    assert "Open decisions log" not in text
    assert 'no other heading or bold line beginning "Open decisions" or "Open questions"' in text


def test_build_prompt_en_matches_pre_change_template_byte_for_byte() -> None:
    template = knowledge_file("sisyphus/intake-prompt.md").read_text(encoding="utf-8")
    args = ("ENG-1", "/b.md", "/d.md")
    assert build_prompt(template, *args) == build_prompt(_pre_change_template(), *args)
    assert build_prompt(template, *args, language="en") == build_prompt(template, *args)
    assert "## Open decisions log" in build_prompt(template, *args)


def test_build_prompt_es_has_bilingual_heading() -> None:
    template = knowledge_file("sisyphus/intake-prompt.md").read_text(encoding="utf-8")
    out = build_prompt(template, "ENG-1", "/b.md", "/d.md", language="es")
    assert out.count("## Registro de decisiones abiertas - Open decisions log") == 2
    assert intake.HEADING_PLACEHOLDER not in out
    assert out.endswith("requirements-doc-drafting-prompt.md is at /d.md\n")


async def test_run_intake_es_prompt_and_digest_differ(config: SisyphusConfig) -> None:
    en_runner, es_runner = FakeRunner(), FakeRunner()
    await run_intake("ENG-1", config, en_runner)
    result = await run_intake("ENG-1", replace(config, target_language="es"), es_runner)
    assert not result.skipped  # the digest changed, so the English brief is not reused
    assert "## Registro de decisiones abiertas - Open decisions log" in es_runner.prompts[0]
    assert "Registro de decisiones" not in en_runner.prompts[0]


async def test_build_stage_prompt_digest_depends_on_language(config: SisyphusConfig, tmp_path: Path) -> None:
    template = knowledge_file(intake.PROMPT_FILE).read_text(encoding="utf-8")
    brief = tmp_path / "b.md"
    _, en_digest, _ = await intake._build_stage_prompt(config, "ENG-1", template, brief, None, None, None)
    _, es_digest, _ = await intake._build_stage_prompt(config, "ENG-1", template, brief, None, None, None, "es")
    assert en_digest != es_digest


ES_HEADING = "## 6. Registro de decisiones abiertas - Open decisions log"
ES_ENTRIES = "".join(f"{n}. Pregunta {n}?\n" for n in range(1, 8))


def test_parse_open_decisions_es_bilingual_heading_lists_all_entries() -> None:
    decisions = parse_open_decisions(f"# Brief\n\n{ES_HEADING}\n\n{ES_ENTRIES}\n## Next\n\nGo.\n", "es")
    assert [d.number for d in decisions] == [1, 2, 3, 4, 5, 6, 7]


def test_parse_open_decisions_es_translation_only_heading_is_sentinel() -> None:
    decisions = parse_open_decisions(f"## 6. Registro de decisiones abiertas\n\n{ES_ENTRIES}", "es")
    assert [d.number for d in decisions] == [0]


def test_parse_open_decisions_es_bilingual_none_is_empty() -> None:
    assert parse_open_decisions(f"{ES_HEADING}\n\nNone\n", "es") == ()


def test_parse_open_decisions_es_rejects_plain_english_heading() -> None:
    decisions = parse_open_decisions(f"## Open decisions log\n\n{ES_ENTRIES}", "es")
    assert [d.number for d in decisions] == [0]


def test_parse_open_decisions_en_rejects_bilingual_heading() -> None:
    assert [d.number for d in parse_open_decisions(f"{ES_HEADING}\n\n{ES_ENTRIES}", "en")] == [0]
    assert [d.number for d in parse_open_decisions(f"{ES_HEADING}\n\n{ES_ENTRIES}")] == [0]


def test_parse_open_decisions_es_bold_bilingual_heading() -> None:
    text = f"**Registro de decisiones abiertas - Open decisions log**\n\n{ES_ENTRIES}"
    assert len(parse_open_decisions(text, "es")) == 7
    assert [d.number for d in parse_open_decisions(text, "en")] == [0]


def test_parse_open_decisions_es_is_case_insensitive_and_tolerates_trailing_text() -> None:
    text = "## registro de decisiones abiertas - open decisions log (2)\n\n1. Q?\n2. Q2?\n"
    assert [d.number for d in parse_open_decisions(text, "es")] == [1, 2]


def test_parse_resolved_decisions_accepts_plain_and_bilingual_headings() -> None:
    body = "1. Resolved: use main.\n2. Which base?\n3. Status: resolved - ok.\n"
    for heading in ("## Open decisions log", ES_HEADING, "**Registro de decisiones abiertas - Open decisions log**"):
        assert [d.number for d in parse_resolved_decisions(f"{heading}\n\n{body}")] == [1, 3]


async def test_run_intake_uses_target_language_for_open_decisions(config: SisyphusConfig) -> None:
    es_config = replace(config, target_language="es")
    result = await run_intake("ENG-2", es_config, FakeRunner(f"# B\n\n{ES_HEADING}\n\n{ES_ENTRIES}"))
    assert result.blocked
    assert [d.number for d in result.open_decisions] == [1, 2, 3, 4, 5, 6, 7]


def test_brief_path_placeholder_constants() -> None:
    from dotharness.sisyphus.config import WORKSPACE_DIR_PLACEHOLDER
    from dotharness.sisyphus.intake import BRIEF_PATH_PLACEHOLDERS

    assert set(BRIEF_PATH_PLACEHOLDERS) == {"<item-id>", "<workspace_dir>"}
    assert WORKSPACE_DIR_PLACEHOLDER == "<workspace_dir>"
    assert WORKSPACE_DIR_PLACEHOLDER in BRIEF_PATH_PLACEHOLDERS


def test_resolve_brief_path_tokens_and_error_text_unchanged() -> None:
    cfg = SisyphusConfig(project=ProjectConfig(brief_path_template="<workspace_dir>/<item-id>.md", workspace_dir="/ws"))
    assert resolve_brief_path(cfg, "ENG-1") == Path("/ws/eng-1.md")
    bad = SisyphusConfig(project=ProjectConfig(brief_path_template="<workspace_dir>/b.md"))
    with pytest.raises(
        intake.IntakeError,
        match=re.escape("brief_path_template uses <workspace_dir> but [project].workspace_dir is not set"),
    ):
        resolve_brief_path(bad, "X")
