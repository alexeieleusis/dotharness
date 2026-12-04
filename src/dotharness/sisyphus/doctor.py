"""Foundation of ``sisyphus doctor``: the read-only ``Check`` model, registry, runner, ordering and formatting.

Pure functions apart from the module-level registry. Nothing here reads argv, the environment, stderr or tokens;
output is built only from :class:`Check` fields.
"""

# ruff: noqa: TRY003
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal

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
