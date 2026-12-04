"""Contracts of the intake stage: its errors and the open-decision value type."""

from __future__ import annotations

from dataclasses import dataclass

from dotharness.sisyphus.subproc import CommandFailed


class IntakeError(Exception):
    """Raised for an unusable config, a missing brief after the runner, or a git failure."""


class IntakeGitFailed(IntakeError, CommandFailed):
    """A git call made by intake failed (non-zero exit or git could not be started)."""


class BoundaryViolation(IntakeError):
    """Raised when the target repository's git status changed during the stage (R-2)."""


@dataclass(frozen=True)
class OpenDecision:
    number: int
    text: str
