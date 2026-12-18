"""In-memory code host and conformance suite.

The conformance suite lives in ``testing_conformance`` and is re-exported here.

``InMemoryCodeHost`` serves a consumer test without a real host. ``CodeHostConformance`` is a base class of
behavior tests that every host must pass. A host author subclasses it and overrides ``make_target``.

This module imports no ``pytest``: the suite uses plain ``assert`` and the base class holds ``async def test_...``
coroutines, so whatever runner collects the subclass runs them. It imports nothing from ``vibe_heal``.
Examples use the placeholder token ``<token>``.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar

from dotharness.code_host import interfaces
from dotharness.code_host.declarations import (
    REMOVE_LABEL,
    UPDATE_BODY,
    WORK_ITEM_POST_COMMENT,
    Anchor,
    Capability,
    HostDeclaration,
)
from dotharness.code_host.errors import (
    CodeHostError,
    ConfigurationError,
    NoChangeRequestError,
    UnsupportedCapabilityError,
)
from dotharness.code_host.factory import HostRegistration, TokenCmd
from dotharness.code_host.interfaces import CodeHost
from dotharness.code_host.limits import DISCLAIMER_SUFFIX_LEN, append_disclaimer
from dotharness.code_host.models import (
    ChangeRequest,
    ChangeRequestState,
    Check,
    CheckStatus,
    Comment,
    CommitInfo,
    Credential,
    InlineComment,
    Job,
    Reaction,
    RepositoryRef,
    Review,
    ReviewPostResult,
    ReviewState,
    ReviewThread,
    User,
    Workflow,
    WorkItem,
    WorkItemState,
)
from dotharness.code_host.reference import DECLARATION, PROMPT_VARIABLES, PROMPT_VARIABLES_NO_DISCLAIMER
from dotharness.code_host.testing_conformance import CodeHostConformance as CodeHostConformance
from dotharness.code_host.testing_contracts import (
    _EPOCH,
    NO_CHANGE_REQUEST_TEXT,
    SECRET,
    ConformanceTarget,
    PostedItem,
    _public_methods,
)
from dotharness.code_host.version import CODE_HOST_INTERFACE_VERSION

_TRUNCATION_NOTICE = "\n\n_...review body truncated to fit the host size limit._"
_T = TypeVar("_T")


# --------------------------------------------------------------------------------------------------------------------
# In-memory fake
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    """One recorded capability call. ``outcome`` is ``"ok"`` or the class name of the error it raised."""

    operation: str
    args: tuple[object, ...]
    kwargs: Mapping[str, object]
    outcome: str


@dataclass
class _Failure:
    error: Exception | None = None
    reject_inline: str | None = None
    reject_all: str | None = None


@dataclass(frozen=True)
class _Injected:
    error: Exception
    apply: bool


class _AbsentCapability:
    """Stand-in for an undeclared capability. Every method raises UnsupportedCapabilityError."""

    def __init__(self, capability: Capability, methods: Sequence[str]) -> None:
        self._capability = capability
        self._methods = frozenset(methods)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith("_") or name not in self._methods:
            raise AttributeError(name)
        capability = self._capability

        async def _unsupported(*_args: object, **_kwargs: object) -> Any:  # NOSONAR python:S7503 - callers await it
            msg = f"{capability.value}.{name} is not supported by the in-memory code host"
            raise UnsupportedCapabilityError(msg, capability=capability.value)

        return _unsupported


# Every capability is implemented by the fake. Selecting a subset is still possible.
_IMPLEMENTED = frozenset(Capability)
_AGENT_ENVIRONMENT_NAMES = ("GITHUB_TOKEN", "GH_TOKEN")
_OPERATIONS = frozenset(
    f"{capability.value}.{method}"
    for capability in Capability
    for method in _public_methods(getattr(interfaces, capability.value))
)
# Operations that change host state. Only these accept ``apply=True`` in error injection.
_WRITES = frozenset({
    "ChangeRequests.create_draft",
    "ChangeRequests.squash_merge",
    "ChangeRequests.request_reviewer",
    "ChangeRequests.approve",
    "ChangeRequests.mark_viewed",
    "Discussion.post_comment",
    "Discussion.post_review",
    "Discussion.reply",
    REMOVE_LABEL,
    UPDATE_BODY,
    WORK_ITEM_POST_COMMENT,
})
_COMMENTS_SCRIPT = Path(__file__).resolve().parent / "scripts" / "pr-comments.py"
# Per repository, per change request number, in insertion order.
_PerChangeRequest = dict[RepositoryRef, dict[int, list[_T]]]


class InMemoryCodeHost:
    """A host that keeps everything in memory. It is its own seeder.

    ``capabilities`` selects the declared subset (default: ``declaration.capabilities`` when a declaration is given,
    else all six capabilities; giving both with different sets raises
    ``ConfigurationError``). An undeclared capability raises ``UnsupportedCapabilityError`` from each method. Limits and anchors are
    the reference host values unless ``declaration`` is given. No network, no subprocess, no clock: timestamps come
    from a counter that adds one second per created object.

    Seeding: ``add_repository``, ``add_work_item``, ``add_change_request``, ``add_commit``, ``add_review``,
    ``add_comment``, ``add_thread``, ``add_check``, ``add_workflow``, ``add_job``, ``link_closing``,
    ``set_default_branch`` (global, not per repository), ``set_repository``, ``set_user``, and the review-flow
    methods. Failure injection: ``fail_next``, ``fail_always``, ``clear_failures``.
    Inspection: ``calls``, ``writes``, ``work_items``, ``change_requests``, ``comments``, ``threads``, ``reviews``,
    ``checks`` (the last four map a repository to a mapping of change request number to a tuple), ``posts``.
    """

    def __init__(
        self,
        *,
        repository: str = "example/repo",
        user: str = "fake-user",
        token: str = SECRET,
        capabilities: frozenset[Capability] | None = None,
        declaration: HostDeclaration | None = None,
        prompt_variables: Mapping[str, str] | None = None,
        disclaimer: bool = True,
    ) -> None:
        self._disclaimer = disclaimer
        if prompt_variables is not None:
            self._prompt_variables: Mapping[str, str] = prompt_variables
        else:
            self._prompt_variables = PROMPT_VARIABLES if disclaimer else PROMPT_VARIABLES_NO_DISCLAIMER
        if capabilities is not None:
            declared = frozenset(capabilities)
            if declaration is not None and declaration.capabilities != declared:
                msg = "capabilities and declaration.capabilities disagree; pass only one"
                raise ConfigurationError(msg)
        elif declaration is not None:
            declared = declaration.capabilities
        else:
            declared = _IMPLEMENTED
        self._repository = RepositoryRef(repository)
        self._user = user
        self._token = token
        self._default_branch = "main"
        self._origins: dict[RepositoryRef, set[str]] = {}
        self._available = True
        self._current_change_request: int | None = None
        self._failure = _Failure()
        self._posts: list[PostedItem] = []
        self._attempts = 0
        self._work_items: dict[RepositoryRef, list[WorkItem]] = {}
        self._change_requests: dict[RepositoryRef, list[ChangeRequest]] = {}
        self._links: dict[RepositoryRef, list[tuple[int, int]]] = {}
        self._labels: dict[RepositoryRef, set[str]] = {}
        self._commits: _PerChangeRequest[CommitInfo] = {}
        self._reviews: _PerChangeRequest[Review] = {}
        self._comments: _PerChangeRequest[Comment] = {}
        self._reactions: dict[tuple[RepositoryRef, str], list[Reaction]] = {}
        self._threads: _PerChangeRequest[ReviewThread] = {}
        self._checks: _PerChangeRequest[Check] = {}
        self._required: set[tuple[RepositoryRef, int, str]] = set()
        self._workflows: dict[RepositoryRef, list[Workflow]] = {}
        self._jobs: dict[RepositoryRef, dict[str, tuple[Job, str]]] = {}
        self._viewed: dict[tuple[RepositoryRef, int], dict[str, bool]] = {}
        self._ids = 0
        self._clock = 0
        self._version = 0  # grows with every state change: a call that moves it is a write
        self._next: dict[str, list[_Injected]] = {}
        self._always: dict[str, _Injected] = {}
        self.calls: list[Call] = []
        self._writes: list[Call] = []
        base = declaration or DECLARATION
        self.declaration: HostDeclaration = HostDeclaration(
            capabilities=declared,
            limits=base.limits,
            anchors=base.anchors,
            unsupported_operations=base.unsupported_operations,
        )

    # -- state views ---------------------------------------------------------------------------------------------

    @property
    def writes(self) -> list[Call]:
        """The calls that changed state, including injected failures with ``apply=True`` that took effect."""
        return list(self._writes)

    @property
    def work_items(self) -> Mapping[RepositoryRef, tuple[WorkItem, ...]]:
        return MappingProxyType({repo: tuple(items) for repo, items in self._work_items.items()})

    @property
    def change_requests(self) -> Mapping[RepositoryRef, tuple[ChangeRequest, ...]]:
        return MappingProxyType({repo: tuple(items) for repo, items in self._change_requests.items()})

    @property
    def comments(self) -> Mapping[RepositoryRef, Mapping[int, tuple[Comment, ...]]]:
        return _view(self._comments)

    @property
    def threads(self) -> Mapping[RepositoryRef, Mapping[int, tuple[ReviewThread, ...]]]:
        return _view(self._threads)

    @property
    def reviews(self) -> Mapping[RepositoryRef, Mapping[int, tuple[Review, ...]]]:
        return _view(self._reviews)

    @property
    def checks(self) -> Mapping[RepositoryRef, Mapping[int, tuple[Check, ...]]]:
        return _view(self._checks)

    # -- seeder: review flow -------------------------------------------------------------------------------------

    def set_repository(self, identity: str) -> None:
        self._repository = RepositoryRef(identity)

    def add_origin(self, repo: RepositoryRef, url: str) -> None:
        """Seed a remote URL that ``Repository.origin_matches`` accepts for ``repo``."""
        self._origins.setdefault(repo, set()).add(_normalize_origin(url))

    def set_user(self, login: str) -> None:
        self._user = login

    def set_default_branch(self, name: str) -> None:
        self._default_branch = name

    def set_available(self, available: bool) -> None:
        self._available = available

    def set_current_change_request(self, number: int | None, base: str = "main") -> None:
        """Mark ``number`` as the current branch's change request, stored in the same set ``get`` and ``state`` read.

        An existing change request with that number is kept and only gets the new base; otherwise one is added.
        """
        if number is None:
            self._current_change_request = None
            return
        items = self._change_requests.setdefault(self._repository, [])
        for index, existing in enumerate(items):
            if existing.number == number:
                items[index] = replace(existing, base_reference=base)
                break
        else:
            self.add_change_request(self._repository, head_reference="", base_reference=base, number=number)
        self._current_change_request = number
        self._version += 1

    def reject_inline_reviews(self, reason: str) -> None:
        self._failure = _Failure(reject_inline=reason)

    def reject_all_posts(self, reason: str) -> None:
        self._failure = _Failure(reject_all=reason)

    def fail_posts_with(self, error: Exception) -> None:
        self._failure = _Failure(error=error)

    def require_client(self) -> None:
        """Raise OSError when the host client is unavailable, as the reference host does."""
        if not self._available:
            msg = "The in-memory code host client is not available"
            raise OSError(msg)

    def posts(self) -> list[PostedItem]:
        return list(self._posts)

    def post_attempts(self) -> int:
        return self._attempts

    # -- seeder: work items and change requests ------------------------------------------------------------------

    def _tick(self) -> datetime:
        self._clock += 1
        return _EPOCH + timedelta(seconds=self._clock)

    def _number(self, existing: Sequence[WorkItem | ChangeRequest], number: int | None) -> int:
        taken = {item.number for item in existing}
        if number is None:
            return max(taken, default=0) + 1
        if number in taken:
            msg = f"number {number} is already used"
            raise ValueError(msg)
        return number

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
        """Add a work item in insertion order, which stands for tracker order. ``number=None`` takes the next one."""
        items = self._work_items.setdefault(repo, [])
        item = WorkItem(
            repository=repo,
            number=self._number(items, number),
            title=title,
            body=body,
            labels=tuple(labels),
            assignees=tuple(User(login) for login in assignees),
            created_at=self._tick(),
            state=state,
        )
        items.append(item)
        self._labels.setdefault(repo, set()).update(labels)
        self._version += 1
        return item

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
        """Add a change request in insertion order. ``head_revision=None`` gives ``rev-<number>``."""
        items = self._change_requests.setdefault(repo, [])
        n = self._number(items, number)
        change_request = ChangeRequest(
            repository=repo,
            number=n,
            title=title,
            body=body,
            url=f"https://example.test/{repo.value}/pull/{n}",
            state=state,
            is_draft=is_draft,
            author=User(author),
            head_reference=head_reference,
            head_revision=f"rev-{n}" if head_revision is None else head_revision,
            base_reference=base_reference,
            is_cross_repository=False,
            created_at=self._tick(),
            requested_reviewers=tuple(User(login) for login in requested_reviewers),
        )
        items.append(change_request)
        self._version += 1
        return change_request

    def _next_id(self) -> str:
        self._ids += 1
        return str(self._ids)

    def _require_change_request(self, repo: RepositoryRef, number: int) -> ChangeRequest:
        for change_request in self._change_requests.get(repo, []):
            if change_request.number == number:
                return change_request
        msg = f"change request {number} does not exist"
        raise ValueError(msg)

    def add_repository(self, identity: str, *, default_branch: str = "main", is_current: bool = False) -> RepositoryRef:
        """Add a repository. ``is_current=True`` makes it the answer of ``Repository.current()``.

        The default branch is global (``set_default_branch``), not per repository: ``default_branch`` is applied
        only together with ``is_current=True``.
        """
        repo = RepositoryRef(identity)
        if is_current:
            self._repository = repo
            self._default_branch = default_branch
            self._version += 1
        return repo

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
        self._require_change_request(repo, number)
        commit = CommitInfo(
            revision=revision, message=message, authors=tuple(User(a) for a in authors), committed_at=self._tick()
        )
        self._commits.setdefault(repo, {}).setdefault(number, []).append(commit)
        self._version += 1
        return commit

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
        self._require_change_request(repo, number)
        review = Review(
            id=self._next_id(),
            author=User(author),
            state=state,
            body=body,
            submitted_at=self._tick(),
            revision=revision,
            comments=(),
        )
        self._reviews.setdefault(repo, {}).setdefault(number, []).append(review)
        self._version += 1
        return review

    def add_comment(
        self, repo: RepositoryRef, number: int, *, author: str, body: str, updated_at: datetime | None = None
    ) -> Comment:
        """Append a change-request-level comment. ``updated_at`` is its edit time (None: the host reports none)."""
        self._require_change_request(repo, number)
        comment: Comment = self._new_comment(repo, number, User(author), body, updated_at=updated_at)
        self._comments.setdefault(repo, {}).setdefault(number, []).append(comment)
        self._version += 1
        return comment

    def edit_comment(
        self, repo: RepositoryRef, number: int, comment_id: str, *, body: str | None = None, updated_at: datetime
    ) -> Comment:
        """Record an edit of a change-request-level comment: new ``updated_at`` and, when given, a new body."""
        comments = self._comments.get(repo, {}).get(number, [])
        index = next((i for i, c in enumerate(comments) if c.id == comment_id), None)
        if index is None:
            msg = f"comment {comment_id!r} not found"
            raise CodeHostError(msg)
        comments[index] = replace(
            comments[index], body=comments[index].body if body is None else body, updated_at=updated_at
        )
        self._version += 1
        return comments[index]

    def add_reaction(
        self,
        repo: RepositoryRef,
        comment_id: str,
        *,
        user: str,
        content: str = "rocket",
        created_at: datetime | None = None,
    ) -> Reaction:
        """Add a reaction to a change-request-level comment. ``content`` is stored as given (use ``rocket``)."""
        reaction = Reaction(User(user), content, created_at if created_at is not None else self._tick())
        self._reactions.setdefault((repo, comment_id), []).append(reaction)
        self._version += 1
        return reaction

    def _new_comment(
        self, repo: RepositoryRef, number: int, author: User, body: str, updated_at: datetime | None = None
    ) -> Comment:
        comment_id = self._next_id()
        return Comment(
            id=comment_id,
            author=author,
            body=body,
            created_at=self._tick(),
            url=f"https://example.test/{repo.value}/pull/{number}#comment-{comment_id}",
            updated_at=updated_at,
        )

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
        self._require_change_request(repo, number)
        thread = ReviewThread(
            id=f"thread-{self._next_id()}", is_resolved=is_resolved, anchor=anchor, comments=tuple(comments)
        )
        self._threads.setdefault(repo, {}).setdefault(number, []).append(thread)
        self._version += 1
        return thread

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
        """Append a check run. A pending check has no completion time."""
        self._require_change_request(repo, number)
        started = self._tick()
        url = f"https://example.test/{repo.value}/runs/{self._next_id()}"
        check = Check(
            name=name,
            status=status,
            details_url=url if job_id is None else f"{url}/job/{job_id}",
            workflow_name=None,
            started_at=started,
            completed_at=None if status is CheckStatus.PENDING else started + timedelta(seconds=1),
            job_id=job_id,
        )
        self._checks.setdefault(repo, {}).setdefault(number, []).append(check)
        if required:
            self._required.add((repo, number, name))
        self._version += 1
        return check

    def add_workflow(self, repo: RepositoryRef, *, name: str) -> Workflow:
        workflow = Workflow(id=self._next_id(), name=name)
        self._workflows.setdefault(repo, []).append(workflow)
        self._version += 1
        return workflow

    def add_job(self, repo: RepositoryRef, *, job_id: str, failed_step: str | None = None, log: str = "") -> Job:
        job = Job(id=job_id, failed_step=failed_step)
        self._jobs.setdefault(repo, {})[job_id] = (job, log)
        self._version += 1
        return job

    def link_closing(self, repo: RepositoryRef, *, work_item: int, change_request: int) -> None:
        """Record that the change request closes the work item. Both must exist."""
        if not any(w.number == work_item for w in self._work_items.get(repo, [])):
            msg = f"work item {work_item} does not exist"
            raise ValueError(msg)
        if not any(c.number == change_request for c in self._change_requests.get(repo, [])):
            msg = f"change request {change_request} does not exist"
            raise ValueError(msg)
        self._links.setdefault(repo, []).append((work_item, change_request))
        self._version += 1

    # -- failure injection and inspection ------------------------------------------------------------------------

    def _check_injection(self, operation: str, *, apply: bool) -> None:
        if operation != "*" and operation not in _OPERATIONS:
            msg = f"unknown operation {operation!r}: write Interface.method or '*'"
            raise ValueError(msg)
        if apply and operation not in _WRITES:
            msg = f"apply=True is only for write operations, not {operation!r}"
            raise ValueError(msg)

    def fail_next(self, operation: str, error: CodeHostError, *, apply: bool = False) -> None:
        """The next call to ``operation`` (``Interface.method`` or ``"*"``) raises ``error``, then behavior is normal.

        ``apply=True`` (writes only) applies the write to the state first, then raises: "timed out but took effect".
        """
        self._check_injection(operation, apply=apply)
        self._next.setdefault(operation, []).append(_Injected(error, apply))

    def fail_always(self, operation: str, error: CodeHostError, *, apply: bool = False) -> None:
        """Every call to ``operation`` raises ``error`` until ``clear_failures``."""
        self._check_injection(operation, apply=apply)
        self._always[operation] = _Injected(error, apply)

    def clear_failures(self) -> None:
        self._failure = _Failure()
        self._next.clear()
        self._always.clear()

    def _injection(self, operation: str) -> _Injected | None:
        for key in (operation, "*"):
            queue = self._next.get(key)
            if queue:
                return queue.pop(0)
        for key in (operation, "*"):
            if key in self._always:
                return self._always[key]
        return None

    def _record(self, operation: str, args: tuple[object, ...], kwargs: Mapping[str, object], outcome: str) -> Call:
        call = Call(operation, args, dict(kwargs), outcome)
        self.calls.append(call)
        return call

    def _invoke(
        self,
        operation: str,
        args: tuple[object, ...],
        kwargs: Mapping[str, object],
        action: Callable[[], _T],
        *,
        injectable: bool = True,
    ) -> _T:
        """Run one capability call: apply injected failures, record the call, track whether it wrote."""
        injected = self._injection(operation) if injectable else None
        if injected is not None and not (injected.apply and operation in _WRITES):
            self._record(operation, args, kwargs, type(injected.error).__name__)
            raise injected.error
        before = self._version
        try:
            result = action()
        except Exception as exc:
            # An injection that was selected always wins: the caller asked for this error, even if the action failed.
            surfaced = exc if injected is None else injected.error
            call = self._record(operation, args, kwargs, type(surfaced).__name__)
            if self._version != before:
                self._writes.append(call)
            if injected is None:
                raise
            raise injected.error from exc
        outcome = "ok" if injected is None else type(injected.error).__name__
        call = self._record(operation, args, kwargs, outcome)
        if self._version != before:
            self._writes.append(call)
        if injected is not None:
            raise injected.error
        return result

    # -- bundle --------------------------------------------------------------------------------------------------

    def code_host(self) -> CodeHost:
        declared = self.declaration.capabilities

        def facet(capability: Capability, real: object) -> Any:
            if capability in declared:
                return real
            return _AbsentCapability(capability, _public_methods(getattr(interfaces, capability.value)))

        return CodeHost(
            session=facet(Capability.SESSION, _FakeSession(self)),
            repository=facet(Capability.REPOSITORY, _FakeRepository(self)),
            change_requests=facet(Capability.CHANGE_REQUESTS, _FakeChangeRequests(self)),
            discussion=facet(Capability.DISCUSSION, _FakeDiscussion(self)),
            checks=facet(Capability.CHECKS, _FakeChecks(self)),
            work_items=facet(Capability.WORK_ITEMS, _FakeWorkItems(self)),
            declaration=self.declaration,
        )

    def target(self) -> ConformanceTarget:
        own = f"https://example.invalid/{self._repository.value}.git"
        foreign = "https://example.invalid/someone/else.git"
        self.add_origin(self._repository, own)
        self.add_origin(RepositoryRef("someone/else"), foreign)
        return ConformanceTarget(
            host=self.code_host(),
            seeder=self,
            repository=self._repository,
            secret=self._token,
            origin_urls=(own,),
            foreign_origin_urls=(foreign,),
        )

    def _bound(self, operation: str) -> int | None:
        bounds = self.declaration.limits.list_bounds
        return bounds.per_operation.get(operation, bounds.default)


def _normalize_origin(url: str) -> str:
    """Trim whitespace, one trailing ``/`` and one ``.git``."""
    return url.strip().removesuffix("/").removesuffix(".git")


def _view(store: _PerChangeRequest[_T]) -> Mapping[RepositoryRef, Mapping[int, tuple[_T, ...]]]:
    return MappingProxyType({
        repo: MappingProxyType({number: tuple(items) for number, items in by_number.items()})
        for repo, by_number in store.items()
    })


class _Facet:
    def __init__(self, host: InMemoryCodeHost) -> None:
        self._host = host

    def _do(
        self,
        operation: str,
        action: Callable[[], _T],
        *args: object,
        injectable: bool = True,
        **kwargs: object,
    ) -> _T:
        return self._host._invoke(operation, args, kwargs, action, injectable=injectable)


class _FakeSession(_Facet):
    async def available(self) -> bool:  # NOSONAR python:S7503 - implements an async protocol
        # "Never raises": an injected failure does not apply to it.
        return self._do("Session.available", lambda: self._host._available, injectable=False)

    async def credential(self) -> Credential:  # NOSONAR python:S7503 - implements an async protocol
        return self._do("Session.credential", lambda: Credential(token=self._host._token))

    async def current_user(self) -> str:  # NOSONAR python:S7503 - implements an async protocol
        return self._do("Session.current_user", lambda: self._host._user)

    async def agent_environment_names(self) -> Sequence[str]:  # NOSONAR python:S7503 - implements an async protocol
        return self._do("Session.agent_environment_names", lambda: _AGENT_ENVIRONMENT_NAMES)

    async def agent_environment(  # NOSONAR python:S7503 - implements an async protocol
        self, base: Mapping[str, str] | None = None
    ) -> Mapping[str, str]:
        def action() -> Mapping[str, str]:
            # Base first, so a credential variable wins over a base entry of the same name.
            return {**(base or {}), **dict.fromkeys(_AGENT_ENVIRONMENT_NAMES, self._host._token)}

        return self._do("Session.agent_environment", action, base)


class _FakeRepository(_Facet):
    async def current(self) -> RepositoryRef:  # NOSONAR python:S7503 - implements an async protocol
        def action() -> RepositoryRef:
            if not self._host._repository.value:
                msg = "No repository is marked as the current one"
                raise ConfigurationError(msg)
            return self._host._repository

        return self._do("Repository.current", action)

    async def resolve(self, identity: str) -> RepositoryRef:  # NOSONAR python:S7503 - implements an async protocol
        def action() -> RepositoryRef:
            if not identity:
                msg = "Repository identity is empty"
                raise ConfigurationError(msg)
            return RepositoryRef(identity)

        return self._do("Repository.resolve", action, identity)

    async def default_branch(self, repo: RepositoryRef) -> str:  # NOSONAR python:S7503 - implements an async protocol
        return self._do("Repository.default_branch", lambda: self._host._default_branch, repo)

    async def display_name(self, repo: RepositoryRef) -> str:  # NOSONAR python:S7503 - implements an async protocol
        return self._do("Repository.display_name", lambda: repo.value, repo)

    async def origin_matches(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, origin_url: str
    ) -> bool:
        # "Never raises": an injected failure does not apply to it.
        return self._do(
            "Repository.origin_matches",
            lambda: _normalize_origin(origin_url) in self._host._origins.get(repo, ()),
            repo,
            origin_url,
            injectable=False,
        )


class _FakeChangeRequests(_Facet):
    def _find(self, repo: RepositoryRef, number: int) -> ChangeRequest:
        for change_request in self._host._change_requests.get(repo, []):
            if change_request.number == number:
                return change_request
        msg = f"change request {number} not found"
        raise CodeHostError(msg)

    async def for_current_branch(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef
    ) -> ChangeRequest:
        def action() -> ChangeRequest:
            self._host.require_client()
            current = self._host._current_change_request
            if current is None:
                raise NoChangeRequestError(NO_CHANGE_REQUEST_TEXT)
            try:
                return self._find(repo, current)
            except CodeHostError:
                raise NoChangeRequestError(NO_CHANGE_REQUEST_TEXT) from None

        return self._do("ChangeRequests.for_current_branch", action, repo)

    async def get(self, repo: RepositoryRef, number: int) -> ChangeRequest:  # NOSONAR python:S7503 - async protocol
        return self._do("ChangeRequests.get", lambda: self._find(repo, number), repo, number)

    async def state(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int
    ) -> ChangeRequestState:
        return self._do("ChangeRequests.state", lambda: self._find(repo, number).state, repo, number)

    async def find_by_branch(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, branch: str, *, state: ChangeRequestState | None = ChangeRequestState.OPEN
    ) -> Sequence[ChangeRequest]:
        def action() -> list[ChangeRequest]:
            matches = [
                c
                for c in self._host._change_requests.get(repo, [])
                if c.head_reference == branch and (state is None or c.state is state)
            ]
            return matches[::-1]  # the most recent first

        return self._do("ChangeRequests.find_by_branch", action, repo, branch, state=state)

    async def create_draft(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, *, head: str, base: str, title: str, body: str
    ) -> ChangeRequest:
        def action() -> ChangeRequest:
            limit = self._host.declaration.limits.max_change_request_body_chars
            if len(body) > limit:
                msg = f"change request body is {len(body)} characters, over the limit of {limit}"
                raise CodeHostError(msg)
            for existing in self._host._change_requests.get(repo, []):
                if (
                    existing.state is ChangeRequestState.OPEN
                    and existing.head_reference == head
                    and existing.base_reference == base
                ):
                    msg = f"a change request for {head} into {base} already exists"
                    raise CodeHostError(msg)
            return self._host.add_change_request(
                repo,
                head_reference=head,
                base_reference=base,
                title=title,
                body=body,
                is_draft=True,
                author=self._host._user,
            )

        return self._do("ChangeRequests.create_draft", action, repo, head=head, base=base, title=title, body=body)

    async def list(  # NOSONAR python:S7503 - implements an async protocol
        self,
        repo: RepositoryRef,
        *,
        state: ChangeRequestState = ChangeRequestState.OPEN,
        author: str | None = None,
        assignee: str | None = None,
        requested_reviewer: str | None = None,
    ) -> Sequence[ChangeRequest]:
        def action() -> list[ChangeRequest]:
            # Filters are logins. An empty string means "no filter". Change requests carry no assignees: a login
            # filter on assignee matches nothing.
            found = [
                c
                for c in self._host._change_requests.get(repo, [])
                if c.state is state
                and (not author or (c.author is not None and c.author.login == author))
                and (not requested_reviewer or requested_reviewer in {u.login for u in c.requested_reviewers})
            ]
            if assignee:
                found = []
            bound = self._host._bound("ChangeRequests.list")
            return found if bound is None else found[:bound]

        return self._do(
            "ChangeRequests.list",
            action,
            repo,
            state=state,
            author=author,
            assignee=assignee,
            requested_reviewer=requested_reviewer,
        )

    async def find_by_commit(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, revision: str
    ) -> Sequence[ChangeRequest]:
        def action() -> list[ChangeRequest]:
            commits = self._host._commits.get(repo, {})
            return [
                c
                for c in self._host._change_requests.get(repo, [])
                if c.head_revision == revision or any(k.revision == revision for k in commits.get(c.number, []))
            ]

        return self._do("ChangeRequests.find_by_commit", action, repo, revision)

    async def commits(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int
    ) -> Sequence[CommitInfo]:
        def action() -> list[CommitInfo]:
            self._find(repo, number)
            return list(self._host._commits.get(repo, {}).get(number, []))

        return self._do("ChangeRequests.commits", action, repo, number)

    async def reviews(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int
    ) -> Sequence[Review]:
        def action() -> list[Review]:
            self._find(repo, number)
            return list(self._host._reviews.get(repo, {}).get(number, []))

        return self._do("ChangeRequests.reviews", action, repo, number)

    def _replace(self, repo: RepositoryRef, updated: ChangeRequest) -> None:
        items = self._host._change_requests[repo]
        index = next(i for i, c in enumerate(items) if c.number == updated.number)
        items[index] = updated
        self._host._version += 1

    async def squash_merge(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, *, expected_head: str
    ) -> None:
        def action() -> None:
            change_request = self._find(repo, number)
            if change_request.head_revision != expected_head:
                msg = f"head revision of change request {number} is not {expected_head}"
                raise CodeHostError(msg)
            if change_request.state is not ChangeRequestState.OPEN:
                msg = f"change request {number} is not open"
                raise CodeHostError(msg)
            merged = replace(change_request, state=ChangeRequestState.MERGED)
            self._replace(repo, merged)  # NOSONAR python:S5655 - dataclasses.replace returns a ChangeRequest

        self._do("ChangeRequests.squash_merge", action, repo, number, expected_head=expected_head)

    async def request_reviewer(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, login: str
    ) -> None:
        def action() -> None:
            change_request = self._find(repo, number)
            if login not in {u.login for u in change_request.requested_reviewers}:
                reviewers = (*change_request.requested_reviewers, User(login))
                updated = replace(change_request, requested_reviewers=reviewers)
                self._replace(repo, updated)  # NOSONAR python:S5655 - dataclasses.replace returns a ChangeRequest

        self._do("ChangeRequests.request_reviewer", action, repo, number, login)

    async def approve(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, *, head_revision: str
    ) -> None:
        def action() -> None:
            self._find(repo, number)
            self._host.add_review(
                repo, number, author=self._host._user, state=ReviewState.APPROVED, revision=head_revision
            )

        self._do("ChangeRequests.approve", action, repo, number, head_revision=head_revision)

    async def viewed_files(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int
    ) -> Mapping[str, bool]:
        def action() -> Mapping[str, bool]:
            self._find(repo, number)
            return dict(self._host._viewed.get((repo, number), {}))

        return self._do("ChangeRequests.viewed_files", action, repo, number)

    async def mark_viewed(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, path: str
    ) -> None:
        def action() -> None:
            self._find(repo, number)
            viewed = self._host._viewed.setdefault((repo, number), {})
            if not viewed.get(path, False):  # marking a viewed file again is a no-op
                viewed[path] = True
                self._host._version += 1

        self._do("ChangeRequests.mark_viewed", action, repo, number, path)


class _FakeWorkItems(_Facet):
    async def get(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int
    ) -> WorkItem | None:
        def action() -> WorkItem | None:
            return next((w for w in self._host._work_items.get(repo, []) if w.number == number), None)

        return self._do("WorkItems.get", action, repo, number)

    async def list_open(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, *, assignee: str | None = None, label: str | None = None
    ) -> Sequence[WorkItem]:
        def action() -> list[WorkItem]:
            # An empty string means "no filter", as a consumer passes label="" when it has no label to filter on.
            found = [
                w
                for w in self._host._work_items.get(repo, [])
                if w.state is WorkItemState.OPEN
                and (not assignee or assignee in {u.login for u in w.assignees})
                and (not label or label in w.labels)
            ]
            bound = self._host._bound("WorkItems.list_open")
            return found if bound is None else found[:bound]

        return self._do("WorkItems.list_open", action, repo, assignee=assignee, label=label)

    async def remove_label(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, label: str
    ) -> None:
        def action() -> None:
            if not self._host.declaration.supports_operation(REMOVE_LABEL):
                msg = "WorkItems.remove_label is not supported by this host"
                raise UnsupportedCapabilityError(msg, capability="WorkItems")
            items = self._host._work_items.get(repo, [])
            index = next((i for i, w in enumerate(items) if w.number == number), None)
            if index is None:
                msg = f"work item {number} not found"
                raise CodeHostError(msg)
            if label not in self._host._labels.get(repo, set()):
                msg = f"label {label!r} does not exist in the repository"
                raise CodeHostError(msg)
            item = items[index]
            if label in item.labels:  # a label the item does not carry is a no-op
                items[index] = replace(item, labels=tuple(x for x in item.labels if x != label))
                self._host._version += 1

        self._do(REMOVE_LABEL, action, repo, number, label)

    def _require_supported(self, operation: str) -> None:
        if not self._host.declaration.supports_operation(operation):
            msg = f"{operation} is not supported by this host"
            raise UnsupportedCapabilityError(msg, capability="WorkItems")

    def _require_work_item(self, repo: RepositoryRef, number: int) -> int:
        items = self._host._work_items.get(repo, [])
        index = next((i for i, w in enumerate(items) if w.number == number), None)
        if index is None:
            msg = f"work item {number} not found"
            raise CodeHostError(msg)
        return index

    async def update_body(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, body: str
    ) -> None:
        def action() -> None:
            self._require_supported(UPDATE_BODY)
            limit = self._host.declaration.limits.max_work_item_body_chars
            if len(body) > limit:
                msg = f"work item body is {len(body)} characters, over the limit of {limit}"
                raise CodeHostError(msg)
            index = self._require_work_item(repo, number)
            items = self._host._work_items[repo]
            if items[index].body != body:
                items[index] = replace(items[index], body=body)
                self._host._version += 1

        self._do(UPDATE_BODY, action, repo, number, body)

    async def post_comment(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, body: str
    ) -> Comment:
        def action() -> Comment:
            self._require_supported(WORK_ITEM_POST_COMMENT)
            self._host.require_client()
            self._require_work_item(repo, number)
            text = append_disclaimer(body) if self._host._disclaimer else body
            comment = self._host._new_comment(repo, number, User(self._host._user), text)
            self._host._comments.setdefault(repo, {}).setdefault(number, []).append(comment)
            self._host._version += 1
            return comment

        return self._do(WORK_ITEM_POST_COMMENT, action, repo, number, body)

    async def closing_change_requests(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int
    ) -> Sequence[ChangeRequest]:
        def action() -> list[ChangeRequest]:
            by_number = {c.number: c for c in self._host._change_requests.get(repo, [])}
            return [by_number[cr] for wi, cr in self._host._links.get(repo, []) if wi == number]

        return self._do("WorkItems.closing_change_requests", action, repo, number)

    async def open_change_request_bodies(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef
    ) -> Sequence[ChangeRequest]:
        def action() -> list[ChangeRequest]:
            found = [c for c in self._host._change_requests.get(repo, []) if c.state is ChangeRequestState.OPEN]
            bound = self._host._bound("WorkItems.open_change_request_bodies")
            return found if bound is None else found[:bound]

        return self._do("WorkItems.open_change_request_bodies", action, repo)

    async def linked_work_items(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int
    ) -> Sequence[WorkItem]:
        def action() -> list[WorkItem]:
            by_number = {w.number: w for w in self._host._work_items.get(repo, [])}
            return [by_number[wi] for wi, cr in self._host._links.get(repo, []) if cr == number]

        return self._do("WorkItems.linked_work_items", action, repo, number)


def _truncate(text: str, limit: int, reserve: int) -> str:
    """Cut ``text`` so that ``reserve`` more characters still fit in ``limit``; the notice replaces the cut part."""
    return (
        text if len(text) + reserve <= limit else text[: limit - len(_TRUNCATION_NOTICE) - reserve] + _TRUNCATION_NOTICE
    )


class _FakeDiscussion(_Facet):
    def _decorate(self, body: str) -> str:
        """The single place where the disclaimer is appended to posted text (unchanged when the switch is off)."""
        return append_disclaimer(body) if self._host._disclaimer else body

    def _reserve(self) -> int:
        """The single place where room for the disclaimer is reserved in a truncated body."""
        return DISCLAIMER_SUFFIX_LEN if self._host._disclaimer else 0

    def _fit(self, text: str, limit: int) -> str:
        """Cut ``text`` to leave room for the disclaimer, then append it: the result ends with it and fits ``limit``."""
        return self._decorate(_truncate(text, limit, self._reserve()))

    async def comments_script(self) -> Path:  # NOSONAR python:S7503 - implements an async protocol
        """The fake host models no script of its own; it serves the reference host's file."""
        return _COMMENTS_SCRIPT

    async def prompt_variables(self) -> Mapping[str, str]:  # NOSONAR python:S7503 - implements an async protocol
        """The values given to ``InMemoryCodeHost(prompt_variables=...)``; the reference host's by default."""
        return self._host._prompt_variables

    def _attempt(self, *, inline: bool) -> str | None:
        """Count one post attempt. Raise an injected error. Return a rejection reason, or None to accept."""
        host = self._host
        host._attempts += 1
        failure = host._failure
        if failure.error is not None:
            raise failure.error
        if failure.reject_all is not None:
            return failure.reject_all
        if inline and failure.reject_inline is not None:
            return failure.reject_inline
        return None

    async def post_review(  # NOSONAR python:S7503 - implements an async protocol
        self,
        repo: RepositoryRef,
        number: int,
        *,
        body: str,
        inline_comments: Sequence[InlineComment],
        head_revision: str | None = None,
        fallback_body: str | None = None,
    ) -> ReviewPostResult:
        def action() -> ReviewPostResult:
            self._host.require_client()
            limits = self._host.declaration.limits
            text = self._fit(body, limits.max_review_body_chars)
            inline = inline_comments[: limits.max_inline_comments_per_review]
            reason = self._attempt(inline=bool(inline))
            if reason is None:
                self._host._posts.append(
                    PostedItem("review", text, len(inline), tuple(self._decorate(c.body) for c in inline))
                )
                self._host._version += 1
                return ReviewPostResult(fell_back=False, review=None, comment=None)
            fallback = text if fallback_body is None else self._fit(fallback_body, limits.max_review_body_chars)
            fallback_reason = self._attempt(inline=False)
            if fallback_reason is not None:
                msg = f"Review posting failed: {fallback_reason}"
                raise CodeHostError(msg)
            self._host._posts.append(PostedItem("comment", fallback))
            self._host._version += 1
            return ReviewPostResult(fell_back=True, review=None, comment=None, reason=reason)

        return self._do(
            "Discussion.post_review",
            action,
            repo,
            number,
            body=body,
            inline_comments=inline_comments,
            head_revision=head_revision,
            fallback_body=fallback_body,
        )

    async def comments(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int
    ) -> Sequence[Comment]:
        def action() -> list[Comment]:
            return list(self._host._comments.get(repo, {}).get(number, []))

        return self._do("Discussion.comments", action, repo, number)

    async def comment_reactions(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, comment_id: str
    ) -> Sequence[Reaction]:
        def action() -> list[Reaction]:
            return list(self._host._reactions.get((repo, comment_id), []))

        return self._do("Discussion.comment_reactions", action, repo, comment_id)

    async def review_threads(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int
    ) -> Sequence[ReviewThread]:
        def action() -> list[ReviewThread]:
            return list(self._host._threads.get(repo, {}).get(number, []))

        return self._do("Discussion.review_threads", action, repo, number)

    async def post_comment(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, body: str
    ) -> Comment:
        def action() -> Comment:
            self._host.require_client()
            comment = self._host._new_comment(repo, number, User(self._host._user), self._decorate(body))
            self._host._comments.setdefault(repo, {}).setdefault(number, []).append(comment)
            self._host._version += 1
            return comment

        return self._do("Discussion.post_comment", action, repo, number, body)

    async def reply(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, thread_id: str, body: str
    ) -> Comment:
        def action() -> Comment:
            threads = self._host._threads.get(repo, {}).get(number, [])
            index = next((i for i, t in enumerate(threads) if t.id == thread_id), None)
            if index is None:
                msg = f"review thread {thread_id!r} not found"
                raise CodeHostError(msg)
            comment = self._host._new_comment(repo, number, User(self._host._user), self._decorate(body))
            thread = threads[index]
            threads[index] = replace(thread, comments=(*thread.comments, comment))
            self._host._version += 1
            return comment

        return self._do("Discussion.reply", action, repo, number, thread_id, body)


class _FakeChecks(_Facet):
    async def list_checks(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef, number: int, *, required_only: bool = False
    ) -> Sequence[Check]:
        def action() -> list[Check]:
            found = list(self._host._checks.get(repo, {}).get(number, []))
            if required_only:
                found = [c for c in found if (repo, number, c.name) in self._host._required]
            return found

        return self._do("Checks.list_checks", action, repo, number, required_only=required_only)

    async def list_workflows(  # NOSONAR python:S7503 - implements an async protocol
        self, repo: RepositoryRef
    ) -> Sequence[Workflow]:
        return self._do("Checks.list_workflows", lambda: list(self._host._workflows.get(repo, [])), repo)

    async def failed_log(self, repo: RepositoryRef, check: Check) -> str:  # NOSONAR python:S7503 - async protocol
        def action() -> str:
            if check.job_id is None:
                msg = f"check {check.name!r} has no job to read a log from"
                raise CodeHostError(msg)
            found = self._host._jobs.get(repo, {}).get(check.job_id)
            if found is None:
                msg = f"job {check.job_id!r} not found"
                raise CodeHostError(msg)
            return found[1]

        return self._do("Checks.failed_log", action, repo, check)

    async def get_job(self, repo: RepositoryRef, job_id: str) -> Job:  # NOSONAR python:S7503 - async protocol
        def action() -> Job:
            found = self._host._jobs.get(repo, {}).get(job_id)
            if found is None:
                msg = f"job {job_id!r} not found"
                raise CodeHostError(msg)
            return found[0]

        return self._do("Checks.get_job", action, repo, job_id)


@dataclass(frozen=True)
class FakeOptions:
    """Options of the fake registration."""

    repository: str = "example/repo"
    user: str = "fake-user"


def _create_fake(
    options: FakeOptions, token_cmd: TokenCmd, working_directory: Path | None = None, *, disclaimer: bool = True
) -> CodeHost:
    """Factory of ``FAKE_REGISTRATION``. The fake runs no command, so the token command and directory are unused."""
    return InMemoryCodeHost(repository=options.repository, user=options.user, disclaimer=disclaimer).code_host()


FAKE_REGISTRATION = HostRegistration(
    interface_version=CODE_HOST_INTERFACE_VERSION,
    options_model=FakeOptions,
    factory=_create_fake,
    supports_disclaimer_opt_out=True,
)
