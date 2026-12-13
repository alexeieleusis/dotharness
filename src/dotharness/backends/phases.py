"""Per-phase backend resolution shared by every tool that lets a phase pick its own backend and model.

``resolve_phase`` reads nothing but its arguments and the backend registry, raises ``ValueError`` on bad config
(each tool wraps that in its own ``ConfigError``) and has no per-backend branch. Its only side effect is a warning
when a phase sets a model for a backend that cannot take one.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from typing import Any, Literal, TypeVar, cast

from dotharness.backends import BackendName, describe_names, get, names

logger = logging.getLogger(__name__)

_O = TypeVar("_O")

PhaseSource = Literal["phase", "tool-level", "tool default"]

_ENTRY_KEYS = ("backend", "model")


@dataclass(frozen=True)
class PhaseResolution:
    """The backend, model and origin chosen for one phase. Also the phase record each tool reports."""

    phase: str
    backend: BackendName
    model: str | None
    source: PhaseSource

    @property
    def from_phase(self) -> bool:
        """Whether this resolution came from a ``[phases.<name>]`` entry rather than a tool-level or default backend.

        Callers that need to tell "the user named this backend for this phase" apart from "this is the tool's
        fallback" use this instead of comparing :attr:`source` to the ``"phase"`` literal.
        """
        return self.source == "phase"


def supports_model(backend_name: str) -> bool:
    """Whether the backend's options type has a ``model`` field."""
    return any(f.name == "model" for f in fields(cast("type[Any]", get(backend_name).options_type)))


def with_model(options: _O, model: str | None) -> _O:
    """Return ``options`` with ``model`` applied.

    ``None`` leaves the options object as is, and so do options without a ``model`` field.
    """
    if model is None or not is_dataclass(options) or not any(f.name == "model" for f in fields(cast("Any", options))):
        return options
    return cast("_O", replace(cast("Any", options), model=model))


def format_phase(record: PhaseResolution) -> str:
    """Render ``phase X -> backend Y [model Z]``; the source is not included.

    Takes only the record, so it cannot carry argv, environment or backend output.
    """
    line = f"phase {record.phase} -> backend {record.backend.value}"
    if record.model is not None:
        line += f" [model {record.model}]"
    return line


def _check_backend(value: object, where: str) -> BackendName:
    if not isinstance(value, str) or value not in names():
        msg = f"{where}: unknown backend {value!r}; expected {describe_names()}"
        raise ValueError(msg)
    return BackendName(value)


def _check_entry(entry: object, section: str, key: str) -> None:
    where = f"[{section}.{key}]"
    if not isinstance(entry, Mapping):
        msg = f"{where}: expected a table with {' and '.join(_ENTRY_KEYS)}, got {entry!r}"
        raise ValueError(msg)  # noqa: TRY004
    extra = sorted(k for k in entry if k not in _ENTRY_KEYS)
    if extra:
        msg = f"{where}: unknown setting(s) {', '.join(map(repr, extra))}; allowed: {', '.join(_ENTRY_KEYS)}"
        raise ValueError(msg)
    if "backend" in entry:
        _check_backend(entry["backend"], f"{where} backend")
    if "model" in entry:
        model = entry["model"]
        if not isinstance(model, str):
            msg = f"{where}: model must be a non-empty string, got {model!r}"
            raise ValueError(msg)
        if model == "":
            msg = f"{where}: model must not be empty"
            raise ValueError(msg)


def resolve_phase(
    phases: Mapping[str, Mapping[str, Any]],
    phase: str,
    tool_backend: str | None,
    default_backend: str,
    valid_phases: Sequence[str],
    section: str,
) -> PhaseResolution:
    """Resolve ``phase`` to a backend, model and source.

    Precedence for the backend: the phase entry's ``backend``, then ``tool_backend``, then ``default_backend``. The
    model is the phase entry's ``model`` or ``None``. ``section`` (for example ``"agent.phases"``) names the config
    table in error messages. Raises ``ValueError`` for an unknown key anywhere in ``phases``, an unknown ``phase``,
    an unknown backend name at any level, or an empty or non-string model.
    """
    valid = tuple(valid_phases)
    for key in phases:
        if key not in valid:
            msg = f"[{section}]: unknown phase {key!r}; valid phases: {', '.join(valid)}"
            raise ValueError(msg)
    if phase not in valid:
        msg = f"[{section}]: unknown phase {phase!r}; valid phases: {', '.join(valid)}"
        raise ValueError(msg)
    for key, entry in phases.items():
        _check_entry(entry, section, key)
    tool_level = None if tool_backend is None else _check_backend(tool_backend, f"[{section}] tool-level backend")
    default = _check_backend(default_backend, f"[{section}] default backend")

    entry = phases.get(phase, {})
    model = entry.get("model")
    if "backend" in entry:
        result = PhaseResolution(
            phase, _check_backend(entry["backend"], f"[{section}.{phase}] backend"), model, "phase"
        )
    elif tool_level is not None:
        result = PhaseResolution(phase, tool_level, model, "tool-level")
    else:
        result = PhaseResolution(phase, default, model, "tool default")
    if model and not supports_model(result.backend):
        logger.warning(
            "[%s.%s]: model %r is ignored; backend %r does not take a model", section, phase, model, result.backend
        )
    return result
