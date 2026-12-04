"""Tests for the Tools and environment doctor checks (backend executable, git/gh, LINEAR_API_KEY)."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from dotharness import backends
from dotharness.sisyphus import doctor
from dotharness.sisyphus.config import AgentConfig, ProjectConfig, SisyphusConfig, SourceConfig, WorkItemSource
from dotharness.sisyphus.doctor import (
    Check,
    CheckContext,
    backend_executable_check,
    check_backend_executable,
    check_git_gh,
    check_linear_key,
    git_gh_checks,
    linear_key_check,
)

if TYPE_CHECKING:
    from pathlib import Path

    from dotharness.sisyphus.cli import Services


def _which(*found: str):
    return lambda word: f"/bin/{word}" if word in found else None


def test_backend_found() -> None:
    exe = backends.get("opencode").executable
    check = backend_executable_check("opencode", _which(exe))
    assert check.status == "pass"


def test_backend_missing_names_backend_and_key() -> None:
    check = backend_executable_check("opencode", _which())
    assert check.status == "fail"
    assert "opencode" in check.detail
    assert "[agent].backend" in check.fix


def test_backend_unset_checks_registry_default() -> None:
    default = backends.names()[0]
    exe = backends.get(default).executable
    ok = backend_executable_check(None, _which(exe))
    assert ok.status == "pass"
    assert "unset" in ok.detail
    bad = backend_executable_check(None, _which())
    assert bad.status == "fail"
    assert exe in bad.detail


def test_git_missing_fails() -> None:
    git, gh = git_gh_checks(no_code_host=False, which=_which("gh"))
    assert (git.status, gh.status) == ("fail", "pass")
    assert "git" in git.fix


def test_gh_missing_fails_with_code_host() -> None:
    git, gh = git_gh_checks(no_code_host=False, which=_which("git"))
    assert (git.status, gh.status) == ("pass", "fail")
    assert "code_host = false" in gh.fix


def test_gh_not_required_without_code_host() -> None:
    _git, gh = git_gh_checks(no_code_host=True, which=_which("git"))
    assert gh.status == "pass"
    assert "no code host" in gh.detail


def test_git_required_even_without_code_host() -> None:
    git, _gh = git_gh_checks(no_code_host=True, which=_which())
    assert git.status == "fail"


def test_linear_key_present_passes_without_value() -> None:
    check = linear_key_check("linear", {"LINEAR_API_KEY": "lin_secret_value"})
    assert check.status == "pass"
    assert "lin_secret_value" not in check.detail
    assert "LINEAR_API_KEY" in check.detail


def test_linear_key_missing_or_empty_fails() -> None:
    for env in ({}, {"LINEAR_API_KEY": ""}, {"LINEAR_API_KEY": "  "}):
        check = linear_key_check("linear", env)
        assert check.status == "fail"
        assert "LINEAR_API_KEY" in check.fix


def test_linear_key_not_used_for_other_kinds() -> None:
    for kind in (None, "file", "host", "github"):
        check = linear_key_check(kind, {})
        assert (check.status, check.detail.startswith("not used")) == ("pass", True)


def test_registered_in_tools_group() -> None:
    assert {n for g, n, _ in doctor._REGISTRY if g == "Tools and environment"} >= {
        "Agent backend executable",
        "git and gh",
        "LINEAR_API_KEY",
    }


def test_registered_wrappers(tmp_path: Path) -> None:
    services = cast(
        "Services",
        type("S", (), {"which": staticmethod(_which("git")), "env": {"LINEAR_API_KEY": "k"}})(),
    )
    cfg = SisyphusConfig(
        project=ProjectConfig(code_host=False),
        source=SourceConfig(work_item=WorkItemSource(kind="linear")),
        agent=AgentConfig(backend="claude"),
    )
    ctx = CheckContext(config=cfg, config_path=tmp_path / ".sisyphus.toml", services=services)
    assert cast("Check", check_backend_executable(ctx)).status == "fail"
    assert [c.status for c in cast("list[Check]", check_git_gh(ctx))] == ["pass", "pass"]
    assert cast("Check", check_linear_key(ctx)).status == "pass"
