"""Smell providers: score a unit's structure without looking at git churn, registered by name.

A provider must not apply the churn weight; the caller does that (R7.9.3).
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from dotharness.code_health.units import Unit

REACT_HOOKS_PROVIDER = "react-hooks"


@dataclass(frozen=True)
class Smell:
    """A named structural smell and its score contribution."""

    label: str
    score: int


@dataclass(frozen=True)
class ProviderResult:
    """Smells (scored), signals (per-unit key/value, never scored) and notes (skips, degradation)."""

    smells: tuple[Smell, ...] = ()
    signals: dict[str, str | int | float] = field(default_factory=dict)
    notes: tuple[str, ...] = ()

    @property
    def score(self) -> int:
        return sum(s.score for s in self.smells)


class SmellProvider(Protocol):
    """Scores one unit; ``cwd`` is the directory the unit's paths are relative to."""

    name: str

    def analyze(self, unit: Unit, *, cwd: Path) -> ProviderResult: ...


def _react_hooks() -> SmellProvider:
    from dotharness.code_health.providers.react_hooks import ReactHooksProvider

    return ReactHooksProvider()


_PROVIDERS: dict[str, Callable[[], SmellProvider]] = {REACT_HOOKS_PROVIDER: _react_hooks}


def provider_names() -> list[str]:
    return sorted(_PROVIDERS)


def get_provider(name: str) -> SmellProvider:
    """Return the registered provider ``name`` or raise ``ValueError`` listing the known names."""
    try:
        return _PROVIDERS[name]()
    except KeyError:
        known = ", ".join(provider_names())
        msg = f"unknown smell provider {name!r}; known: {known}"
        raise ValueError(msg) from None
