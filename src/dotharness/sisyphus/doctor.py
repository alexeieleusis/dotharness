"""Foundation of ``sisyphus doctor``: the read-only ``Check`` model, registry, runner, ordering and formatting.

Pure functions apart from the module-level registry. Nothing here reads argv, the environment, stderr or tokens;
output is built only from :class:`Check` fields.
"""

# ruff: noqa: TRY003
from __future__ import annotations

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
