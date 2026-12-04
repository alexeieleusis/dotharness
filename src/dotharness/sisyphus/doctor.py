"""Foundation of ``sisyphus doctor``: the read-only ``Check`` model, registry, runner, ordering and formatting.

Pure functions apart from the module-level registry. Nothing here reads argv, the environment, stderr or tokens;
output is built only from :class:`Check` fields.
"""

# ruff: noqa: TRY003
from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from dotharness.sisyphus.config import WORKSPACE_DIR_PLACEHOLDER
from dotharness.sisyphus.digest import DIGEST_PATH_PLACEHOLDERS
from dotharness.sisyphus.intake import BRIEF_PATH_PLACEHOLDERS

if TYPE_CHECKING:
    from dotharness.sisyphus.cli import Services
    from dotharness.sisyphus.config import SisyphusConfig
    from dotharness.sisyphus.orchestrator import SubprocessRunner
    from dotharness.sisyphus.subproc import CommandResult

Status = Literal["pass", "fail", "warn"]

GROUP_ORDER = ("Config", "Repo files", "Git and code host", "Tools and environment")


@dataclass(frozen=True)
class Check:
    """One named read-only test result. ``fix`` is mandatory when ``status == "fail"``."""

    group: str
    name: str
    status: Status
    detail: str
    fix: str = ""

    def __post_init__(self) -> None:
        if self.status == "fail" and not self.fix:
            raise ValueError(f"failing check {self.group}/{self.name} must name a fix")


CheckFn = Callable[[], Check | Sequence[Check]]


@dataclass(frozen=True)
class CheckContext:
    """What a registered check receives. Injectable fakes (runner, which, env, host callables) live on ``services``."""

    config: SisyphusConfig
    config_path: Path
    services: Services
    base: str | None = None  # ``--base`` exactly as given; resolution is a later slice (D-14)


# A registered check takes the context; a bare zero-arg function is also accepted (it is called without context).
RegisteredFn = Callable[..., Check | Sequence[Check]]

# Registered (group, name, fn) in registration order; group/name label the synthetic FAIL if ``fn`` raises.
_REGISTRY: list[tuple[str, str, RegisteredFn]] = []


def register(group: str, name: str) -> Callable[[RegisteredFn], RegisteredFn]:
    """Decorator adding a check function to the registry; returns the function unchanged."""

    def decorator(fn: RegisteredFn) -> RegisteredFn:
        _REGISTRY.append((group, name, fn))
        return fn

    return decorator


def bind_context(ctx: CheckContext) -> list[tuple[str, str, CheckFn]]:
    """The registry as ``run_checks`` triples, each function called with ``ctx``."""
    return [(group, name, partial(fn, ctx)) for group, name, fn in _REGISTRY]


def _run_one(group: str, name: str, fn: CheckFn) -> list[Check]:
    try:
        result = fn()
    except Exception as exc:
        fn_name = getattr(fn, "__name__", name)
        return [
            Check(
                group=group,
                name=name,
                status="fail",
                detail=f"unexpected error: {type(exc).__name__}",
                fix=f"check function {fn_name} raised unexpectedly; re-run, and report a bug if it persists",
            )
        ]
    return [result] if isinstance(result, Check) else list(result)


def run_checks(checks: Sequence[tuple[str, str, CheckFn]] | None = None) -> list[Check]:
    """Run the registered checks (or the injected ``(group, name, fn)`` triples) in execution order."""
    out: list[Check] = []
    for group, name, fn in _REGISTRY if checks is None else checks:
        out.extend(_run_one(group, name, fn))
    return out


def _sort_key(check: Check) -> tuple[int, str, str]:
    try:
        idx = GROUP_ORDER.index(check.group)
    except ValueError:
        return (len(GROUP_ORDER), check.group, check.name)
    return (idx, "", check.name)


def sort_checks(checks: Sequence[Check]) -> list[Check]:
    """Sort by group order then name; unknown groups come last, alphabetically. Independent of input order."""
    return sorted(checks, key=_sort_key)


def format_line(check: Check) -> str:
    line = f"{check.status.upper()} {check.group}/{check.name}: {check.detail}"
    if check.status != "pass" and check.fix:
        line += f"\n  fix: {check.fix}"
    return line


def format_report(checks: Sequence[Check]) -> str:
    ordered = sort_checks(checks)
    counts = {s: sum(1 for c in ordered if c.status == s) for s in ("pass", "fail", "warn")}
    summary = f"{counts['pass']} passed, {counts['fail']} failed, {counts['warn']} warnings"
    return "\n".join([*(format_line(c) for c in ordered), summary])


def exit_code(checks: Sequence[Check]) -> int:
    """1 if any check failed, else 0; warnings never change it."""
    return 1 if any(c.status == "fail" for c in checks) else 0


# --- Config group checks -------------------------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"<[^<>]*>")
_BRIEF_KEY = "[project].brief_path_template"
_DIGEST_KEY = "[digest].path_template"
_WORKSPACE_KEY = "[project].workspace_dir"


@register("Config", "Config loads")
def check_config_loads(ctx: CheckContext) -> Check:
    return Check("Config", "Config loads", "pass", f"loaded {ctx.config_path}")


def _unknown_tokens(template: str, supported: Sequence[str]) -> list[str]:
    """Every ``<...>`` token outside ``supported``, in order of first appearance, deduplicated."""
    return list(dict.fromkeys(t for t in _TOKEN_RE.findall(template) if t not in supported))


def _check_template(
    name: str, key: str, template: str | None, supported: Sequence[str], workspace_dir: str | None
) -> Check:
    if not template:
        # Only the brief template can be unset; the digest template is defaulted by the loader.
        return Check(
            "Config",
            name,
            "warn",
            f"{key} is not set",
            f"set {key} in .sisyphus.toml; intake cannot resolve a brief path without it",
        )
    problems: list[str] = []
    fixes: list[str] = []
    unknown = _unknown_tokens(template, supported)
    if unknown:
        problems.append(f"{key} has unsupported token(s) {', '.join(unknown)}")
        fixes.append(f"use only {', '.join(supported)} in {key}")
    if WORKSPACE_DIR_PLACEHOLDER in template and not workspace_dir:
        problems.append(f"{key} uses {WORKSPACE_DIR_PLACEHOLDER} but {_WORKSPACE_KEY} is not set")
        fixes.append(f"set {_WORKSPACE_KEY} or remove {WORKSPACE_DIR_PLACEHOLDER} from {key}")
    if problems:
        return Check("Config", name, "fail", "; ".join(problems), "; ".join(fixes))
    return Check("Config", name, "pass", f"{key} is well-formed")


def template_checks(config: SisyphusConfig) -> list[Check]:
    """One check per template, brief first then digest, so a failure in one does not mask the other."""
    workspace_dir = config.project.workspace_dir
    return [
        _check_template(
            "Brief path template",
            _BRIEF_KEY,
            config.project.brief_path_template,
            BRIEF_PATH_PLACEHOLDERS,
            workspace_dir,
        ),
        _check_template(
            "Digest path template", _DIGEST_KEY, config.digest.path_template, DIGEST_PATH_PLACEHOLDERS, workspace_dir
        ),
    ]


@register("Config", "Template placeholders")
def check_template_placeholders(ctx: CheckContext) -> list[Check]:
    return template_checks(ctx.config)


def _workspace_unset_check() -> Check:
    """D-A1c-3: the brief says PASS "not set". Intake always needs workspace_dir; switch to FAIL here if that is decided."""
    return Check("Config", "workspace_dir", "pass", f"{_WORKSPACE_KEY} is not set")


def workspace_dir_check(workspace_dir: str | None) -> Check:
    if not workspace_dir:
        return _workspace_unset_check()
    path = Path(workspace_dir).expanduser()
    if not path.is_dir():
        return Check(
            "Config",
            "workspace_dir",
            "fail",
            f"{_WORKSPACE_KEY} {path} is missing or not a directory",
            f"create the directory {path} or fix {_WORKSPACE_KEY} in .sisyphus.toml",
        )
    if not os.access(path, os.W_OK | os.X_OK):
        return Check(
            "Config",
            "workspace_dir",
            "fail",
            f"{_WORKSPACE_KEY} {path} is not writable",
            f"make {path} writable (for example chmod u+rwx) or fix {_WORKSPACE_KEY} in .sisyphus.toml",
        )
    return Check("Config", "workspace_dir", "pass", f"{path} exists and is writable")


@register("Config", "workspace_dir")
def check_workspace_dir(ctx: CheckContext) -> Check:
    return workspace_dir_check(ctx.config.project.workspace_dir)


# --- Config group, git-based checks --------------------------------------------------------------------------------

_REPO_KEY = "[project].repo_dir"
_GIT_TIMEOUT = 10.0
_MAX_DIRTY_PATHS = 5  # O-1
_C1_NAME = "repo_dir is a git repo"
_C2_NAME = "repo_dir is clean"
_C3_NAME = "Branch is free"
_STATUS_PREFIX_LEN = 3
_EXIT_TIMEOUT = 124
_EXIT_NOT_FOUND = 127


class _GitFailure(Exception):
    """A git call timed out, was not found, or failed; ``check`` is the FAIL to report. Never carries argv or stderr."""

    def __init__(self, check: Check) -> None:
        super().__init__(check.detail)
        self.check = check


def _fail(name: str, detail: str, fix: str) -> Check:
    return Check("Config", name, "fail", detail, fix)


def _timeout_check(name: str) -> Check:
    return _fail(name, "git timed out after 10s", f"check that {_REPO_KEY} is on a responsive disk, then re-run")


def _git_failure(name: str, returncode: int) -> Check | None:
    """Map exit 124 and 127 to a fixed-detail FAIL; other exits are the caller's concern."""
    if returncode == _EXIT_TIMEOUT:
        return _timeout_check(name)
    if returncode == _EXIT_NOT_FOUND:
        return _fail(name, "git executable not found on PATH", "install git or add it to PATH")
    return None


async def _git(
    runner: SubprocessRunner, name: str, repo: Path, args: Sequence[str], *, allow_nonzero: bool = False
) -> CommandResult:
    """Run ``git -C <repo> <args>`` bounded to ``_GIT_TIMEOUT``; raise :class:`_GitFailure` on 124/127/other non-zero.

    The injected runner has no timeout parameter, so the bound is applied here; the real runner also kills on its own.
    """
    try:
        res = await asyncio.wait_for(runner(["git", "-C", str(repo), *args], None), timeout=_GIT_TIMEOUT)
    except TimeoutError:
        raise _GitFailure(_timeout_check(name)) from None
    mapped = _git_failure(name, res.returncode)
    if mapped is not None:
        raise _GitFailure(mapped)
    if res.returncode != 0 and not allow_nonzero:
        raise _GitFailure(
            _fail(
                name, f"git {args[0]} failed (exit {res.returncode})", f"check that {_REPO_KEY} is a healthy git repo"
            )
        )
    return res


async def repo_is_git_check(runner: SubprocessRunner, repo_dir: str | None) -> Check:
    """C1: ``repo_dir`` exists and is inside a git work tree. A missing directory never invokes git."""
    fix = f"set {_REPO_KEY} in .sisyphus.toml to the clone's directory (a git work tree)"
    if not repo_dir:
        return _fail(_C1_NAME, f"{_REPO_KEY} is not set", fix)
    path = Path(repo_dir).expanduser()
    if not path.is_dir():
        return _fail(_C1_NAME, f"{_REPO_KEY} {path} does not exist or is not a directory", fix)
    try:
        res = await _git(runner, _C1_NAME, path, ["rev-parse", "--is-inside-work-tree"], allow_nonzero=True)
    except _GitFailure as exc:
        return exc.check
    if res.returncode != 0 or res.stdout.strip() != "true":
        return _fail(_C1_NAME, f"{_REPO_KEY} {path} is not a git work tree", fix)
    return Check("Config", _C1_NAME, "pass", f"{path} is a git work tree")


def _skipped(name: str) -> Check:
    """O-2 default: a FAIL that points at C1 (A1a has no skip status)."""
    return _fail(
        name,
        f"skipped: see {_C1_NAME} check",
        f"fix the {_C1_NAME} check first ({_REPO_KEY} must be a git work tree)",
    )


def _porcelain_paths(stdout: str) -> list[str]:
    return [line[_STATUS_PREFIX_LEN:] for line in stdout.splitlines() if line.strip()]


async def repo_clean_check(runner: SubprocessRunner, repo_dir: str | None) -> Check:
    """C2: ``git status --porcelain --untracked-files=all`` (as the orchestrator) prints nothing."""
    if (await repo_is_git_check(runner, repo_dir)).status != "pass":
        return _skipped(_C2_NAME)
    path = Path(str(repo_dir)).expanduser()
    try:
        res = await _git(runner, _C2_NAME, path, ["status", "--porcelain", "--untracked-files=all"])
    except _GitFailure as exc:
        return exc.check
    if not res.stdout.strip():
        return Check("Config", _C2_NAME, "pass", f"{path} has no uncommitted or untracked files")
    paths = _porcelain_paths(res.stdout)
    shown = ", ".join(paths[:_MAX_DIRTY_PATHS])
    more = len(paths) - _MAX_DIRTY_PATHS
    listed = f"{shown} and {more} more" if more > 0 else shown
    return _fail(
        _C2_NAME,
        f"{_REPO_KEY} {path} has uncommitted or untracked files: {listed}",
        f"commit, stash or ignore them (run `git -C {path} status`) before a run",
    )


def _worktree_branches(stdout: str) -> list[tuple[str, str]]:
    """``(worktree path, branch name)`` for every ``git worktree list --porcelain`` block that has a branch."""
    out: list[tuple[str, str]] = []
    path = ""
    for line in stdout.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :]
        elif line.startswith("branch refs/heads/"):
            out.append((path, line[len("branch refs/heads/") :]))
    return out


def _real(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


async def branch_free_check(runner: SubprocessRunner, repo_dir: str | None) -> Check:
    """C3: the current branch is not checked out in another worktree; detached HEAD is a WARN."""
    if (await repo_is_git_check(runner, repo_dir)).status != "pass":
        return _skipped(_C3_NAME)
    path = Path(str(repo_dir)).expanduser()
    try:
        head = await _git(runner, _C3_NAME, path, ["symbolic-ref", "--short", "HEAD"], allow_nonzero=True)
        if head.returncode != 0:
            return Check(
                "Config",
                _C3_NAME,
                "warn",
                "HEAD is detached",
                f"check out a branch in {path} (git -C {path} switch <branch>) before a run",
            )
        branch = head.stdout.strip()
        listing = await _git(runner, _C3_NAME, path, ["worktree", "list", "--porcelain"])
    except _GitFailure as exc:
        return exc.check
    own = _real(path)
    for other, name in _worktree_branches(listing.stdout):
        if name == branch and _real(other) != own:
            return _fail(
                _C3_NAME,
                f"branch {branch} is already checked out in worktree {other}",
                f"run `git worktree remove {other}` or check out another branch in {path}",
            )
    return Check("Config", _C3_NAME, "pass", f"branch {branch} is not checked out in another worktree")


@register("Config", _C1_NAME)
def check_repo_is_git(ctx: CheckContext) -> Check:
    return asyncio.run(repo_is_git_check(ctx.services.subprocess_runner, ctx.config.project.repo_dir))


@register("Config", _C2_NAME)
def check_repo_clean(ctx: CheckContext) -> Check:
    return asyncio.run(repo_clean_check(ctx.services.subprocess_runner, ctx.config.project.repo_dir))


@register("Config", _C3_NAME)
def check_branch_free(ctx: CheckContext) -> Check:
    return asyncio.run(branch_free_check(ctx.services.subprocess_runner, ctx.config.project.repo_dir))
