"""Tests for the Repo files doctor checks (spf file, gate first words, config-file git hygiene)."""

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
    check_config_hygiene,
    check_gate_commands,
    check_spf_file,
    config_hygiene_checks,
    gate_commands_checks,
    spf_file_check,
)
from dotharness.sisyphus.subproc import CommandResult

if TYPE_CHECKING:
    from collections.abc import Sequence

    from dotharness.sisyphus.cli import Services

SPF = ".spec-prism-flow.toml"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)  # noqa: S607


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    path = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)  # noqa: S607
    subprocess.run(["git", "clone", "-q", str(origin), str(path)], check=True, capture_output=True)  # noqa: S607
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    (path / "a.txt").write_text("a")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-q", "-m", "a")
    return path


async def _real_runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    return CommandResult(proc.returncode or 0, out.decode(), err.decode())


def _which(*found: str):
    return lambda word: f"/bin/{word}" if word in found else None


# --- spf file -------------------------------------------------------------------------------------------------------


def test_spf_missing_fails_naming_file(tmp_path: Path) -> None:
    check = spf_file_check(str(tmp_path))
    assert check.status == "fail"
    assert SPF in check.detail
    assert SPF in check.fix


def test_spf_malformed_fails_with_message(tmp_path: Path) -> None:
    (tmp_path / SPF).write_text("build = [")
    check = spf_file_check(str(tmp_path))
    assert check.status == "fail"
    assert "cannot read" in check.detail
    assert SPF in check.detail


def test_spf_valid_passes(tmp_path: Path) -> None:
    (tmp_path / SPF).write_text('[build]\ncommands = ["make test"]\n')
    assert spf_file_check(str(tmp_path)).status == "pass"


def test_spf_repo_dir_unset_fails() -> None:
    check = spf_file_check(None)
    assert check.status == "fail"
    assert "repo_dir" in check.fix


# --- gate commands --------------------------------------------------------------------------------------------------


def _write(repo: Path, text: str) -> None:
    (repo / SPF).write_text(text)


def test_gate_no_file_no_commands(tmp_path: Path) -> None:
    [check] = gate_commands_checks(str(tmp_path), _which())
    assert (check.status, check.detail) == ("pass", "no gate commands")


def test_gate_file_without_commands(tmp_path: Path) -> None:
    _write(tmp_path, "[build]\n")
    [check] = gate_commands_checks(str(tmp_path), _which())
    assert check.detail == "no gate commands"


def test_gate_commands_and_entries_resolved(tmp_path: Path) -> None:
    _write(tmp_path, '[build]\ncommands = ["uv run pytest", "make check"]\n[[build.gate]]\nrun = "pnpm test"\n')
    checks = gate_commands_checks(str(tmp_path), _which("uv", "make"))
    by_name = {c.name: c for c in checks}
    assert by_name["Gate commands: uv"].status == "pass"
    assert by_name["Gate commands: make"].status == "pass"
    missing = by_name["Gate commands: pnpm"]
    assert missing.status == "fail"
    assert "pnpm" in missing.detail
    assert "[[build.gate]]" in missing.detail
    assert "pnpm" in missing.fix
    assert SPF in missing.fix


def test_gate_missing_names_build_commands_key(tmp_path: Path) -> None:
    _write(tmp_path, '[build]\ncommands = ["nosuch --x"]\n')
    [check] = gate_commands_checks(str(tmp_path), _which())
    assert check.status == "fail"
    assert "build.commands" in check.detail


def test_gate_dedupes_first_words(tmp_path: Path) -> None:
    _write(tmp_path, '[build]\ncommands = ["uv a", "uv b"]\n')
    assert len(gate_commands_checks(str(tmp_path), _which("uv"))) == 1


def test_gate_relative_path_resolves_against_clone_root(tmp_path: Path) -> None:
    script = tmp_path / "scripts" / "x.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    _write(tmp_path, '[build]\ncommands = ["./scripts/x.sh", "./scripts/missing.sh"]\n')
    ok, bad = gate_commands_checks(str(tmp_path), _which())
    assert ok.status == "warn"  # package directory unknown until a run
    assert bad.status == "fail"
    assert "package directory" in bad.detail


def test_gate_package_scoped_script_only_at_root_fails(tmp_path: Path) -> None:
    script = tmp_path / "scripts" / "lint.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    (tmp_path / "web").mkdir()
    _write(tmp_path, '[[build.gate]]\nrun = "./scripts/lint.sh"\npackages = ["web"]\n')
    [check] = gate_commands_checks(str(tmp_path), _which())
    assert check.status == "fail"
    assert "web" in check.detail


def test_gate_package_scoped_script_in_package_passes(tmp_path: Path) -> None:
    script = tmp_path / "web" / "scripts" / "lint.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    _write(tmp_path, '[[build.gate]]\nrun = "./scripts/lint.sh"\npackages = ["web"]\n')
    [check] = gate_commands_checks(str(tmp_path), _which())
    assert check.status == "pass"


def test_gate_relative_path_not_executable_fails(tmp_path: Path) -> None:
    script = tmp_path / "x.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o644)
    _write(tmp_path, '[build]\ncommands = ["./x.sh"]\n')
    [check] = gate_commands_checks(str(tmp_path), _which())
    assert check.status == "fail"


@pytest.mark.parametrize("command", ["FOO=bar make test", "cd sub", "export X=1"])
def test_gate_env_assignment_and_builtin_warn(tmp_path: Path, command: str) -> None:
    _write(tmp_path, f'[build]\ncommands = ["{command}"]\n')
    [check] = gate_commands_checks(str(tmp_path), _which())
    assert check.status == "warn"
    assert "cannot verify" in check.detail


def test_gate_malformed_spf_skipped_with_warn(tmp_path: Path) -> None:
    _write(tmp_path, "build = [")
    [check] = gate_commands_checks(str(tmp_path), _which())
    assert check.status == "warn"


def test_gate_invalid_commands_type_fails(tmp_path: Path) -> None:
    _write(tmp_path, "[build]\ncommands = 3\n")
    [check] = gate_commands_checks(str(tmp_path), _which())
    assert check.status == "fail"
    assert "build.commands" in check.detail


def test_gate_does_not_execute(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    _write(tmp_path, f'[build]\ncommands = ["touch {marker}"]\n')
    gate_commands_checks(str(tmp_path), _which("touch"))
    assert not marker.exists()


# --- config hygiene -------------------------------------------------------------------------------------------------


def _hygiene(clone: Path, config_path: Path | None = None) -> dict[str, Check]:
    checks = asyncio.run(config_hygiene_checks(_real_runner, str(clone), config_path or clone / ".sisyphus.toml"))
    return {c.name.split(": ", 1)[1]: c for c in checks}


def test_hygiene_all_absent(clone: Path) -> None:
    result = _hygiene(clone)
    assert {c.status for c in result.values()} == {"pass"}
    assert all("absent" in c.detail for c in result.values())


def test_hygiene_untracked_unignored_fails(clone: Path) -> None:
    (clone / SPF).write_text("")
    check = _hygiene(clone)[SPF]
    assert check.status == "fail"
    assert ".gitignore" in check.fix
    assert SPF in check.fix


def test_hygiene_tracked_passes(clone: Path) -> None:
    (clone / SPF).write_text("")
    _git(clone, "add", SPF)
    assert _hygiene(clone)[SPF].status == "pass"


def test_hygiene_ignored_passes(clone: Path) -> None:
    (clone / SPF).write_text("")
    (clone / ".gitignore").write_text(f"{SPF}\n")
    assert _hygiene(clone)[SPF].status == "pass"


def test_hygiene_harness_toml_checked(clone: Path) -> None:
    (clone / ".harness.toml").write_text("")
    assert _hygiene(clone)[".harness.toml"].status == "fail"


def test_hygiene_sisyphus_toml_inside_clone(clone: Path) -> None:
    (clone / ".sisyphus.toml").write_text("")
    assert _hygiene(clone)[".sisyphus.toml"].status == "fail"


def test_hygiene_sisyphus_toml_outside_clone(clone: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere" / "cfg.toml"
    outside.parent.mkdir()
    outside.write_text("")
    check = next(iter(_hygiene(clone, outside).values()))
    assert (check.status, "outside the clone" in check.detail) == ("pass", True)


@pytest.mark.parametrize(("code", "text"), [(124, "timed out"), (127, "not found")])
def test_hygiene_git_timeout_and_missing(clone: Path, code: int, text: str) -> None:
    (clone / SPF).write_text("")

    async def runner(_argv: Sequence[str], _cwd: Path | None) -> CommandResult:  # NOSONAR python:S7503 - async stub
        return CommandResult(code, "", "secret stderr")

    checks = asyncio.run(config_hygiene_checks(runner, str(clone), clone / ".sisyphus.toml"))
    bad = next(c for c in checks if SPF in c.name)
    assert bad.status == "fail"
    assert text in bad.detail
    assert "secret" not in bad.detail
    assert bad.group == "Repo files"


def test_hygiene_repo_dir_unset_fails(tmp_path: Path) -> None:
    [check] = asyncio.run(config_hygiene_checks(_real_runner, None, tmp_path / "c.toml"))
    assert check.status == "fail"


# --- registration and wrappers --------------------------------------------------------------------------------------


def test_registered_in_repo_files_group() -> None:
    names = {(g, n) for g, n, _ in doctor._REGISTRY if g == "Repo files"}
    assert len(names) == 3


def test_registered_wrappers_use_services(clone: Path) -> None:
    (clone / SPF).write_text('[build]\ncommands = ["uv x"]\n')
    services = cast(
        "Services",
        type("S", (), {"subprocess_runner": staticmethod(_real_runner), "which": staticmethod(_which("uv"))})(),
    )
    cfg = SisyphusConfig(project=ProjectConfig(repo_dir=str(clone)))
    ctx = CheckContext(config=cfg, config_path=clone / ".sisyphus.toml", services=services)
    assert cast("Check", check_spf_file(ctx)).status == "pass"
    assert [c.status for c in cast("list[Check]", check_gate_commands(ctx))] == ["pass"]
    hygiene = cast("list[Check]", check_config_hygiene(ctx))
    assert [c.status for c in hygiene if SPF in c.name] == ["fail"]
