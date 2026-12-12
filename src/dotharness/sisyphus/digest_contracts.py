"""Digest contracts: the caller-supplied entries that the digest renders (no behaviour)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class NeedsYou:
    """An extra question for the human, rendered under "Needs you"."""

    item: str
    checkpoint: str
    question: str
    action: str = ""
    resume: str = ""
    # Restructured stop text (multi-line) that replaces the raw detail, and the path of the stop record it came from.
    text: str = ""
    record: str = ""


@dataclass(frozen=True)
class DoneEntry:
    """A PR opened or updated, or a commit, with the evidence strings the caller supplies."""

    summary: str
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeclinedEntry:
    """A CI failure that was not auto-fixed, with the reason."""

    summary: str
    reason: str


@dataclass(frozen=True)
class StageTiming:
    """Wall-clock seconds for one stage, and tokens when the backend reported them."""

    item: str
    stage: str
    seconds: float
    tokens: int | None = None
    phase: str | None = None  # additive: ``format_phase`` text of the backend that ran the stage, when known


@dataclass(frozen=True)
class DigestReport:
    """Caller-supplied digest content that run records do not carry."""

    needs_you: tuple[NeedsYou, ...] = ()
    done: tuple[DoneEntry, ...] = ()
    declined: tuple[DeclinedEntry, ...] = ()
    deviations: tuple[str, ...] = ()
    limits_hit: tuple[str, ...] = ()
    timings: tuple[StageTiming, ...] = ()
