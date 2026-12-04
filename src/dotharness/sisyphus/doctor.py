"""Foundation of ``sisyphus doctor``: the read-only ``Check`` model, registry, runner, ordering and formatting.

Pure functions apart from the module-level registry. Nothing here reads argv, the environment, stderr or tokens;
output is built only from :class:`Check` fields.
"""

# ruff: noqa: TRY003
from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from dotharness import backends
from dotharness.sisyphus.config import WORKSPACE_DIR_PLACEHOLDER
from dotharness.sisyphus.digest import DIGEST_PATH_PLACEHOLDERS
from dotharness.sisyphus.intake import BRIEF_PATH_PLACEHOLDERS
from dotharness.sisyphus.orchestrator import (
    SPF_CONFIG_NAME,
    OrchestratorError,
    read_build_commands,
    read_gate_entries,
    read_spf_config,
)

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


# --- Repo files group ----------------------------------------------------------------------------------------------

_REPO_FILES = "Repo files"
_SPF_NAME = "Spec-prism-flow config"
_GATE_NAME = "Gate commands"
_HYGIENE_NAME = "Config files untracked and unignored"
_GATE_KEYS = "build.commands / [[build.gate]]"
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_BUILTINS = frozenset({"cd", "export", "source", ".", "eval", "exec", "set", "unset", "alias", "ulimit", "umask"})


def _spf_path(repo_dir: str | None) -> Path | None:
    return Path(repo_dir).expanduser() / SPF_CONFIG_NAME if repo_dir else None


def spf_file_check(repo_dir: str | None) -> Check:
    """D-3: ``<repo_dir>/.spec-prism-flow.toml`` exists (FAIL if absent, stricter than ``run``) and parses."""
    path = _spf_path(repo_dir)
    if path is None:
        return Check(_REPO_FILES, _SPF_NAME, "fail", f"{_REPO_KEY} is not set", f"set {_REPO_KEY} in .sisyphus.toml")
    try:
        data = read_spf_config(path)
    except OrchestratorError as exc:
        return Check(_REPO_FILES, _SPF_NAME, "fail", str(exc), f"fix the TOML syntax of {path}")
    if data is None:
        return Check(
            _REPO_FILES,
            _SPF_NAME,
            "fail",
            f"{path} not found",
            f"create {SPF_CONFIG_NAME} in the repo root with build.commands or [[build.gate]]",
        )
    return Check(_REPO_FILES, _SPF_NAME, "pass", f"{path} exists and parses")


def _first_word_check(word: str, source: str, repo: Path, which: Callable[[str], str | None]) -> Check:
    """One gate first word. Relative paths resolve against the clone root (D-A2-1); no shell is assumed otherwise."""
    name = f"{_GATE_NAME}: {word}"
    if _ENV_ASSIGNMENT.match(word) or word in _SHELL_BUILTINS:
        return Check(
            _REPO_FILES,
            name,
            "warn",
            f"cannot verify '{word}' ({source}): env assignment or shell builtin; gates run without a shell",
        )
    if "/" in word:
        path = Path(word).expanduser()
        resolved = path if path.is_absolute() else repo / path
        if resolved.is_file() and os.access(resolved, os.X_OK):
            return Check(_REPO_FILES, name, "pass", f"{word} is executable (resolved against the clone root)")
        return Check(
            _REPO_FILES,
            name,
            "fail",
            f"{word} ({source}) is not an executable file under {repo} (gates actually run in the package directory)",
            f"fix the command in {source} of {SPF_CONFIG_NAME} or make {word} executable",
        )
    if which(word):
        return Check(_REPO_FILES, name, "pass", f"{word} found on PATH")
    return Check(
        _REPO_FILES,
        name,
        "fail",
        f"{word} ({source}) not found on PATH",
        f"install {word} or fix {source} in {SPF_CONFIG_NAME}",
    )


def gate_commands_checks(repo_dir: str | None, which: Callable[[str], str | None]) -> list[Check]:
    """D-7: the first word of every gate command resolves. Nothing is executed; targets and scripts are not checked."""
    path = _spf_path(repo_dir)
    none = [Check(_REPO_FILES, _GATE_NAME, "pass", "no gate commands")]
    if path is None:
        return none
    try:
        if read_spf_config(path) is None:
            return none
    except OrchestratorError:
        return [Check(_REPO_FILES, _GATE_NAME, "warn", f"skipped: see the '{_SPF_NAME}' check")]
    try:
        commands = read_build_commands(path) or []
        entries = read_gate_entries(path) or []
    except OrchestratorError as exc:
        return [Check(_REPO_FILES, _GATE_NAME, "fail", str(exc), f"fix {_GATE_KEYS} in {path}")]
    found: dict[str, str] = {}
    for command in commands:
        found.setdefault(command.split()[0], "build.commands")
    for entry in entries:
        words = entry.run.split()
        if words:
            found.setdefault(words[0], "[[build.gate]] run")
    if not found:
        return none
    return [_first_word_check(word, source, path.parent, which) for word, source in found.items()]


def _config_names(config_path: Path, repo: Path) -> list[str | None]:
    """Names to test: ``.sisyphus.toml`` as a path relative to the clone, or ``None`` when it lies outside it."""
    try:
        sisyphus = str(config_path.resolve().relative_to(repo.resolve()))
    except ValueError:
        sisyphus = None
    return [sisyphus, SPF_CONFIG_NAME, ".harness.toml"]


async def config_hygiene_checks(runner: SubprocessRunner, repo_dir: str | None, config_path: Path) -> list[Check]:
    """D-11: each config file is absent, tracked, or ignored; an untracked and unignored one would dirty the clone."""
    if not repo_dir:
        return [
            Check(_REPO_FILES, _HYGIENE_NAME, "fail", f"{_REPO_KEY} is not set", f"set {_REPO_KEY} in .sisyphus.toml")
        ]
    repo = Path(repo_dir).expanduser()
    out: list[Check] = []
    for name in _config_names(config_path, repo):
        label = f"{_HYGIENE_NAME}: {name or config_path.name}"
        if name is None:
            out.append(Check(_REPO_FILES, label, "pass", f"{config_path.name} is outside the clone"))
            continue
        if not (repo / name).exists():
            out.append(Check(_REPO_FILES, label, "pass", f"{name} absent"))
            continue
        try:
            out.append(await _hygiene_one(runner, repo, name, label))
        except _GitFailure as exc:
            out.append(replace(exc.check, group=_REPO_FILES, name=label))
    return out


async def _hygiene_one(runner: SubprocessRunner, repo: Path, name: str, label: str) -> Check:
    tracked = await _git(runner, label, repo, ["ls-files", "--error-unmatch", "--", name], allow_nonzero=True)
    if tracked.returncode == 0:
        return Check(_REPO_FILES, label, "pass", f"{name} is tracked")
    ignored = await _git(runner, label, repo, ["check-ignore", "-q", "--", name], allow_nonzero=True)
    if ignored.returncode == 0:
        return Check(_REPO_FILES, label, "pass", f"{name} is untracked and ignored")
    if ignored.returncode != 1:
        return Check(
            _REPO_FILES,
            label,
            "fail",
            f"git check-ignore failed (exit {ignored.returncode})",
            f"check that {_REPO_KEY} is a healthy git repo",
        )
    return Check(
        _REPO_FILES,
        label,
        "fail",
        f"{name} is untracked and not ignored, so it would dirty the clone",
        f"add '{name}' to .gitignore (or .git/info/exclude), or commit it",
    )


@register(_REPO_FILES, _SPF_NAME)
def check_spf_file(ctx: CheckContext) -> Check:
    return spf_file_check(ctx.config.project.repo_dir)


@register(_REPO_FILES, _GATE_NAME)
def check_gate_commands(ctx: CheckContext) -> list[Check]:
    return gate_commands_checks(ctx.config.project.repo_dir, ctx.services.which)


@register(_REPO_FILES, _HYGIENE_NAME)
def check_config_hygiene(ctx: CheckContext) -> list[Check]:
    return asyncio.run(
        config_hygiene_checks(ctx.services.subprocess_runner, ctx.config.project.repo_dir, ctx.config_path)
    )


# --- Tools and environment group -----------------------------------------------------------------------------------

_TOOLS = "Tools and environment"
_BACKEND_NAME = "Agent backend executable"
_LINEAR_KEY = "LINEAR_API_KEY"


def backend_executable_check(backend: str | None, which: Callable[[str], str | None]) -> Check:
    """D-A2-3: an unset backend checks the registry's default (its first registered backend)."""
    unset = not backend
    name = backend or backends.names()[0]
    note = " (backend unset; checking the default)" if unset else ""
    executable = backends.get(name).executable
    if which(executable):
        return Check(_TOOLS, _BACKEND_NAME, "pass", f"{executable} found on PATH for backend '{name}'{note}")
    return Check(
        _TOOLS,
        _BACKEND_NAME,
        "fail",
        f"{executable} (backend '{name}'{note}) not found on PATH",
        f"install {executable} or set [agent].backend to another backend in .sisyphus.toml",
    )


def git_gh_checks(no_code_host: bool, which: Callable[[str], str | None]) -> list[Check]:
    """``git`` is always required; ``gh`` unless ``[project] code_host = false``."""
    out = [
        Check(_TOOLS, "git executable", "pass", "git found on PATH")
        if which("git")
        else Check(_TOOLS, "git executable", "fail", "git not found on PATH", "install git or add it to PATH")
    ]
    if no_code_host:
        out.append(Check(_TOOLS, "gh executable", "pass", "no code host ([project] code_host = false)"))
    elif which("gh"):
        out.append(Check(_TOOLS, "gh executable", "pass", "gh found on PATH"))
    else:
        out.append(
            Check(
                _TOOLS,
                "gh executable",
                "fail",
                "gh not found on PATH",
                "install the GitHub CLI (gh) or set [project] code_host = false in .sisyphus.toml",
            )
        )
    return out


def linear_key_check(kind: str | None, env: Mapping[str, str]) -> Check:
    """D-A2-4: a PASS "not used" row when the source is not Linear. Never prints a value."""
    if kind != "linear":
        return Check(_TOOLS, _LINEAR_KEY, "pass", "not used ([source.work_item] kind is not 'linear')")
    if env.get(_LINEAR_KEY, "").strip():
        return Check(_TOOLS, _LINEAR_KEY, "pass", f"{_LINEAR_KEY} is set")
    return Check(
        _TOOLS,
        _LINEAR_KEY,
        "fail",
        f"{_LINEAR_KEY} is not set or empty",
        f"export {_LINEAR_KEY} in the environment that runs sisyphus",
    )


@register(_TOOLS, _BACKEND_NAME)
def check_backend_executable(ctx: CheckContext) -> Check:
    return backend_executable_check(ctx.config.agent.backend, ctx.services.which)


@register(_TOOLS, "git and gh")
def check_git_gh(ctx: CheckContext) -> list[Check]:
    return git_gh_checks(ctx.config.project.no_code_host, ctx.services.which)


@register(_TOOLS, _LINEAR_KEY)
def check_linear_key(ctx: CheckContext) -> Check:
    work_item = ctx.config.source.work_item
    return linear_key_check(work_item.kind if work_item else None, ctx.services.env)
