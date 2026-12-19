"""Tests for the git-based Config doctor checks (C1 repo is git, C2 clean, C3 branch free)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from dotharness.sisyphus import doctor
from dotharness.sisyphus.config import ProjectConfig, SisyphusConfig
from dotharness.sisyphus.doctor import (
    Check,
    CheckContext,
    branch_free_check,
    check_branch_free,
    check_repo_clean,
    check_repo_is_git,
    repo_clean_check,
    repo_is_git_check,
)
from dotharness.sisyphus.subproc import CommandResult

if TYPE_CHECKING:
    from collections.abc import Sequence

    from dotharness.sisyphus.cli import Services


def _run(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)  # noqa: S607


class Repo:
    """Real clone of a local bare origin; records every git argv it is asked to run."""

    def __init__(self, tmp: Path) -> None:
        self.origin = tmp / "origin.git"
        self.clone = tmp / "clone"
        self.tmp = tmp
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)  # noqa: S607
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True, capture_output=True)  # noqa: S607
        _run(self.clone, "config", "user.email", "t@example.com")
        _run(self.clone, "config", "user.name", "t")
        (self.clone / "a.txt").write_text("one")
        _run(self.clone, "add", "a.txt")
        _run(self.clone, "commit", "-q", "-m", "a")
        _run(self.clone, "push", "-q", "origin", "main")
        self.calls: list[list[str]] = []

    async def runner(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
        self.calls.append(list(argv))
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        return CommandResult(
            proc.returncode if proc.returncode is not None else -1,
            out.decode(errors="replace"),
            err.decode(errors="replace"),
        )


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def _fake(returncode: int, stdout: str = "", stderr: str = ""):
    calls: list[list[str]] = []

    async def runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        await asyncio.sleep(0)
        calls.append(list(argv))
        return CommandResult(returncode, stdout, stderr)

    return runner, calls


def _git_calls(calls: list[list[str]]) -> list[str]:
    return [c[3] for c in calls]


# --- C1 -----------------------------------------------------------------------------------------------------------


async def test_c1_valid_repo(repo: Repo) -> None:
    c = await repo_is_git_check(repo.runner, str(repo.clone))
    assert (c.group, c.status) == ("Config", "pass")
    assert repo.calls[0][-2:] == ["rev-parse", "--is-inside-work-tree"]


async def test_c1_plain_directory(repo: Repo) -> None:
    plain = repo.tmp / "plain"
    plain.mkdir()
    c = await repo_is_git_check(repo.runner, str(plain))
    assert c.status == "fail"
    assert "[project].repo_dir" in c.detail
    assert "[project].repo_dir" in c.fix


async def test_c1_missing_path_invokes_no_git(repo: Repo) -> None:
    c = await repo_is_git_check(repo.runner, str(repo.tmp / "nope"))
    assert c.status == "fail"
    assert "[project].repo_dir" in c.detail
    assert repo.calls == []


async def test_c1_unset_repo_dir() -> None:
    runner, calls = _fake(0, "true")
    c = await repo_is_git_check(runner, None)
    assert c.status == "fail"
    assert calls == []


async def test_c1_timeout_exit(tmp_path: Path) -> None:
    runner, _ = _fake(124, "", "timed out after 10s secret-stderr")
    c = await repo_is_git_check(runner, str(tmp_path))
    assert c.status == "fail"
    assert c.detail == "git timed out after 10s"
    assert "secret-stderr" not in c.detail + c.fix


async def test_c1_missing_git(tmp_path: Path) -> None:
    runner, _ = _fake(127, "", "git: not found secret-stderr")
    c = await repo_is_git_check(runner, str(tmp_path))
    assert c.status == "fail"
    assert c.detail == "git executable not found on PATH"
    assert "secret-stderr" not in c.detail + c.fix


async def test_c1_runner_hang_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_GIT_TIMEOUT", 0.05)

    async def hang(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        await asyncio.sleep(10)
        return CommandResult(0)

    c = await repo_is_git_check(hang, str(tmp_path))
    assert (c.status, c.detail) == ("fail", "git timed out after 10s")


async def test_c1_stdout_not_true_fails(tmp_path: Path) -> None:
    runner, _ = _fake(0, "false\n")
    assert (await repo_is_git_check(runner, str(tmp_path))).status == "fail"


# --- C2 -----------------------------------------------------------------------------------------------------------


async def test_c2_clean(repo: Repo) -> None:
    c = await repo_clean_check(repo.runner, str(repo.clone))
    assert c.status == "pass"
    assert repo.calls[-1][-3:] == ["status", "--porcelain", "--untracked-files=all"]


async def test_c2_modified_file(repo: Repo) -> None:
    (repo.clone / "a.txt").write_text("changed")
    c = await repo_clean_check(repo.runner, str(repo.clone))
    assert c.status == "fail"
    assert "a.txt" in c.detail
    assert "commit, stash or ignore" in c.fix


async def test_c2_untracked_file_inside_directory(repo: Repo) -> None:
    (repo.clone / "d").mkdir()
    (repo.clone / "d" / "new.txt").write_text("x")
    c = await repo_clean_check(repo.runner, str(repo.clone))
    assert c.status == "fail"
    assert "d/new.txt" in c.detail


async def test_c2_truncates_after_five(repo: Repo) -> None:
    for i in range(8):
        (repo.clone / f"f{i}.txt").write_text("x")
    c = await repo_clean_check(repo.runner, str(repo.clone))
    assert c.status == "fail"
    assert "f0.txt" in c.detail
    assert "f4.txt" in c.detail
    assert "f5.txt" not in c.detail
    assert "and 3 more" in c.detail


async def test_c2_exactly_five_has_no_more(repo: Repo) -> None:
    for i in range(5):
        (repo.clone / f"f{i}.txt").write_text("x")
    c = await repo_clean_check(repo.runner, str(repo.clone))
    assert "more" not in c.detail


async def test_c2_stderr_not_echoed(tmp_path: Path) -> None:
    async def runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        await asyncio.sleep(0)
        if "rev-parse" in argv:
            return CommandResult(0, "true\n")
        return CommandResult(128, "", "fatal: secret-stderr")

    c = await repo_clean_check(runner, str(tmp_path))
    assert c.status == "fail"
    assert "secret-stderr" not in c.detail + c.fix


async def test_c2_stderr_not_echoed_on_dirty(tmp_path: Path) -> None:
    async def runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        await asyncio.sleep(0)
        if "rev-parse" in argv:
            return CommandResult(0, "true\n")
        return CommandResult(0, " M a.txt\n", "warning: secret-stderr")

    c = await repo_clean_check(runner, str(tmp_path))
    assert c.status == "fail"
    assert "secret-stderr" not in c.detail + c.fix


@pytest.mark.parametrize(
    ("code", "detail"), [(124, "git timed out after 10s"), (127, "git executable not found on PATH")]
)
async def test_c2_status_timeout_and_missing_git(tmp_path: Path, code: int, detail: str) -> None:
    async def runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        await asyncio.sleep(0)
        if "rev-parse" in argv:
            return CommandResult(0, "true\n")
        return CommandResult(code)

    c = await repo_clean_check(runner, str(tmp_path))
    assert (c.status, c.detail) == ("fail", detail)


async def test_c2_skipped_when_c1_fails(repo: Repo) -> None:
    c = await repo_clean_check(repo.runner, str(repo.tmp / "nope"))
    assert c.status == "fail"
    assert "skipped: see" in c.detail
    assert repo.calls == []


async def test_c2_skipped_when_not_a_repo_runs_no_status(repo: Repo) -> None:
    plain = repo.tmp / "plain"
    plain.mkdir()
    c = await repo_clean_check(repo.runner, str(plain))
    assert "skipped: see" in c.detail
    assert _git_calls(repo.calls) == ["rev-parse"]


# --- C3 -----------------------------------------------------------------------------------------------------------


async def test_c3_no_other_worktree(repo: Repo) -> None:
    c = await branch_free_check(repo.runner, str(repo.clone))
    assert c.status == "pass"


async def test_c3_other_worktree_same_branch(repo: Repo) -> None:
    _run(repo.clone, "switch", "-q", "-c", "feature")
    _run(repo.clone, "switch", "-q", "main")
    other = repo.tmp / "wt"
    _run(repo.clone, "worktree", "add", "-q", str(other), "feature")
    _run(repo.clone, "switch", "-q", "--ignore-other-worktrees", "feature")
    c = await branch_free_check(repo.runner, str(repo.clone))
    assert c.status == "fail"
    assert str(other) in c.detail
    assert f"git worktree remove {other}" in c.fix


async def test_c3_other_worktree_different_branch(repo: Repo) -> None:
    other = repo.tmp / "wt"
    _run(repo.clone, "worktree", "add", "-q", "-b", "feature", str(other))
    c = await branch_free_check(repo.runner, str(repo.clone))
    assert c.status == "pass"


async def test_c3_detached_head(repo: Repo) -> None:
    _run(repo.clone, "checkout", "-q", "--detach")
    c = await branch_free_check(repo.runner, str(repo.clone))
    assert (c.status, c.detail) == ("warn", "HEAD is detached")
    assert "worktree" not in _git_calls(repo.calls)


async def test_c3_symlinked_path_is_not_a_false_fail(repo: Repo) -> None:
    link = repo.tmp / "link"
    link.symlink_to(repo.clone, target_is_directory=True)
    c = await branch_free_check(repo.runner, str(link))
    assert c.status == "pass"


async def test_c3_skipped_when_c1_fails(repo: Repo) -> None:
    c = await branch_free_check(repo.runner, str(repo.tmp / "nope"))
    assert c.status == "fail"
    assert "skipped: see" in c.detail
    assert repo.calls == []


async def test_c3_symbolic_ref_timeout_and_missing_git(tmp_path: Path) -> None:
    for code, detail in ((124, "git timed out after 10s"), (127, "git executable not found on PATH")):

        async def runner(argv: Sequence[str], cwd: Path | None, code: int = code) -> CommandResult:
            await asyncio.sleep(0)
            if "rev-parse" in argv:
                return CommandResult(0, "true\n")
            return CommandResult(code, "", "secret-stderr")

        c = await branch_free_check(runner, str(tmp_path))
        assert (c.status, c.detail) == ("fail", detail)


async def test_c3_worktree_list_failure_has_fixed_detail(tmp_path: Path) -> None:
    async def runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        await asyncio.sleep(0)
        if "rev-parse" in argv:
            return CommandResult(0, "true\n")
        if "symbolic-ref" in argv:
            return CommandResult(0, "main\n")
        return CommandResult(1, "", "secret-stderr")

    c = await branch_free_check(runner, str(tmp_path))
    assert c.status == "fail"
    assert "secret-stderr" not in c.detail + c.fix


def test_git_calls_use_expected_argv(repo: Repo) -> None:
    asyncio.run(branch_free_check(repo.runner, str(repo.clone)))
    assert [c[:3] for c in repo.calls] == [["git", "-C", str(repo.clone)]] * 3
    assert [c[3:] for c in repo.calls] == [
        ["rev-parse", "--is-inside-work-tree"],
        ["symbolic-ref", "--short", "HEAD"],
        ["worktree", "list", "--porcelain"],
    ]


# --- registration and wiring --------------------------------------------------------------------------------------


def test_registered_in_config_group() -> None:
    names = {n for g, n, _ in doctor._REGISTRY if g == "Config"}
    assert {"repo_dir is a git repo", "repo_dir is clean", "Branch is free"} <= names


def test_registered_wrappers_use_services_runner(repo: Repo) -> None:
    services = cast("Services", type("S", (), {"subprocess_runner": staticmethod(repo.runner)})())
    cfg = SisyphusConfig(project=ProjectConfig(repo_dir=str(repo.clone)))
    ctx = CheckContext(config=cfg, config_path=repo.tmp / ".sisyphus.toml", services=services)
    fns = (check_repo_is_git, check_repo_clean, check_branch_free)
    assert [cast("Check", fn(ctx)).status for fn in fns] == ["pass"] * 3
    (repo.clone / "x.txt").write_text("x")
    assert cast("Check", check_repo_clean(ctx)).status == "fail"
