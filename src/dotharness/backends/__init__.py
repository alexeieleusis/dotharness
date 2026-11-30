"""The ``Backend`` interface and registry of the coding-agent CLIs ``ai_backend.launch`` can run.

A backend is one object that says how to build its argv, how to point it at a prompt file and which optional
per-run hooks it has. ``launch`` and the config modules ask this registry instead of branching on a backend name, so
adding a backend is one module plus one ``register`` call. Names live in ``BackendName``, the single typed place for
the permitted values; ``tests/backends`` asserts the registry and the enum agree.

Importing this package registers the built-in backends (``claude``, ``opencode``, ``pi``).
"""

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol


class BackendName(StrEnum):
    """Every permitted backend name. ``str`` compatible: ``BackendName.CLAUDE == "claude"``."""

    CLAUDE = "claude"
    OPENCODE = "opencode"
    PI = "pi"


class Backend(Protocol):
    """What the launcher needs from one coding-agent CLI.

    Members that do I/O are ``async``. ``before_run`` and ``monitor_cwd`` are optional: subclass ``BackendBase`` for
    their no-op defaults.
    """

    @property
    def name(self) -> BackendName:
        """The registry key."""
        ...

    @property
    def executable(self) -> str:
        """The binary, resolved by name on ``PATH``."""
        ...

    @property
    def survivor_process_name(self) -> str | None:
        """Process name to look for with ``pgrep -x`` after a timeout-kill; ``None`` skips the check."""
        ...

    @property
    def options_type(self) -> type:
        """The frozen dataclass of this backend's flags; default-constructible."""
        ...

    def build_command(self, text: str, options: Any) -> list[str]:
        """Return the argv for ``text`` (the prompt or the reference to the prompt file) under ``options``."""
        ...

    def prompt_reference(self, path: Path) -> str:
        """Return the text that tells the backend to read the prompt at ``path``."""
        ...

    async def before_run(self, options: Any, cwd: str, env: Mapping[str, str]) -> None:
        """Run a pre-flight check once before the first attempt; raise to refuse the run."""
        ...

    def monitor_cwd(self, options: Any) -> bool:
        """Return whether the run must be killed when the process's real cwd diverges from ``cwd``."""
        ...


class BackendBase:
    """No-op defaults for the optional ``Backend`` hooks."""

    async def before_run(self, options: Any, cwd: str, env: Mapping[str, str]) -> None:  # NOSONAR python:S7503
        """No pre-flight check."""

    def monitor_cwd(self, options: Any) -> bool:
        """No cwd monitor. Overrides may read ``options`` to decide."""
        return False


_REGISTRY: dict[str, Backend] = {}


def register(backend: Backend) -> Backend:
    """Add ``backend`` to the registry; raise ``ValueError`` when its name is taken or not a ``BackendName`` member.

    Returns ``backend``.
    """
    try:
        BackendName(backend.name)
    except ValueError:
        msg = f"Backend name is not a BackendName member: {backend.name!r}"
        raise ValueError(msg) from None
    if backend.name in _REGISTRY:
        msg = f"Backend already registered: {backend.name!r}"
        raise ValueError(msg)
    _REGISTRY[backend.name] = backend
    return backend


def names() -> tuple[BackendName, ...]:
    """The registered backend names, in registration order."""
    return tuple(BackendName(name) for name in _REGISTRY)


def get(name: str) -> Backend:
    """Return the backend registered as ``name``; raise ``ValueError`` listing the registered names otherwise."""
    backend = _REGISTRY.get(name)
    if backend is None:
        msg = f"Unknown backend: {name!r} (expected one of: {', '.join(names())})"
        raise ValueError(msg)
    return backend


def describe_names() -> str:
    """The registered names as prose for messages: ``'claude' or 'opencode'``, ``'a', 'b' or 'c'``."""
    quoted = [f"'{name}'" for name in names()]
    if len(quoted) == 1:
        return quoted[0]
    return ", ".join(quoted[:-1]) + f" or {quoted[-1]}"


# Imported last: each module registers its backend, using the names defined above.
from dotharness.backends import claude, opencode, pi  # noqa: E402, F401

__all__ = [
    "Backend",
    "BackendBase",
    "BackendName",
    "describe_names",
    "get",
    "names",
    "register",
]
