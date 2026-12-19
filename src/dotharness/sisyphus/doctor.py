"""Foundation of ``sisyphus doctor``: the read-only ``Check`` model, registry, runner, ordering and formatting.

Pure functions apart from the module-level registry. Nothing here reads argv, the environment, stderr or tokens;
output is built only from :class:`Check` fields.
"""

# ruff: noqa: TRY003
from __future__ import annotations

import asyncio
import os
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from dotharness import backends
from dotharness.code_host.errors import AuthenticationError, CodeHostError, CodeHostTimeoutError
from dotharness.sisyphus.cli_rules import (
    BASE_SOURCE_CONFIG,
    BASE_SOURCE_FLAG,
    BASE_SOURCE_HOST,
    _resolve_base,
)
from dotharness.sisyphus.config import WORKSPACE_DIR_PLACEHOLDER, ConfigError, uses_host_items
from dotharness.sisyphus.digest import DIGEST_PATH_PLACEHOLDERS
from dotharness.sisyphus.intake import BRIEF_PATH_PLACEHOLDERS
from dotharness.sisyphus.orchestrator import (
    SPF_CONFIG_NAME,
    OrchestratorError,
    read_build_commands,
    read_gate_entries,
    read_spf_config,
)
from dotharness.sisyphus.pick import HostRepository
from dotharness.sisyphus.subproc import GitRun, run_git

if TYPE_CHECKING:
    from dotharness.code_host import CodeHost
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
    base: str | None = None  # ``--base`` exactly as given; the Git and code host group resolves it (D-14)
    # Per-invocation memo shared by the checks of one run (the code host is built once, so ``token_cmd`` runs once).
    cache: dict[str, Any] = field(default_factory=dict, compare=False)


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
_GIT_NOT_FOUND = "git executable not found on PATH"
_INSTALL_GIT_HINT = "install git or add it to PATH"


class _GitFailure(Exception):
    """A git call timed out, was not found, or failed; ``check`` is the FAIL to report. Never carries argv or stderr."""

    def __init__(self, check: Check) -> None:
        super().__init__(check.detail)
        self.check = check


def _fail(name: str, detail: str, fix: str) -> Check:
    return Check("Config", name, "fail", detail, fix)


def _timeout_check(name: str) -> Check:
    return _fail(name, "git timed out after 10s", f"check that {_REPO_KEY} is on a responsive disk, then re-run")


async def _bounded_git(runner: SubprocessRunner, repo: Path, args: Sequence[str]) -> GitRun:
    """Run git via :func:`run_git` under a ``_GIT_TIMEOUT`` deadline; a missed deadline is ``timed_out``."""
    try:
        async with asyncio.timeout(_GIT_TIMEOUT):
            return await run_git(runner, repo, args)
    except TimeoutError:
        return GitRun("timed_out")


async def _git(
    runner: SubprocessRunner, name: str, repo: Path, args: Sequence[str], *, allow_nonzero: bool = False
) -> CommandResult:
    """Run ``git -C <repo> <args>`` bounded to ``_GIT_TIMEOUT``; raise :class:`_GitFailure` on timeout, not found or failure."""
    run = await _bounded_git(runner, repo, args)
    if run.outcome == "timed_out":
        raise _GitFailure(_timeout_check(name))
    if run.outcome == "not_found":
        raise _GitFailure(_fail(name, _GIT_NOT_FOUND, _INSTALL_GIT_HINT))
    res = run.result
    # only a timeout leaves it unset, handled above
    assert res is not None  # noqa: S101
    if run.outcome == "failed" and not allow_nonzero:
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
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=", re.ASCII)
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


def _relative_word_check(word: str, source: str, name: str, repo: Path, dirs: tuple[Path, ...] | None) -> Check:
    """A path word. Gates run un-shelled in the package directory, not the clone root.

    ``dirs`` are the package directories the entry is scoped to; ``None`` means they depend on the changed files.
    """
    path = Path(word).expanduser()

    def runnable(base: Path) -> bool:
        resolved = path if path.is_absolute() else base / path
        return resolved.is_file() and os.access(resolved, os.X_OK)

    if dirs is None:
        if runnable(repo):
            return Check(
                _REPO_FILES,
                name,
                "warn",
                f"{word} ({source}) is executable under the clone root, but the gate runs in the touched package "
                "directory, which is not known until a run",
                f"use an absolute path or scope the entry with packages = [...] in {SPF_CONFIG_NAME}",
            )
    else:
        missing = [str(d) for d in dirs if not runnable(d)]
        if not missing:
            return Check(_REPO_FILES, name, "pass", f"{word} is executable in {', '.join(str(d) for d in dirs)}")
        return Check(
            _REPO_FILES,
            name,
            "fail",
            f"{word} ({source}) is not an executable file in the package directory {', '.join(missing)}",
            f"fix the command in {source} of {SPF_CONFIG_NAME} or make {word} executable there",
        )
    return Check(
        _REPO_FILES,
        name,
        "fail",
        f"{word} ({source}) is not an executable file under {repo} (gates actually run in the package directory)",
        f"fix the command in {source} of {SPF_CONFIG_NAME} or make {word} executable",
    )


def _first_word_check(
    word: str,
    source: str,
    repo: Path,
    which: Callable[[str], str | None],
    dirs: tuple[Path, ...] | None = None,
) -> Check:
    """One gate first word. Paths resolve against the entry's package directories; no shell is assumed otherwise."""
    name = f"{_GATE_NAME}: {word}"
    if _ENV_ASSIGNMENT.match(word) or word in _SHELL_BUILTINS:
        return Check(
            _REPO_FILES,
            name,
            "warn",
            f"cannot verify '{word}' ({source}): env assignment or shell builtin; gates run without a shell",
        )
    if "/" in word:
        return _relative_word_check(word, source, name, repo, dirs)
    if which(word):
        return Check(_REPO_FILES, name, "pass", f"{word} found on PATH")
    return Check(
        _REPO_FILES,
        name,
        "fail",
        f"{word} ({source}) not found on PATH",
        f"install {word} or fix {source} in {SPF_CONFIG_NAME}",
    )


def _merge_dirs(old: tuple[Path, ...] | None, new: tuple[Path, ...] | None) -> tuple[Path, ...] | None:
    """Union of package directories; ``None`` (undeterminable) absorbs everything."""
    if old is None or new is None:
        return None
    return tuple(dict.fromkeys((*old, *new)))


def _collect_gate_words(
    commands: Sequence[str], entries: Sequence[Any], root: Path
) -> dict[str, tuple[str, tuple[Path, ...] | None]]:
    """First word of every gate command mapped to ``(source, package dirs)``; repeats merge their directories."""
    found: dict[str, tuple[str, tuple[Path, ...] | None]] = {}

    def add(word: str, source: str, dirs: tuple[Path, ...] | None) -> None:
        prev = found.get(word)
        found[word] = (source, dirs) if prev is None else (prev[0], _merge_dirs(prev[1], dirs))

    for command in commands:
        add(command.split()[0], "build.commands", None)
    for entry in entries:
        words = entry.run.split()
        if words:
            dirs = None if entry.packages is None else tuple(root / pkg for pkg in entry.packages)
            add(words[0], "[[build.gate]] run", dirs)
    return found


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
    root = path.parent
    found = _collect_gate_words(commands, entries, root)
    if not found:
        return none
    return [_first_word_check(word, source, root, which, dirs) for word, (source, dirs) in found.items()]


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
_GH_NAME = "gh executable"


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
        else Check(_TOOLS, "git executable", "fail", "git not found on PATH", _INSTALL_GIT_HINT)
    ]
    if no_code_host:
        out.append(Check(_TOOLS, _GH_NAME, "pass", "no code host ([project] code_host = false)"))
    elif which("gh"):
        out.append(Check(_TOOLS, _GH_NAME, "pass", "gh found on PATH"))
    else:
        out.append(
            Check(
                _TOOLS,
                _GH_NAME,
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


# --- Git and code host group ---------------------------------------------------------------------------------------

_GIT_HOST = "Git and code host"
_REMOTE_NAME = "Remote reachable"
_NO_SISYPHUS_NAME = "No remote branch named sisyphus"
_STALE_NAME = "No stale origin/sisyphus ref"
_BASE_NAME = "Base branch exists on origin"
_USER_NAME = "Session.current_user() works"
_PROBE_NAME = "Pick label and assignee probe"
_HOST_TIMEOUT = 10.0
_EXIT_NO_MATCH = 2
_EXIT_GIT_FATAL = 128
_NO_HOST = "no code host"

# O-2: stderr substrings (lower case) that classify a failed ``ls-remote``. stderr itself is never printed.
# Network substrings are tested first: a DNS failure also says "unable to access".
_NETWORK_MARKERS = (
    "could not resolve host",
    "could not resolve hostname",
    "name or service not known",
    "temporary failure in name resolution",
    "connection timed out",
    "operation timed out",
    "connection refused",
    "network is unreachable",
    "could not connect",
    "failed to connect",
    "connection reset",
)
_AUTH_MARKERS = (
    "authentication failed",
    "permission denied",
    "could not read username",
    "could not read password",
    "terminal prompts disabled",
    "access denied",
    "invalid credentials",
    "repository not found",
    "requested url returned error: 403",
    "requested url returned error: 401",
    "publickey",
)
_UNDEFINED_MARKERS = ("does not appear to be a git repository", "no such remote", "no path specified")


def _git_host(name: str, status: Status, detail: str, fix: str = "") -> Check:
    return Check(_GIT_HOST, name, status, detail, fix)


def _classify_remote_failure(stderr: str) -> str:
    """One of ``network``, ``auth``, ``undefined`` or ``other`` from the (never printed) stderr text."""
    text = stderr.lower()
    for kind, markers in (("network", _NETWORK_MARKERS), ("auth", _AUTH_MARKERS), ("undefined", _UNDEFINED_MARKERS)):
        if any(marker in text for marker in markers):
            return kind
    return "other"


def _repo_path(repo_dir: str | None) -> Path | None:
    if not repo_dir:
        return None
    path = Path(repo_dir).expanduser()
    return path if path.is_dir() else None


def _skipped_no_repo(name: str) -> Check:
    return _git_host(name, "warn", f"skipped: {_REPO_KEY} is not a usable directory (see the Config checks)")


def _heads(stdout: str) -> set[str]:
    return {parts[1] for line in stdout.splitlines() if len(parts := line.split("\t", 1)) == 2}


def _unquerable(name: str, run: GitRun) -> Check:
    """WARN for a read of origin that failed for a reason other than the answer (never prints stderr)."""
    res = run.result
    if run.outcome == "timed_out":
        cause = "timed out after 10s"
    elif run.outcome == "not_found":
        cause = _GIT_NOT_FOUND
    else:
        # only a timeout leaves it unset
        assert res is not None  # noqa: S101
        cause = f"{_classify_remote_failure(res.stderr)} problem, exit {res.returncode}; see {_REMOTE_NAME}"
    return _git_host(name, "warn", f"could not query origin: {cause}")


async def remote_reachable_check(runner: SubprocessRunner, repo_dir: str | None) -> Check:
    """7.1: ``git ls-remote --exit-code origin``; exit 0 or 2 passes."""
    repo = _repo_path(repo_dir)
    if repo is None:
        return _skipped_no_repo(_REMOTE_NAME)
    run = await _bounded_git(runner, repo, ["ls-remote", "--exit-code", "origin"])
    if run.outcome == "timed_out":
        return _git_host(_REMOTE_NAME, "warn", "origin did not answer within 10s (timed out)")
    if run.outcome == "not_found":
        return _git_host(_REMOTE_NAME, "fail", _GIT_NOT_FOUND, _INSTALL_GIT_HINT)
    res = run.result
    # only a timeout leaves it unset
    assert res is not None  # noqa: S101
    if res.returncode in (0, _EXIT_NO_MATCH):
        return _git_host(_REMOTE_NAME, "pass", "origin answered")
    kind = _classify_remote_failure(res.stderr)
    if kind == "network":
        return _git_host(_REMOTE_NAME, "warn", f"origin is unreachable (network error, exit {res.returncode})")
    if kind == "auth":
        return _git_host(
            _REMOTE_NAME,
            "fail",
            f"origin rejected the credentials (authentication or permission error, exit {res.returncode})",
            "run `git remote -v` and check your code host login: switch to the account that can push to origin",
        )
    if kind == "undefined":
        return _git_host(
            _REMOTE_NAME,
            "fail",
            "remote origin is not defined or is not a git repository",
            f"run `git remote add origin <url>` (or `git remote set-url origin <url>`) in {repo}",
        )
    if res.returncode == _EXIT_GIT_FATAL:
        # git localizes stderr, so an unmatched exit 128 may still be an auth failure (wrong account); never WARN it.
        return _git_host(
            _REMOTE_NAME,
            "fail",
            f"origin could not be read (git fatal error, unrecognized message, exit {res.returncode})",
            f"run `git -C {repo} ls-remote origin` with LC_ALL=C to see the error, and check your code host login",
        )
    return _git_host(_REMOTE_NAME, "warn", f"origin could not be read (unclassified error, exit {res.returncode})")


async def no_remote_sisyphus_check(runner: SubprocessRunner, repo_dir: str | None) -> Check:
    """7.2: no remote branch named exactly ``sisyphus`` (it blocks ``sisyphus/<slug>`` pushes)."""
    repo = _repo_path(repo_dir)
    if repo is None:
        return _skipped_no_repo(_NO_SISYPHUS_NAME)
    run = await _bounded_git(runner, repo, ["ls-remote", "--heads", "origin", "sisyphus"])
    res = run.result
    if run.outcome != "ok" or res is None:
        return _unquerable(_NO_SISYPHUS_NAME, run)
    if "refs/heads/sisyphus" in _heads(res.stdout):
        return _git_host(
            _NO_SISYPHUS_NAME,
            "fail",
            "origin has a branch named sisyphus, which blocks pushes to sisyphus/<slug>-<8 hex> (BRANCH_PREFIX)",
            "delete the remote branch: `git push origin --delete sisyphus`",
        )
    return _git_host(_NO_SISYPHUS_NAME, "pass", "origin has no branch named sisyphus")


async def stale_origin_ref_check(runner: SubprocessRunner, repo_dir: str | None) -> Check:
    """7.3: no local ``refs/remotes/origin/sisyphus`` (refs under ``origin/sisyphus/`` do not count)."""
    repo = _repo_path(repo_dir)
    if repo is None:
        return _skipped_no_repo(_STALE_NAME)
    run = await _bounded_git(runner, repo, ["for-each-ref", "--format=%(refname)", "refs/remotes/origin/sisyphus"])
    res = run.result
    if run.outcome != "ok" or res is None:
        return _unquerable(_STALE_NAME, run)
    if "refs/remotes/origin/sisyphus" in {line.strip() for line in res.stdout.splitlines()}:
        return _git_host(
            _STALE_NAME,
            "fail",
            "the local ref refs/remotes/origin/sisyphus exists and blocks fetching origin/sisyphus/...",
            f"run `git remote prune origin` in {repo}",
        )
    return _git_host(_STALE_NAME, "pass", "no local refs/remotes/origin/sisyphus ref")


_SOURCE_LABELS = {
    BASE_SOURCE_FLAG: "--base flag",
    BASE_SOURCE_CONFIG: "[project].base_branch",
    BASE_SOURCE_HOST: "host default branch",
}


def _source_label(source: str) -> str:
    return _SOURCE_LABELS.get(source, "fallback default")


def _base_fix(source: str, base: str) -> str:
    if source == BASE_SOURCE_FLAG:
        return f"pass an existing branch with --base, or push {base} to origin"
    if source == BASE_SOURCE_CONFIG:
        return f"fix [project].base_branch in .sisyphus.toml, or push {base} to origin"
    return f"set [project].base_branch in .sisyphus.toml to an existing branch, or push {base} to origin"


async def base_exists_check(
    runner: SubprocessRunner, repo_dir: str | None, flag: str | None, configured: str | None, default_branch: str | None
) -> Check:
    """7.4: the resolved base (D-14: flag, config, host default, ``main``) exists on origin."""
    base, source = _resolve_base(flag, configured, default_branch)
    repo = _repo_path(repo_dir)
    if repo is None:
        return _skipped_no_repo(_BASE_NAME)
    run = await _bounded_git(runner, repo, ["ls-remote", "--exit-code", "--heads", "origin", base])
    res = run.result
    where = f"{base} ({_source_label(source)})"
    if res is not None and res.returncode in (0, _EXIT_NO_MATCH):
        present = res.returncode == 0 and f"refs/heads/{base}" in _heads(res.stdout)
        if present:
            return _git_host(_BASE_NAME, "pass", f"{where} exists on origin")
        return _git_host(_BASE_NAME, "fail", f"{where} does not exist on origin", _base_fix(source, base))
    return _unquerable(_BASE_NAME, run)


# -- the code host: built once per doctor invocation, every call bounded to 10 s --


@dataclass(frozen=True)
class _HostState:
    """The memoized host build: a host, or why there is none (``status`` ``fail`` or ``warn``)."""

    host: CodeHost | None
    status: Status = "pass"
    detail: str = ""
    fix: str = ""


def _call_bounded(fn: Callable[[], Any], timeout: float) -> Any:
    """Run ``fn`` in a daemon thread and wait at most ``timeout`` seconds; raises ``TimeoutError`` if it is still running."""
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except Exception as exc:
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError
    if "error" in box:
        raise box["error"]
    return box["value"]


def _build_host(ctx: CheckContext) -> _HostState:
    """O-1: the sync ``create_host`` (via ``Services.host_factory``) called from this sync path under a 10 s bound."""
    factory = ctx.services.host_factory
    if factory is None:
        return _HostState(None, "warn", "no code host session is available to doctor")
    repo_dir = Path(ctx.config.project.repo_dir or ".").expanduser()
    try:
        host = _call_bounded(lambda: factory(ctx.config, repo_dir), _HOST_TIMEOUT)
    except TimeoutError:
        return _HostState(None, "warn", "building the code host timed out after 10s (token_cmd or host)")
    except (ConfigError, CodeHostError) as exc:
        message = str(exc)
        if "timed out" in message:
            return _HostState(None, "warn", message)
        return _HostState(
            None,
            "fail",
            message,
            "fix [source.host] (name, options, token_cmd) in .sisyphus.toml, or set [project] code_host = false",
        )
    return _HostState(host)


def _host_state(ctx: CheckContext) -> _HostState:
    if "host" not in ctx.cache:
        ctx.cache["host"] = _build_host(ctx)
    return ctx.cache["host"]


async def _bounded_host_call(coro: Any) -> Any:
    return await asyncio.wait_for(coro, timeout=_HOST_TIMEOUT)


def _host_read(ctx: CheckContext, host: CodeHost, call: Callable[[CodeHost, Any], Any]) -> Any:
    """Run ``call(host, repo_ref)`` (a coroutine factory) under the 10 s bound from the sync path."""
    repo = ctx.cache.setdefault("repo", HostRepository(host))

    async def go() -> Any:
        return await call(host, await repo.ref())

    return asyncio.run(_bounded_host_call(go()))


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, (TimeoutError, CodeHostTimeoutError))


def current_user_check(ctx: CheckContext) -> Check:
    """7.5: one check covering ``token_cmd`` (through the host build) and ``Session.current_user()``."""
    if ctx.config.project.no_code_host:
        return _git_host(_USER_NAME, "pass", _NO_HOST)
    state = _host_state(ctx)
    if state.host is None:
        return _git_host(_USER_NAME, state.status, state.detail, state.fix)
    try:
        login = asyncio.run(_bounded_host_call(state.host.session.current_user()))
    except Exception as exc:
        if _is_timeout(exc):
            return _git_host(_USER_NAME, "warn", "current_user() timed out after 10s")
        if isinstance(exc, AuthenticationError):
            return _git_host(
                _USER_NAME,
                "fail",
                "the host rejected the credential (not authenticated)",
                "check [source.host] token_cmd in .sisyphus.toml, or log in to the code host as the right account",
            )
        if isinstance(exc, CodeHostError):
            return _git_host(_USER_NAME, "warn", f"current_user() failed ({type(exc).__name__})")
        raise
    if not str(login).strip():
        return _git_host(
            _USER_NAME,
            "fail",
            "current_user() returned no login",
            "check [source.host] token_cmd in .sisyphus.toml, or log in to the code host",
        )
    return _git_host(_USER_NAME, "pass", f"authenticated as {login}")


def _probe_one(ctx: CheckContext, host: CodeHost, title: str, **kwargs: str) -> Check:
    name = f"{title} probe"
    shown = ", ".join(f"{k}={v}" for k, v in kwargs.items())
    try:
        items = _host_read(ctx, host, lambda h, ref: h.work_items.list_open(ref, **kwargs))
    except Exception as exc:
        if _is_timeout(exc):
            return _git_host(name, "warn", f"list_open({shown}) timed out after 10s")
        if isinstance(exc, CodeHostError):
            return _git_host(name, "warn", f"list_open({shown}) failed ({type(exc).__name__})")
        raise
    if items:
        return _git_host(name, "pass", f"{len(items)} open work item(s) match {shown}")
    return _git_host(
        name,
        "warn",
        f"unknown: no open work item matches {shown} (the {title.lower()} may be misspelled or there may be none open)",
        f"check the {title.lower()} in [source.work_item] of .sisyphus.toml",
    )


def probe_checks(ctx: CheckContext) -> list[Check]:
    """7.6: ``WorkItems.list_open`` with the pick label, then the assignee. Empty is WARN (unknown), never FAIL."""
    work_item = ctx.config.source.work_item
    if ctx.config.project.no_code_host:
        return [_git_host(_PROBE_NAME, "pass", _NO_HOST)]
    if not uses_host_items(work_item):
        return [_git_host(_PROBE_NAME, "pass", "not used ([source.work_item] kind is not host or github)")]
    label = work_item.pick_label if work_item else None
    assignee = work_item.assignee if work_item else None
    if not label and not assignee:
        return [_git_host(_PROBE_NAME, "pass", "no pick_label or assignee configured; nothing to probe")]
    state = _host_state(ctx)
    if state.host is None:
        return [_git_host(_PROBE_NAME, "warn", f"skipped: code host unavailable ({_USER_NAME})")]
    out: list[Check] = []
    if label:
        out.append(_probe_one(ctx, state.host, "Pick label", label=label))
    if assignee:
        out.append(_probe_one(ctx, state.host, "Assignee", assignee=assignee))
    return out


def _host_default_branch(ctx: CheckContext) -> tuple[str | None, str]:
    """The host default branch and a note for the detail when it could not be read (D-14 falls through to main)."""
    if ctx.config.project.no_code_host:
        return None, ""
    state = _host_state(ctx)
    if state.host is None:
        return None, " (host unavailable, so the host default branch was skipped)"
    try:
        return _host_read(ctx, state.host, lambda h, ref: h.repository.default_branch(ref)), ""
    except Exception as exc:
        if isinstance(exc, (TimeoutError, CodeHostError)):
            return None, " (host default branch could not be read, so main is assumed)"
        raise


@register(_GIT_HOST, _REMOTE_NAME)
def check_remote_reachable(ctx: CheckContext) -> Check:
    return asyncio.run(remote_reachable_check(ctx.services.subprocess_runner, ctx.config.project.repo_dir))


@register(_GIT_HOST, _NO_SISYPHUS_NAME)
def check_no_remote_sisyphus(ctx: CheckContext) -> Check:
    return asyncio.run(no_remote_sisyphus_check(ctx.services.subprocess_runner, ctx.config.project.repo_dir))


@register(_GIT_HOST, _STALE_NAME)
def check_stale_origin_ref(ctx: CheckContext) -> Check:
    return asyncio.run(stale_origin_ref_check(ctx.services.subprocess_runner, ctx.config.project.repo_dir))


@register(_GIT_HOST, _BASE_NAME)
def check_base_exists(ctx: CheckContext) -> Check:
    flag, configured = ctx.base or None, ctx.config.project.base_branch
    default_branch, note = (None, "") if flag or configured else _host_default_branch(ctx)
    check = asyncio.run(
        base_exists_check(ctx.services.subprocess_runner, ctx.config.project.repo_dir, flag, configured, default_branch)
    )
    return replace(check, detail=check.detail + note) if note else check


@register(_GIT_HOST, _USER_NAME)
def check_current_user(ctx: CheckContext) -> Check:
    return current_user_check(ctx)


@register(_GIT_HOST, _PROBE_NAME)
def check_probe(ctx: CheckContext) -> list[Check]:
    return probe_checks(ctx)
