"""Agent-launch adapter over the shared layer (async).

``make_agent_runner`` wraps :func:`dotharness.ai_backend.launch` in the style of
``dotharness.pr_review.backend.Backend``. Neither the prompt nor backend output is logged here, and none is put into
an exception text.
"""

# ruff: noqa: TRY003
from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from dotharness import backends
from dotharness.ai_backend import BackendOptions, RunResult, launch
from dotharness.backends import BackendName
from dotharness.backends.claude import ClaudeOptions
from dotharness.backends.opencode import OpencodeOptions
from dotharness.backends.pi import PiOptions
from dotharness.sisyphus.config import ConfigError
from dotharness.sisyphus.subproc import CommandFailed


class AgentError(CommandFailed):
    """The agent backend exited non-zero, timed out or could not be started."""


# One entry per registered backend; tests/backends asserts the keys equal ``BackendName``.
AGENT_PROFILES: dict[BackendName, Callable[[], BackendOptions]] = {
    BackendName.CLAUDE: lambda: ClaudeOptions(skip_permissions=True),
    BackendName.OPENCODE: OpencodeOptions,
    BackendName.PI: lambda: PiOptions(no_session=True),
}

AgentRunner = Callable[[str], Awaitable[None]]
Launcher = Callable[..., Awaitable[RunResult]]


def make_agent_runner(
    backend: str | None,
    cwd: Path,
    run: Launcher = launch,
    *,
    timeout_minutes: float,
) -> AgentRunner:
    """Agent runner for the configured backend, run in ``cwd`` (the dedicated clone).

    ``claude`` runs with ``--dangerously-skip-permissions`` (accepted risk: the boundary is the dedicated clone and
    the push guard); ``opencode`` runs ``opencode run <prompt>`` with no extra options; ``pi`` runs ``pi --print --no-session``. ``run`` is the injectable
    launcher (default ``launch``; tests pass a fake with the same signature). A run past ``timeout_minutes``,
    a backend that cannot start or a non-zero exit raises :class:`AgentError`, so a hung agent stops at a checkpoint
    and the clone lock is released. Errors raised by the shared layer itself (``ValueError``, ``TypeError``) propagate.
    """
    if backend not in backends.names():
        raise ConfigError(f"[agent] backend must be set to {backends.describe_names()} to run an agent")
    options = AGENT_PROFILES[BackendName(backend)]()

    async def runner(prompt: str) -> None:
        result = await run(backend, prompt, cwd=cwd, timeout=timeout_minutes * 60, backend_options=options)
        if result.timed_out:
            raise AgentError(f"the {backend} backend timed out after {timeout_minutes} minutes")
        if result.not_found:
            raise AgentError(f"cannot start the {backend} backend: {result.stderr}")
        if result.returncode != 0:
            raise AgentError(f"the {backend} backend exited with status {result.returncode}")

    return runner
