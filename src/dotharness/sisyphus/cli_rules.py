"""Private to the sisyphus CLI: pure rules and text builders that ``cli`` composes.

No I/O, no typer, no clock. Each function turns plain values into a value or a line of text. Nothing but ``cli`` imports this module.
"""

import shlex
from pathlib import Path

from dotharness.sisyphus.stoprecord import fill_resume_template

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
