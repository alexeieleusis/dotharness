"""Tests for the ``Git and code host`` doctor checks: real temp repos with a local bare origin, fake host and runner."""

# ruff: noqa: TRY003

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from dotharness.code_host.errors import AuthenticationError, CodeHostError, CodeHostTimeoutError
from dotharness.sisyphus import doctor
from dotharness.sisyphus.cli import Services
from dotharness.sisyphus.config import ConfigError, ProjectConfig, SisyphusConfig, SourceConfig, WorkItemSource
from dotharness.sisyphus.doctor import (
    Check,
    CheckContext,
    base_exists_check,
    check_base_exists,
    check_current_user,
    check_no_remote_sisyphus,
    check_probe,
    check_remote_reachable,
    check_stale_origin_ref,
    current_user_check,
    no_remote_sisyphus_check,
    probe_checks,
    remote_reachable_check,
    stale_origin_ref_check,
)
from dotharness.sisyphus.orchestrator import CommandResult, default_subprocess_runner


def _run(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)  # noqa: S607
    return res.stdout.strip()


class Repo:
    def __init__(self, tmp: Path) -> None:
        self.origin = tmp / "origin.git"
        self.clone = tmp / "clone"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)  # noqa: S607
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True, capture_output=True)  # noqa: S607
        _run(self.clone, "config", "user.email", "t@example.com")
        _run(self.clone, "config", "user.name", "t")
        (self.clone / "a.txt").write_text("one")
        _run(self.clone, "add", "a.txt")
        _run(self.clone, "commit", "-q", "-m", "a")
        _run(self.clone, "push", "-q", "origin", "main")

    def push_branch(self, name: str) -> None:
        _run(self.clone, "push", "-q", "origin", f"main:refs/heads/{name}")

    @property
    def dir(self) -> str:
        return str(self.clone)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def fake_runner(result: CommandResult | None, calls: list[list[str]] | None = None):
    async def run(argv: Any, cwd: Any) -> CommandResult:
        if calls is not None:
            calls.append(list(argv))
        if result is None:
            await __import__("asyncio").sleep(60)
        assert result is not None
        return result

    return run


# ----------------------------------------------------------------------------------------- 7.1 remote reachable


async def test_remote_reachable_real_origin(repo: Repo) -> None:
    check = await remote_reachable_check(default_subprocess_runner, repo.dir)
    assert (check.status, check.group, check.name) == ("pass", "Git and code host", "Remote reachable")


async def test_remote_reachable_exit_two_passes(tmp_path: Path) -> None:
    check = await remote_reachable_check(fake_runner(CommandResult(2)), str(tmp_path))
    assert check.status == "pass"


async def test_remote_undefined_origin_fails_with_fix(tmp_path: Path) -> None:
    proc = await asyncio.create_subprocess_exec("git", "init", "-q", str(tmp_path))
    assert await proc.wait() == 0
    check = await remote_reachable_check(default_subprocess_runner, str(tmp_path))
    assert check.status == "fail"
    assert "git remote add origin" in check.fix


@pytest.mark.parametrize(
    "stderr",
    [
        "remote: Permission denied to other-account.\nfatal: unable to access 'https://x/': The requested URL returned error: 403",
        "fatal: Authentication failed for 'https://x/'",
        "git@github.com: Permission denied (publickey).",
        "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
    ],
)
async def test_remote_auth_failure_fails_without_stderr(stderr: str, tmp_path: Path) -> None:
    check = await remote_reachable_check(fake_runner(CommandResult(128, "", stderr)), str(tmp_path))
    assert check.status == "fail"
    assert check.fix
    assert "other-account" not in check.detail + check.fix
    assert "https://x" not in check.detail + check.fix


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: unable to access 'https://x/': Could not resolve host: github.com",
        "ssh: connect to host github.com port 22: Connection timed out",
        "ssh: connect to host x port 22: Connection refused",
        "fatal: unable to access: Network is unreachable",
    ],
)
async def test_remote_network_failure_warns(stderr: str, tmp_path: Path) -> None:
    check = await remote_reachable_check(fake_runner(CommandResult(128, "", stderr)), str(tmp_path))
    assert check.status == "warn"


async def test_remote_exit_124_warns(tmp_path: Path) -> None:
    check = await remote_reachable_check(fake_runner(CommandResult(124)), str(tmp_path))
    assert check.status == "warn"
    assert "timed out" in check.detail


async def test_remote_hanging_runner_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_GIT_TIMEOUT", 0.05)
    start = time.monotonic()
    check = await remote_reachable_check(fake_runner(None), str(tmp_path))
    assert check.status == "warn"
    assert time.monotonic() - start < 5


async def test_remote_unclassified_warns_and_git_missing_fails(tmp_path: Path) -> None:
    assert (await remote_reachable_check(fake_runner(CommandResult(1, "", "weird")), str(tmp_path))).status == "warn"
    missing = await remote_reachable_check(fake_runner(CommandResult(127)), str(tmp_path))
    assert (missing.status, bool(missing.fix)) == ("fail", True)


@pytest.mark.parametrize("stderr", ["fatal: Authentifizierung fehlgeschlagen", "weird", ""])
async def test_remote_unrecognized_exit_128_fails_not_warns(tmp_path: Path, stderr: str) -> None:
    check = await remote_reachable_check(fake_runner(CommandResult(128, "", stderr)), str(tmp_path))
    assert (check.status, bool(check.fix)) == ("fail", True)
    assert stderr not in check.detail or not stderr


async def test_remote_skips_when_repo_dir_unusable() -> None:
    calls: list[list[str]] = []
    for repo_dir in (None, "/nonexistent/path/xyz"):
        check = await remote_reachable_check(fake_runner(CommandResult(0), calls), repo_dir)
        assert check.status == "warn"
    assert calls == []


async def test_remote_uses_ls_remote_exit_code_origin(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    await remote_reachable_check(fake_runner(CommandResult(0), calls), str(tmp_path))
    assert calls == [["git", "-C", str(tmp_path), "ls-remote", "--exit-code", "origin"]]


# ----------------------------------------------------------------------------------------- 7.2 remote sisyphus


async def test_no_remote_sisyphus_passes(repo: Repo) -> None:
    repo.push_branch("sisyphus/eng-1-abcd1234")
    repo.push_branch("feature/sisyphus")
    assert (await no_remote_sisyphus_check(default_subprocess_runner, repo.dir)).status == "pass"


async def test_remote_sisyphus_branch_fails_naming_delete(repo: Repo) -> None:
    repo.push_branch("sisyphus")
    check = await no_remote_sisyphus_check(default_subprocess_runner, repo.dir)
    assert check.status == "fail"
    assert "git push origin --delete sisyphus" in check.fix


async def test_no_remote_sisyphus_query_failure_warns(tmp_path: Path) -> None:
    assert (await no_remote_sisyphus_check(fake_runner(CommandResult(128, "", "x")), str(tmp_path))).status == "warn"
    assert (await no_remote_sisyphus_check(fake_runner(CommandResult(124)), str(tmp_path))).status == "warn"


# ----------------------------------------------------------------------------------------- 7.3 stale ref


async def test_stale_ref_exact_match_fails(repo: Repo) -> None:
    repo.push_branch("sisyphus")
    _run(repo.clone, "fetch", "-q", "origin")
    check = await stale_origin_ref_check(default_subprocess_runner, repo.dir)
    assert check.status == "fail"
    assert "git remote prune origin" in check.fix


async def test_stale_ref_ignores_refs_under_sisyphus_slash(repo: Repo) -> None:
    repo.push_branch("sisyphus/eng-1-abcd1234")
    _run(repo.clone, "fetch", "-q", "origin")
    assert (await stale_origin_ref_check(default_subprocess_runner, repo.dir)).status == "pass"


async def test_stale_ref_none_passes_and_failure_warns(repo: Repo, tmp_path: Path) -> None:
    assert (await stale_origin_ref_check(default_subprocess_runner, repo.dir)).status == "pass"
    assert (await stale_origin_ref_check(fake_runner(CommandResult(128)), str(tmp_path))).status == "warn"


# ----------------------------------------------------------------------------------------- 7.4 base


async def test_base_exists_on_origin_passes(repo: Repo) -> None:
    check = await base_exists_check(default_subprocess_runner, repo.dir, None, None, None)
    assert check.status == "pass"
    assert "main" in check.detail
    assert "fallback" in check.detail


async def test_base_missing_fails_naming_base_and_source(repo: Repo) -> None:
    flag = await base_exists_check(default_subprocess_runner, repo.dir, "nope", "main", "main")
    assert (flag.status, "nope" in flag.detail, "--base" in flag.detail, "--base" in flag.fix) == (
        "fail",
        True,
        True,
        True,
    )
    cfg = await base_exists_check(default_subprocess_runner, repo.dir, None, "nope", "main")
    assert cfg.status == "fail"
    assert "[project].base_branch" in cfg.detail
    host = await base_exists_check(default_subprocess_runner, repo.dir, None, None, "nope")
    assert "host default branch" in host.detail
    fallback = await base_exists_check(default_subprocess_runner, repo.dir, None, None, None)
    assert fallback.status == "pass"


async def test_base_precedence_flag_config_host_main(tmp_path: Path) -> None:
    async def wanted(flag: str | None, configured: str | None, host: str | None) -> str:
        calls: list[list[str]] = []
        await base_exists_check(fake_runner(CommandResult(0, "", ""), calls), str(tmp_path), flag, configured, host)
        return calls[0][-1]

    assert await wanted("f", "c", "h") == "f"
    assert await wanted(None, "c", "h") == "c"
    assert await wanted(None, None, "h") == "h"
    assert await wanted(None, None, None) == "main"


async def test_base_substring_branch_is_not_a_match(tmp_path: Path) -> None:
    out = "abc\trefs/heads/feature/main\n"
    check = await base_exists_check(fake_runner(CommandResult(0, out)), str(tmp_path), None, None, None)
    assert check.status == "fail"


async def test_base_exit_two_fails_and_timeout_warns(tmp_path: Path) -> None:
    assert (await base_exists_check(fake_runner(CommandResult(2)), str(tmp_path), None, None, None)).status == "fail"
    assert (await base_exists_check(fake_runner(CommandResult(124)), str(tmp_path), None, None, None)).status == "warn"


# ----------------------------------------------------------------------------------------- hosts


ONE_ITEM = (object(),)


class FakeHost:
    """Just enough ``CodeHost``: session, repository, work_items."""

    def __init__(
        self,
        *,
        user: Any = "alice",
        default_branch: Any = "trunk",
        listing: Any = ONE_ITEM,
    ) -> None:
        self.user, self.default, self.listing = user, default_branch, listing
        self.list_calls: list[dict[str, str]] = []
        self.session = SimpleNamespace(current_user=self._current_user)
        self.repository = SimpleNamespace(current=self._current, default_branch=self._default_branch)
        self.work_items = SimpleNamespace(list_open=self._list_open)

    async def _current_user(self) -> str:
        await asyncio.sleep(0)
        if isinstance(self.user, BaseException):
            raise self.user
        return self.user

    async def _current(self) -> str:
        await asyncio.sleep(0)
        return "repo-ref"

    async def _default_branch(self, ref: Any) -> str:
        await asyncio.sleep(0)
        if isinstance(self.default, BaseException):
            raise self.default
        return self.default

    async def _list_open(self, ref: Any, **kwargs: str) -> Any:
        await asyncio.sleep(0)
        self.list_calls.append(kwargs)
        if isinstance(self.listing, BaseException):
            raise self.listing
        return self.listing[0:1] if kwargs.get("label") != "empty" and kwargs.get("assignee") != "empty" else ()


def make_ctx(
    tmp_path: Path,
    *,
    host: Any = None,
    factory: Any = None,
    project: ProjectConfig | None = None,
    work_item: WorkItemSource | None = None,
    base: str | None = None,
    runner: Any = default_subprocess_runner,
) -> tuple[CheckContext, list[int]]:
    built: list[int] = []

    def host_factory(_config: SisyphusConfig, _repo: Path) -> Any:
        built.append(1)
        return host

    services = Services(
        tracker=cast("Any", object()),
        agent_runner=cast("Any", object()),
        subprocess_runner=runner,
        host_factory=factory if factory is not None else host_factory,
    )
    cfg = SisyphusConfig(
        project=project or ProjectConfig(repo_dir=str(tmp_path)),
        source=SourceConfig(work_item=work_item),
    )
    return CheckContext(config=cfg, config_path=tmp_path / ".sisyphus.toml", services=services, base=base), built


def test_current_user_passes_with_login(tmp_path: Path) -> None:
    ctx, built = make_ctx(tmp_path, host=FakeHost())
    check = current_user_check(ctx)
    assert (check.status, check.name) == ("pass", "Session.current_user() works")
    assert "alice" in check.detail
    assert built == [1]


def test_host_built_once_across_checks(tmp_path: Path) -> None:
    ctx, built = make_ctx(tmp_path, host=FakeHost(), work_item=WorkItemSource(kind="host", pick_label="sisyphus"))
    current_user_check(ctx)
    probe_checks(ctx)
    probe_checks(ctx)
    assert built == [1]


def test_current_user_no_code_host_passes_without_building(tmp_path: Path) -> None:
    ctx, built = make_ctx(tmp_path, project=ProjectConfig(repo_dir=str(tmp_path), code_host=False))
    check = current_user_check(ctx)
    assert (check.status, check.detail) == ("pass", "no code host")
    assert built == []


@pytest.mark.parametrize(
    "message",
    [
        "[source.host] token_cmd failed (exit 3) or printed no token",
        "[source.host] name 'nope' is unknown",
        "needs a code host with the WorkItems capability",
    ],
)
def test_host_build_failure_fails_with_message_and_fix(tmp_path: Path, message: str) -> None:
    def factory(_c: Any, _r: Any) -> Any:
        raise ConfigError(message)

    ctx, _ = make_ctx(tmp_path, factory=factory)
    check = current_user_check(ctx)
    assert check.status == "fail"
    assert message in check.detail
    assert "[source.host]" in check.fix


def test_host_build_code_host_error_fails(tmp_path: Path) -> None:
    def factory(_c: Any, _r: Any) -> Any:
        raise CodeHostError("x")

    ctx, _ = make_ctx(tmp_path, factory=factory)
    assert current_user_check(ctx).status == "fail"


def test_host_build_timeout_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_HOST_TIMEOUT", 0.05)

    def slow(_c: Any, _r: Any) -> Any:
        time.sleep(1)

    ctx, _ = make_ctx(tmp_path, factory=slow)
    start = time.monotonic()
    assert current_user_check(ctx).status == "warn"
    assert time.monotonic() - start < 0.9


def test_token_cmd_timeout_message_warns(tmp_path: Path) -> None:
    def factory(_c: Any, _r: Any) -> Any:
        raise ConfigError("[source.host] token_cmd timed out")

    ctx, _ = make_ctx(tmp_path, factory=factory)
    assert current_user_check(ctx).status == "warn"


def test_no_host_factory_warns(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path)
    ctx.services.host_factory = None
    assert current_user_check(ctx).status == "warn"


def test_unexpected_build_exception_propagates_to_runner(tmp_path: Path) -> None:
    def factory(_c: Any, _r: Any) -> Any:
        raise KeyError("boom")

    ctx, _ = make_ctx(tmp_path, factory=factory)
    (result,) = doctor.run_checks([
        ("Git and code host", "Session.current_user() works", lambda: current_user_check(ctx))
    ])
    assert result.status == "fail"
    assert "KeyError" in result.detail


def test_current_user_auth_error_fails_without_message(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path, host=FakeHost(user=AuthenticationError("token ghp_SECRET")))
    check = current_user_check(ctx)
    assert check.status == "fail"
    assert "ghp_SECRET" not in check.detail + check.fix
    assert "token_cmd" in check.fix


def test_current_user_timeouts_and_errors_warn(tmp_path: Path) -> None:
    for exc in (CodeHostTimeoutError("t"), TimeoutError(), CodeHostError("x")):
        ctx, _ = make_ctx(tmp_path, host=FakeHost(user=exc))
        assert current_user_check(ctx).status == "warn"


def test_current_user_empty_login_fails(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path, host=FakeHost(user=" "))
    assert current_user_check(ctx).status == "fail"


# ----------------------------------------------------------------------------------------- 7.6 probe


def test_probe_label_and_assignee_pass(tmp_path: Path) -> None:
    host = FakeHost()
    ctx, _ = make_ctx(
        tmp_path, host=host, work_item=WorkItemSource(kind="github", pick_label="sisyphus", assignee="bob")
    )
    checks = probe_checks(ctx)
    assert [c.status for c in checks] == ["pass", "pass"]
    assert host.list_calls == [{"label": "sisyphus"}, {"assignee": "bob"}]


def test_probe_empty_result_is_warn_unknown_never_fail(tmp_path: Path) -> None:
    ctx, _ = make_ctx(
        tmp_path, host=FakeHost(), work_item=WorkItemSource(kind="host", pick_label="empty", assignee="empty")
    )
    checks = probe_checks(ctx)
    assert [c.status for c in checks] == ["warn", "warn"]
    assert all("unknown" in c.detail for c in checks)


def test_probe_default_work_item_uses_host(tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path, host=FakeHost())  # no [source.work_item]
    (check,) = probe_checks(ctx)
    assert check.status == "pass"
    assert "nothing to probe" in check.detail


@pytest.mark.parametrize("kind", ["linear", "file"])
def test_probe_not_used_for_other_kinds(tmp_path: Path, kind: str) -> None:
    ctx, built = make_ctx(tmp_path, host=FakeHost(), work_item=WorkItemSource(kind=kind, pick_label="x"))
    (check,) = probe_checks(ctx)
    assert (check.status, built) == ("pass", [])


def test_probe_no_code_host_passes(tmp_path: Path) -> None:
    ctx, built = make_ctx(tmp_path, project=ProjectConfig(repo_dir=str(tmp_path), code_host=False))
    (check,) = probe_checks(ctx)
    assert (check.status, check.detail, built) == ("pass", "no code host", [])


def test_probe_host_unavailable_warns(tmp_path: Path) -> None:
    def factory(_c: Any, _r: Any) -> Any:
        raise ConfigError("[source.host] bad")

    ctx, _ = make_ctx(tmp_path, factory=factory, work_item=WorkItemSource(kind="host", pick_label="x"))
    (check,) = probe_checks(ctx)
    assert check.status == "warn"


def test_probe_host_error_warns(tmp_path: Path) -> None:
    for exc in (CodeHostError("x"), CodeHostTimeoutError("t")):
        ctx, _ = make_ctx(tmp_path, host=FakeHost(listing=exc), work_item=WorkItemSource(kind="host", pick_label="x"))
        (check,) = probe_checks(ctx)
        assert check.status == "warn"


# ----------------------------------------------------------------------------------------- registration and wrappers


def test_registered_in_git_host_group() -> None:
    names = {n for g, n, _ in doctor._REGISTRY if g == "Git and code host"}
    assert names == {
        "Remote reachable",
        "No remote branch named sisyphus",
        "No stale origin/sisyphus ref",
        "Base branch exists on origin",
        "Session.current_user() works",
        "Pick label and assignee probe",
    }


def test_wrappers_against_real_origin(repo: Repo, tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path, host=FakeHost(default_branch="trunk"), project=ProjectConfig(repo_dir=repo.dir))
    assert cast("Check", check_remote_reachable(ctx)).status == "pass"
    assert cast("Check", check_no_remote_sisyphus(ctx)).status == "pass"
    assert cast("Check", check_stale_origin_ref(ctx)).status == "pass"
    assert cast("Check", check_current_user(ctx)).status == "pass"
    assert [c.status for c in cast("list[Check]", check_probe(ctx))] == ["pass"]
    # host default branch "trunk" does not exist on origin: fails naming its source
    base = cast("Check", check_base_exists(ctx))
    assert base.status == "fail"
    assert "host default branch" in base.detail


def test_base_wrapper_flag_wins_and_skips_host(repo: Repo, tmp_path: Path) -> None:
    ctx, built = make_ctx(tmp_path, host=FakeHost(), project=ProjectConfig(repo_dir=repo.dir), base="main")
    base = cast("Check", check_base_exists(ctx))
    assert (base.status, built) == ("pass", [])
    assert "--base flag" in base.detail


def test_base_wrapper_config_beats_host(repo: Repo, tmp_path: Path) -> None:
    ctx, built = make_ctx(tmp_path, host=FakeHost(), project=ProjectConfig(repo_dir=repo.dir, base_branch="main"))
    base = cast("Check", check_base_exists(ctx))
    assert (base.status, built) == ("pass", [])
    assert "[project].base_branch" in base.detail


def test_base_wrapper_host_default_then_main_fallback_with_note(repo: Repo, tmp_path: Path) -> None:
    ctx, _ = make_ctx(tmp_path, host=FakeHost(default_branch="main"), project=ProjectConfig(repo_dir=repo.dir))
    assert "host default branch" in cast("Check", check_base_exists(ctx)).detail
    ctx, _ = make_ctx(
        tmp_path, host=FakeHost(default_branch=CodeHostError("x")), project=ProjectConfig(repo_dir=repo.dir)
    )
    base = cast("Check", check_base_exists(ctx))
    assert (base.status, "fallback" in base.detail, "main is assumed" in base.detail) == ("pass", True, True)
    ctx, _ = make_ctx(
        tmp_path,
        project=ProjectConfig(repo_dir=repo.dir, code_host=False),
    )
    assert cast("Check", check_base_exists(ctx)).status == "pass"


def test_base_wrapper_host_unavailable_notes_fallback(repo: Repo, tmp_path: Path) -> None:
    def factory(_c: Any, _r: Any) -> Any:
        raise ConfigError("[source.host] bad")

    ctx, _ = make_ctx(tmp_path, factory=factory, project=ProjectConfig(repo_dir=repo.dir))
    base = cast("Check", check_base_exists(ctx))
    assert (base.status, "host unavailable" in base.detail) == ("pass", True)


def test_every_failing_check_has_fix(tmp_path: Path) -> None:
    # Check.__post_init__ enforces it; this documents the contract for the checks above.
    with pytest.raises(ValueError, match="must name a fix"):
        Check("Git and code host", "x", "fail", "d")
