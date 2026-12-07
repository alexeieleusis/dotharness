"""Contracts of the in-memory code host and the conformance suite: the sentinel secret, the seeder protocol and the
conformance target. Re-exported by ``dotharness.code_host.testing``."""

import inspect
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from dotharness.code_host.declarations import Anchor
from dotharness.code_host.errors import CodeHostError
from dotharness.code_host.interfaces import CodeHost
from dotharness.code_host.models import (
    ChangeRequest,
    ChangeRequestState,
    Check,
    CheckStatus,
    Comment,
    CommitInfo,
    Job,
    RepositoryRef,
    Review,
    ReviewState,
    ReviewThread,
    Workflow,
    WorkItem,
    WorkItemState,
)

# Sentinel: it must never appear in an error, log or repr.
SECRET = "<token>"  # noqa: S105
NO_CHANGE_REQUEST_TEXT = "No open pull request found for the current branch"
_BASE_DATE = "2026-01-01T00:00:00Z"
_EPOCH = datetime.fromisoformat(_BASE_DATE)


# --------------------------------------------------------------------------------------------------------------------
# Seeder protocol and target
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PostedItem:
    """One successful post: a ``review`` (with inline comments) or a top-level ``comment``."""

    kind: str
    body: str
    inline_count: int = 0
    inline_bodies: tuple[str, ...] = ()  # the posted text of each inline comment, in order (``len == inline_count``)


class HostSeeder(Protocol):
    """Test-side handle that sets the state of one host and reads back what it received.

    ``InMemoryCodeHost`` is its own seeder. A real host supplies a seeder that stubs its transport.
    """

    def set_available(self, available: bool) -> None: ...

    def set_current_change_request(self, number: int | None, base: str = "main") -> None:
        """Set the change request of the checked-out branch, or None for no change request."""
        ...

    def reject_inline_reviews(self, reason: str) -> None:
        """The host rejects reviews that carry inline comments. A top-level comment is accepted."""
        ...

    def reject_all_posts(self, reason: str) -> None:
        """The host rejects every post."""
        ...

    def fail_posts_with(self, error: Exception) -> None:
        """Every post attempt raises ``error`` (a timeout, an authentication or an unsupported-capability error)."""
        ...

    def posts(self) -> list[PostedItem]:
        """Successful posts, in order."""
        ...

    def post_attempts(self) -> int:
        """All post attempts, successful or not."""
        ...

    def set_default_branch(self, name: str) -> None:
        """The default branch of the target repository."""
        ...

    def add_work_item(
        self,
        repo: RepositoryRef,
        *,
        title: str,
        body: str = "",
        labels: Sequence[str] = (),
        assignees: Sequence[str] = (),
        state: WorkItemState = WorkItemState.OPEN,
        number: int | None = None,
    ) -> WorkItem:
        """Seed a work item. Insertion order is tracker order. ``number=None`` takes the next number."""
        ...

    def add_change_request(
        self,
        repo: RepositoryRef,
        *,
        head_reference: str,
        base_reference: str = "main",
        title: str = "",
        body: str = "",
        state: ChangeRequestState = ChangeRequestState.OPEN,
        is_draft: bool = False,
        author: str = "fake-user",
        head_revision: str | None = None,
        number: int | None = None,
        requested_reviewers: Sequence[str] = (),
    ) -> ChangeRequest:
        """Seed a change request. ``number=None`` takes the next number."""
        ...

    def link_closing(self, repo: RepositoryRef, *, work_item: int, change_request: int) -> None:
        """Record that the change request closes the work item."""
        ...

    def set_user(self, login: str) -> None:
        """The login of the acting user."""
        ...

    def add_commit(
        self,
        repo: RepositoryRef,
        number: int,
        *,
        revision: str,
        message: str | None = None,
        authors: Sequence[str] = (),
    ) -> CommitInfo:
        """Append a commit to the change request. Commits are listed oldest first."""
        ...

    def add_review(
        self,
        repo: RepositoryRef,
        number: int,
        *,
        author: str,
        state: ReviewState,
        revision: str | None = None,
        body: str = "",
    ) -> Review:
        """Append a review (without inline comments) to the change request."""
        ...

    def add_comment(self, repo: RepositoryRef, number: int, *, author: str, body: str) -> Comment:
        """Append a change-request-level comment."""
        ...

    def add_thread(
        self,
        repo: RepositoryRef,
        number: int,
        *,
        anchor: Anchor | None,
        comments: Sequence[Comment],
        is_resolved: bool = False,
    ) -> ReviewThread:
        """Append a review thread built from the given comments."""
        ...

    def add_check(
        self,
        repo: RepositoryRef,
        number: int,
        *,
        name: str,
        status: CheckStatus,
        required: bool = False,
        job_id: str | None = None,
    ) -> Check:
        """Append a check run. ``job_id`` is the job the check's link names. A pending check has no completion time."""
        ...

    def add_workflow(self, repo: RepositoryRef, *, name: str) -> Workflow:
        """Add an active workflow."""
        ...

    def add_job(self, repo: RepositoryRef, *, job_id: str, failed_step: str | None = None, log: str = "") -> Job:
        """Add a job with its first failed step and its failed log."""
        ...

    def fail_next(self, operation: str, error: CodeHostError) -> None:
        """The next call to ``operation`` (``Interface.method``) raises ``error``, or the failure a host would report.

        A real host's seeder makes its transport fail: a timeout, an authentication failure or any other failure. The
        host maps it to the error type. The outcome is the same for the suite: the call raises a ``CodeHostError``.
        """
        ...


@dataclass(frozen=True)
class ConformanceTarget:
    host: CodeHost
    seeder: HostSeeder
    repository: RepositoryRef = field(default_factory=lambda: RepositoryRef("example/repo"))
    secret: str = ""  # the credential the host was built with. B-SEC-1 requires it to be SECRET.
    # B-REP-4: URLs the host must accept as naming ``repository``, and URLs of other repositories it must reject.
    origin_urls: tuple[str, ...] = ()
    foreign_origin_urls: tuple[str, ...] = ()

    @property
    def unsupported(self) -> frozenset[str]:
        """Operations (``Interface.method``) the host declares but does not implement.

        Derived from ``HostDeclaration.unsupported_operations``, the single source of truth. The suite asserts that each
        one raises UnsupportedCapabilityError instead of running its behavior: nothing is skipped silently.
        """
        return self.host.declaration.unsupported_operations


def _public_methods(protocol: type) -> list[str]:
    return [n for n, _ in inspect.getmembers(protocol, inspect.isfunction) if not n.startswith("_")]
