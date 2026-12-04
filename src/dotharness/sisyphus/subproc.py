"""Async subprocess adapter over the shared layer.

``run_command`` wraps :func:`dotharness.subprocess_runner.run` and keeps the ``CommandResult`` contract the
orchestrator and the pick clients use. Neither argv nor env is logged here. The agent launcher lives in
``dotharness.sisyphus.agent``.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotharness.subprocess_runner import run

# The shared runner requires a timeout. Callers that passed none (git, gate commands, any code host CLI such as ``gh``) get this bound.
DEFAULT_COMMAND_TIMEOUT = 3600.0


class CommandFailed(Exception):
    """Marker base for an error that derives from a failed subprocess (non-zero exit, timeout, missing executable).

    ``cli.py`` tests ``isinstance(error, CommandFailed)`` to decide whether to suggest ``sisyphus doctor``; it never
    parses messages. Concrete errors keep their own message and mix this class in.
    """


@dataclass(frozen=True)
class CommandResult:
    """Outcome of one subprocess call."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


async def run_command(
    argv: Sequence[str],
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> CommandResult:
    """Run ``argv`` with captured text output; ``env`` entries are added to the inherited environment.

    Undecodable bytes are replaced rather than raised. A missing executable is reported as exit code 127 and a
    timeout (``DEFAULT_COMMAND_TIMEOUT`` when none is given) as exit code 124 with ``timed out after {timeout}s`` on
    stderr. The child runs in its own process group, which is killed on timeout (SIGTERM, then SIGKILL after 5 s).
    """
    result = await run(
        list(argv),
        cwd=cwd,
        env={**os.environ, **env} if env else None,
        timeout=DEFAULT_COMMAND_TIMEOUT if timeout is None else timeout,
    )
    return CommandResult(result.returncode, result.stdout, result.stderr)


# Exit codes ``run_command`` reports for a timeout and a missing executable (shell convention).
EXIT_TIMEOUT = 124
EXIT_NOT_FOUND = 127

GitOutcome = Literal["ok", "timed_out", "not_found", "failed"]


@dataclass(frozen=True)
class GitRun:
    """Classified outcome of one git call. ``result`` is ``None`` only when the outer ``timeout`` fired."""

    outcome: GitOutcome
    result: CommandResult | None = None


def classify_git(result: CommandResult | None) -> GitOutcome:
    """Map a runner result (``None`` meaning the outer timeout fired) to a :data:`GitOutcome`."""
    if result is None or result.returncode == EXIT_TIMEOUT:
        return "timed_out"
    if result.returncode == EXIT_NOT_FOUND:
        return "not_found"
    return "ok" if result.returncode == 0 else "failed"


async def run_git(
    runner: Callable[[Sequence[str], Path | None], Awaitable[CommandResult]],
    repo: Path,
    args: Sequence[str],
    timeout: float,
) -> GitRun:
    """Run ``git -C <repo> <args>`` through ``runner`` bounded to ``timeout`` and classify the outcome.

    The injected runner has no timeout parameter, so the bound is applied here; the real runner also kills on its own.
    Callers decide what a ``failed`` exit means (some git exits, such as ``ls-remote --exit-code``'s 2, are answers).
    """
    try:
        result = await asyncio.wait_for(runner(["git", "-C", str(repo), *args], None), timeout=timeout)
    except TimeoutError:
        return GitRun("timed_out")
    return GitRun(classify_git(result), result)
