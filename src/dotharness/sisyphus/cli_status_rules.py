"""Private to the sisyphus CLI: pure rules behind the ``status`` need lines.

No I/O, no typer, no clock. Nothing but ``cli`` imports this module.
"""

from typing import Any

from dotharness.sisyphus.digest import NeedsYou, indent_block
from dotharness.sisyphus.stoprecord import CLEARS_BY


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
    done = ""
    if how != "explicit":
        cleared_now = "yes" if is_cleared else "no"
        done = f" (cleared now: {cleared_now})"
    lines.append(f"  auto-resume: {how}{done}")
    return lines
