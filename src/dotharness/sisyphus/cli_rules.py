"""Private to the sisyphus CLI: pure rules and text builders that ``cli`` composes.

No I/O, no typer, no clock. Each function turns plain values into a value or a line of text. Nothing but ``cli`` imports this module.
"""

import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dotharness.code_host.errors import TokenCommandError
from dotharness.sisyphus.config import ConfigError
from dotharness.sisyphus.digest import DigestReport, NeedsYou, indent_block
from dotharness.sisyphus.orchestrator import RunResult
from dotharness.sisyphus.present import PresentResult
from dotharness.sisyphus.runrecord import RunRecord
from dotharness.sisyphus.stoprecord import CLEARS_BY, fill_resume_template, is_abandoned

DEFAULT_BASE_BRANCH = "main"

BASE_SOURCE_FLAG = "--base flag"
BASE_SOURCE_CONFIG = "[project].base_branch"
BASE_SOURCE_HOST = "host default branch"
BASE_SOURCE_FALLBACK = "final fallback"


def _resume_template(config_path: str | Path, base: str | None) -> str:
    cmd = f"sisyphus resume {{item}} --config {shlex.quote(str(Path(config_path).resolve()))}"
    return f"{cmd} --base {shlex.quote(base)}" if base else cmd


def _resume_command(config_path: str | Path, item: str, base: str | None = None, *, again: bool = False) -> str:
    return fill_resume_template(_resume_template(config_path, base), item, again=again)


def _resolve_base(flag: str | None, configured: str | None, default_branch: str | None) -> tuple[str, str]:
    """The one resolver of the PR base: ``--base`` > ``[project].base_branch`` > host default > ``main``.

    Returns the base and the name of the link that produced it.
    """
    if flag:
        return flag, BASE_SOURCE_FLAG
    if configured:
        return configured, BASE_SOURCE_CONFIG
    if default_branch:
        return default_branch, BASE_SOURCE_HOST
    return DEFAULT_BASE_BRANCH, BASE_SOURCE_FALLBACK


def _token_config_error(exc: TokenCommandError) -> ConfigError:
    """The startup text for a failed token command. Built from data only: no argv, stderr or token."""
    if exc.exit_code is None:
        return ConfigError(f"[source.host] token_cmd failed to run ({exc.detail})")
    return ConfigError(f"[source.host] token_cmd failed (exit {exc.exit_code}) or printed no token")


def _merge(parts: Sequence[DigestReport], extra: DigestReport) -> DigestReport:
    reports = [*parts, extra]
    return DigestReport(
        needs_you=tuple(x for r in reports for x in r.needs_you),
        done=tuple(x for r in reports for x in r.done),
        declined=tuple(x for r in reports for x in r.declined),
        deviations=tuple(x for r in reports for x in r.deviations),
        limits_hit=tuple(x for r in reports for x in r.limits_hit),
        timings=tuple(x for r in reports for x in r.timings),
    )


def _summarise(result: RunResult) -> str:
    if result.checkpoint is not None:
        return f"{result.item}: stopped at {result.checkpoint.value}: {result.detail}"
    if result.pr is not None:
        return f"{result.item}: draft PR #{result.pr.number} {result.pr.url}".rstrip()
    return f"{result.item}: done"


def _present_failure(result: PresentResult) -> str | None:
    if result.failure:
        return f"presentation failed: {result.failure}; showing raw stop text"
    if result.rejected:
        why = "; ".join(f"{item}: {reason}" for item, reason in result.rejected.items())
        return f"presentation rejected ({why}); showing raw stop text for those items"
    return None


def _awaiting(rec: RunRecord, stop: Any) -> str:
    if rec.checkpoint is not None:
        return "you"
    return "error" if stop is not None and not is_abandoned(stop) else "none"


def _auto_resume_how(checkpoint: str | None, stop: Any) -> str:
    """How an item resumes by itself: the stop record's ``clears_by``, else the checkpoint's default, else ``explicit``."""
    if checkpoint is None:
        return "explicit"
    return stop.clears_by if stop else CLEARS_BY.get(checkpoint, "explicit")


def _format_need_lines(need: NeedsYou, resume: str, how: str, is_cleared: bool) -> list[str]:
    """Question, action, resume command and auto-resume mode; ``is_cleared`` is only shown when ``how`` is not explicit."""
    lines = [f"  question: {need.question}"]
    lines.extend(indent_block(need.text, 4))
    if need.action:
        lines.append(f"  action: {need.action}")
    lines.append(f"  resume: {resume}")
    done = f" (cleared now: {'yes' if is_cleared else 'no'})" if how != "explicit" else ""
    lines.append(f"  auto-resume: {how}{done}")
    return lines
