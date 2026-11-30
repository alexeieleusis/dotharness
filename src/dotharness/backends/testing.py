# A shipped test suite: plain asserts and AssertionError messages are the point.
# ruff: noqa: S101
"""Conformance suite for ``Backend`` implementations.

``BackendConformance`` is a base class of structural tests every registered backend must pass. A backend author
subclasses it and overrides ``make_backend``; ``tests/backends/test_backend_conformance.py`` does so for every backend
in the registry.

This module imports no ``pytest``: the suite uses plain ``assert`` and the base class holds ``async def test_...``
coroutines, so whatever runner collects the subclass runs them. It asserts structure only and hard-codes no
per-backend fact (flag lists, limits, process names): see issue #201 for the cost of doing otherwise.
"""

import dataclasses
import inspect
from pathlib import Path

from dotharness import backends
from dotharness.backends import Backend, BackendName

PROMPT_TEXT = "conformance prompt text"


class BackendConformance:
    """Structural tests every backend must pass. Subclass it and override ``make_backend``."""

    async def make_backend(self) -> Backend:  # NOSONAR python:S7503 - subclasses may await their setup
        """Return the backend under test."""
        raise NotImplementedError

    async def test_name_is_registered_and_typed(self) -> None:
        backend = await self.make_backend()
        assert isinstance(backend.name, BackendName), f"name {backend.name!r} is not a BackendName"
        assert backends.get(backend.name) is backend, "get(name) does not return this backend"
        assert backend.name in backends.names(), "name is missing from names()"

    async def test_executable_is_a_bare_name(self) -> None:
        backend = await self.make_backend()
        assert isinstance(backend.executable, str), "executable must be a str"
        assert backend.executable, "executable must not be empty"
        assert Path(backend.executable).name == backend.executable, "executable must be resolved by name on PATH"

    async def test_survivor_process_name_is_str_or_none(self) -> None:
        backend = await self.make_backend()
        name = backend.survivor_process_name
        assert name is None or (isinstance(name, str) and name), (
            f"survivor_process_name {name!r} is neither None nor a name"
        )

    async def test_options_type_is_a_default_constructible_dataclass(self) -> None:
        backend = await self.make_backend()
        assert inspect.isclass(backend.options_type), "options_type must be a class"
        assert dataclasses.is_dataclass(backend.options_type), "options_type must be a dataclass"
        assert isinstance(backend.options_type(), backend.options_type), "options_type() must build default options"

    async def test_build_command_returns_argv_for_the_text(self) -> None:
        backend = await self.make_backend()
        cmd = backend.build_command(PROMPT_TEXT, backend.options_type())
        assert isinstance(cmd, list), "build_command must return a list"
        assert cmd, "build_command must not return an empty argv"
        assert all(isinstance(part, str) for part in cmd), "every argv entry must be a str"
        assert cmd[0] == backend.executable, "argv[0] must be the executable"
        assert PROMPT_TEXT in cmd, "the prompt text must be passed as one argv entry"

    async def test_prompt_reference_contains_the_path(self) -> None:
        backend = await self.make_backend()
        path = Path("/tmp/dotharness_conformance prompt.md")  # noqa: S108 - never opened
        reference = backend.prompt_reference(path)
        assert isinstance(reference, str), "prompt_reference must return a str"
        assert str(path) in reference, "the reference must contain the prompt file's path"

    async def test_before_run_is_awaitable_and_accepts_default_options(self) -> None:
        backend = await self.make_backend()
        outcome = backend.before_run(backend.options_type(), str(Path.cwd()), {})
        assert inspect.isawaitable(outcome), "before_run must be awaitable"
        assert await outcome is None, "before_run must return None"

    async def test_monitor_cwd_returns_bool(self) -> None:
        backend = await self.make_backend()
        assert isinstance(backend.monitor_cwd(backend.options_type()), bool), "monitor_cwd must return a bool"
