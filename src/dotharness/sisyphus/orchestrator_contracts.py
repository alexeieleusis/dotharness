"""Orchestrator contracts: the error, the injected-callable and pull-request shapes, the per-run options and the result.

Declarations only (no I/O, no clock); ``orchestrator`` imports them and re-exports the public names so they stay
importable from there.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from dotharness.sisyphus.cleanup import PrInfo
from dotharness.sisyphus.digest import DigestReport
from dotharness.sisyphus.rails import Checkpoint
from dotharness.sisyphus.runrecord import RunRecord
from dotharness.sisyphus.subproc import CommandResult


class OrchestratorError(Exception):
    """Raised for an unusable setup or an unexpected state that is not one of C1..C8."""


SubprocessRunner = Callable[[Sequence[str], Path | None], Awaitable[CommandResult]]


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str = ""


class PullRequestClient(Protocol):
    """Code-host access for the open-PR stage. Raise :class:`CodeHostError` on unrecoverable failures.

    Policy (ChangeRequests unsupported): ``find_pr`` and ``open_pr`` stop the run at C8; ``pr_state`` (branch cleanup)
    degrades: the branch is kept with a note.
    """

    async def find_pr(self, branch: str) -> PullRequest | None:
        """Return the open PR whose head is ``branch``, or ``None``."""
        ...

    async def open_pr(self, branch: str, base: str, title: str, body: str) -> PullRequest:
        """Open one draft PR from ``branch`` into ``base``; a human marks it ready."""
        ...

    async def pr_state(self, ref: str) -> PrInfo | None:
        """The PR's state and head SHA for a number or a branch (any state), or ``None`` if none."""
        ...


@runtime_checkable
class BodyLimitedPullRequestClient(PullRequestClient, Protocol):
    """A :class:`PullRequestClient` that also declares the largest PR body its host stores unchanged.

    An optional capability, kept out of :class:`PullRequestClient` itself because a Protocol member is structurally
    required and clients such as test fakes do not declare it. The orchestrator detects it with ``isinstance`` (the
    Protocol is runtime-checkable), so the read is visible to the type checker; a client without it gets
    :data:`prbody.MAX_BODY_CHARS`. The member is a read-only property: a pure declaration, no I/O.
    """

    @property
    def max_body_chars(self) -> int: ...


@dataclass(frozen=True)
class OrchestratorOptions:
    """Per-run inputs that are not in ``.sisyphus.toml``.

    ``base_branch`` is the PR base, a required parameter with no default here (the CLI resolves
    ``--base`` > ``[project].base_branch`` > the host default branch > ``main`` and passes the result in). ``default_branch`` is the
    repository default branch when it differs from ``base_branch``; both are never pushed to.
    ``spf_config_path`` defaults to ``<repo_dir>/.spec-prism-flow.toml``: the base each item's own config
    (``<workspace_dir>/plan-<n>/.spec-prism-flow.toml``) is copied from, with ``plan.workspace_dir`` and
    ``plan.phase_dir`` set for the item. ``phase_dir`` overrides the item's ``plan.phase_dir``.
    ``resume_command`` is the exact command stored in the stop record (the CLI supplies it with the config
    path and base); the library default has a placeholder for the config path.
    ``base_source`` names the chain link that produced ``base_branch`` (named in the intake-base stop
    message); the intake clone starts from ``base_branch`` too.
    ``config_dir`` is the directory of ``.sisyphus.toml``; the pre-work stage looks there (after the repo root)
    for vibe_heal configuration. It defaults to the repo directory.
    """

    base_branch: str
    default_branch: str | None = None
    base_source: str | None = None
    spf_config_path: Path | None = None
    phase_dir: Path | None = None
    lock_dir: Path | None = None
    resume_command: str | None = None
    config_dir: Path | None = None


@dataclass(frozen=True)
class RunResult:
    item: str
    checkpoint: Checkpoint | None
    detail: str
    stages_run: tuple[str, ...]
    stages_skipped: tuple[str, ...]
    branch: str
    pr: PullRequest | None
    digest_path: Path | None
    record: RunRecord
    report: DigestReport

    @property
    def completed(self) -> bool:
        return self.checkpoint is None


class _Stop(Exception):
    def __init__(
        self,
        checkpoint: Checkpoint,
        detail: str,
        questions: tuple[str, ...] = (),
        leaf: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.checkpoint = checkpoint
        self.detail = detail
        self.questions = questions
        self.leaf = leaf
