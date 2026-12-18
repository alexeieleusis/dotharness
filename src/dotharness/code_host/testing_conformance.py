# A shipped test suite: plain asserts and AssertionError messages are the point.
# ruff: noqa: S101, TRY003
"""Conformance suite for code hosts.

``CodeHostConformance`` is a base class of behavior tests that every host must pass. A host author subclasses it
and overrides ``make_target``. Re-exported by ``dotharness.code_host.testing``.

This module imports no ``pytest``: the suite uses plain ``assert`` and the base class holds ``async def test_...``
coroutines, so whatever runner collects the subclass runs them. It imports nothing from ``vibe_heal``.
Examples use the placeholder token ``<token>``.
"""

import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from dotharness.code_host import interfaces
from dotharness.code_host.declarations import (
    REMOVE_LABEL,
    UPDATE_BODY,
    WORK_ITEM_POST_COMMENT,
    Anchor,
    Capability,
)
from dotharness.code_host.errors import (
    AuthenticationError,
    CodeHostError,
    CodeHostTimeoutError,
    ConfigurationError,
    NoChangeRequestError,
    UnsupportedCapabilityError,
)
from dotharness.code_host.limits import DISCLAIMER, DISCLAIMER_SEPARATOR
from dotharness.code_host.models import (
    ChangeRequestState,
    Check,
    CheckStatus,
    Comment,
    Credential,
    InlineComment,
    RepositoryRef,
    ReviewPostResult,
    ReviewState,
    User,
    WorkItemState,
)
from dotharness.code_host.testing_contracts import (
    _EPOCH,
    NO_CHANGE_REQUEST_TEXT,
    SECRET,
    ConformanceTarget,
    _public_methods,
)


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.text: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.text.append(record.getMessage())
        if record.exc_text:
            self.text.append(record.exc_text)


def _chain(exc: BaseException | None) -> list[BaseException]:
    seen: list[BaseException] = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        exc = exc.__cause__ or exc.__context__
    return seen


def _comment(comment_id: str, author: str, body: str) -> Comment:
    """A comment for ``HostSeeder.add_thread``."""
    return Comment(id=comment_id, author=User(author), body=body, created_at=_EPOCH, url=None)


def _dummy_args(method: Callable[..., Any]) -> tuple[list[Any], dict[str, Any]]:
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    for p in inspect.signature(method).parameters.values():
        if p.name == "self" or p.default is not inspect.Parameter.empty or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        dummies: dict[str, Any] = {"repo": RepositoryRef("example/repo"), "number": 1}
        value = dummies.get(p.name, "x")
        if p.kind is p.KEYWORD_ONLY:
            kwargs[p.name] = value
        else:
            args.append(value)
    return args, kwargs


def _without_disclaimer(body: str) -> str:
    """Assert that ``body`` ends with the disclaimer (B-DIS-4) and return it without the disclaimer and separator.

    Only the constants are imported, never the append function: the contract checks behavior, so a host need not
    use the same code to satisfy it."""
    assert body.endswith(DISCLAIMER), body[-120:]
    return body.removesuffix(DISCLAIMER).removesuffix(DISCLAIMER_SEPARATOR)


class CodeHostConformance:
    """Behavior tests every host must pass.

    Subclass it and override ``make_target``. Behavior ids B-NCR, B-REV, B-LIM, B-ERR, B-SEC, B-SES-3, B-REP-3,
    B-CR-1, B-CR-2, B-CR-5 and B-WI-1..5 are listed in docs/design/code-host.md, "Behaviors asserted". A group runs
    only for a declared capability (B-ERR-4 covers an undeclared one). A declared operation the host does not
    implement goes in ``HostDeclaration.unsupported_operations``: the suite then asserts that it raises.
    """

    async def make_target(self) -> ConformanceTarget:  # NOSONAR python:S7503 - subclasses await their host setup
        """Return a fresh host and its seeder for one test."""
        raise NotImplementedError

    async def _post(
        self,
        target: ConformanceTarget,
        *,
        fallback_body: str | None = None,
        inline: int = 1,
        body: str = "given body",
    ) -> ReviewPostResult:
        comments = [InlineComment(f"c{i}", Anchor("src/a.py", i + 1, "RIGHT")) for i in range(inline)]
        return await target.host.discussion.post_review(
            target.repository, 7, body=body, inline_comments=comments, fallback_body=fallback_body
        )

    # -- session and change request ------------------------------------------------------------------------------

    async def test_available_returns_bool(self) -> None:
        """B-NCR-1: available() returns a bool and does not raise, available or not."""
        target = await self.make_target()
        assert await target.host.session.available() is True
        target.seeder.set_available(False)
        assert await target.host.session.available() is False

    async def test_for_current_branch_returns_number_and_base(self) -> None:
        """B-NCR-2: for_current_branch returns the change request number and base."""
        target = await self.make_target()
        target.seeder.set_current_change_request(73, "release")
        cr = await target.host.change_requests.for_current_branch(target.repository)
        assert cr.number == 73
        assert cr.base_reference == "release"

    async def test_no_change_request_error_text(self) -> None:
        """B-NCR-3: no change request raises NoChangeRequestError (a CodeHostError) with the standard text."""
        target = await self.make_target()
        target.seeder.set_current_change_request(None)
        try:
            await target.host.change_requests.for_current_branch(target.repository)
        except NoChangeRequestError as exc:
            assert isinstance(exc, CodeHostError)
            assert NO_CHANGE_REQUEST_TEXT in str(exc)
        else:
            raise AssertionError("NoChangeRequestError not raised")

    async def test_unavailable_client_raises_oserror(self) -> None:
        """B-NCR-4: an unavailable host client raises OSError from for_current_branch and post_review."""
        target = await self.make_target()
        target.seeder.set_available(False)
        for call in (
            target.host.change_requests.for_current_branch(target.repository),
            self._post(target),
        ):
            try:
                await call
            except OSError:
                pass
            else:
                raise AssertionError("OSError not raised")
        assert target.seeder.posts() == []

    # -- post_review ---------------------------------------------------------------------------------------------

    async def test_post_review_without_fallback(self) -> None:
        """B-REV-1: an accepted review posts body and inline comments as given; fell_back false; reason None."""
        target = await self.make_target()
        result = await self._post(target, inline=2)
        assert result.fell_back is False
        assert result.reason is None
        (post,) = target.seeder.posts()
        assert (post.kind, _without_disclaimer(post.body), post.inline_count) == ("review", "given body", 2)
        assert [_without_disclaimer(b) for b in post.inline_bodies] == ["c0", "c1"]  # B-DIS-4: inline comments too

    async def test_post_review_with_fallback(self) -> None:
        """B-REV-2: a rejected review falls back to one top-level comment; fell_back true; reason has the cause."""
        target = await self.make_target()
        target.seeder.reject_inline_reviews("line could not be resolved")
        result = await self._post(target)
        assert result.fell_back is True
        assert result.reason is not None
        assert "line could not be resolved" in result.reason
        posts = target.seeder.posts()
        assert [p.kind for p in posts] == ["comment"]
        assert posts[0].inline_count == 0
        assert _without_disclaimer(posts[0].body) == "given body"  # no fallback_body: the given body is the comment
        assert posts[0].inline_bodies == ()

    async def test_fallback_body_posted(self) -> None:
        """B-REV-3: with a fallback_body the fallback comment is that text."""
        target = await self.make_target()
        target.seeder.reject_inline_reviews("rejected")
        result = await self._post(target, fallback_body="fallback text")
        assert result.fell_back is True
        (post,) = target.seeder.posts()
        assert (post.kind, _without_disclaimer(post.body)) == ("comment", "fallback text")

    async def test_reason_only_when_fell_back(self) -> None:
        """B-REV-4: reason is set if and only if fell_back is true."""
        target = await self.make_target()
        ok = await self._post(target)
        assert ok.fell_back is False
        assert ok.reason is None
        target.seeder.reject_inline_reviews("nope")
        fell = await self._post(target)
        assert fell.fell_back is True
        assert fell.reason

    async def test_no_fallback_after_timeout_auth_or_unsupported(self) -> None:
        """B-REV-5: CodeHostTimeoutError, AuthenticationError and UnsupportedCapabilityError propagate without fallback."""
        errors: list[Callable[[], Exception]] = [
            lambda: CodeHostTimeoutError("post timed out", write=True),
            lambda: AuthenticationError("not authenticated"),
            lambda: UnsupportedCapabilityError("not supported", capability="Discussion"),
        ]
        for make_error in errors:
            target = await self.make_target()
            expected = make_error()
            target.seeder.fail_posts_with(expected)
            try:
                await self._post(target)
            except CodeHostError as exc:
                assert type(exc) is type(expected)
            else:
                raise AssertionError(f"{type(expected).__name__} not raised")
            assert target.seeder.post_attempts() == 1, type(expected).__name__
            assert target.seeder.posts() == []

    async def test_single_fallback_only(self) -> None:
        """B-REV-6: when the fallback also fails there is no third attempt; a CodeHostError propagates."""
        target = await self.make_target()
        target.seeder.reject_all_posts("everything rejected")
        try:
            await self._post(target)
        except CodeHostError as exc:
            assert not isinstance(exc, (CodeHostTimeoutError, AuthenticationError, UnsupportedCapabilityError))
        else:
            raise AssertionError("CodeHostError not raised")
        assert target.seeder.post_attempts() == 2
        assert target.seeder.posts() == []

    # -- preview and limits --------------------------------------------------------------------------------------

    async def test_declared_limits(self) -> None:
        """B-LIM-1: the host declares 50 inline comments and 60000 body characters."""
        target = await self.make_target()
        limits = target.host.declaration.limits
        assert limits.max_inline_comments_per_review == 50
        assert limits.max_review_body_chars == 60_000

    async def test_inline_comments_capped(self) -> None:
        """B-LIM-2: a review posts at most the declared number of inline comments."""
        target = await self.make_target()
        cap = target.host.declaration.limits.max_inline_comments_per_review
        await self._post(target, inline=cap + 10)
        (post,) = target.seeder.posts()
        assert post.inline_count == cap

    async def test_body_truncated_with_notice(self) -> None:
        """B-LIM-3: a body or fallback body above the declared limit is cut to the limit and ends with a notice."""
        target = await self.make_target()
        limit = target.host.declaration.limits.max_review_body_chars
        await self._post(target, body="x" * (limit + 5_000))
        (post,) = target.seeder.posts()
        assert len(post.body) <= limit
        assert "truncated" in post.body[-200:].lower()
        assert post.body.endswith(DISCLAIMER)  # B-DIS-4: the disclaimer survives truncation and stays last
        target = await self.make_target()
        target.seeder.reject_inline_reviews("rejected")
        await self._post(target, fallback_body="y" * (limit + 5_000))
        (post,) = target.seeder.posts()
        assert len(post.body) <= limit
        assert "truncated" in post.body[-200:].lower()
        assert post.body.endswith(DISCLAIMER)

    async def test_review_texts_end_with_disclaimer(self) -> None:
        """B-DIS-4: the review body, the fallback body and every inline comment end with the disclaimer."""
        target = await self.make_target()
        await self._post(target, inline=3)
        (post,) = target.seeder.posts()
        assert post.body.endswith(DISCLAIMER)
        assert len(post.inline_bodies) == post.inline_count == 3
        assert all(b.endswith(DISCLAIMER) for b in post.inline_bodies)
        target = await self.make_target()
        target.seeder.reject_inline_reviews("rejected")
        await self._post(target, body="main", fallback_body="fallback", inline=2)
        (post,) = target.seeder.posts()
        assert post.kind == "comment"
        assert post.body.endswith(DISCLAIMER)
        assert _without_disclaimer(post.body) == "fallback"

    async def test_marker_stays_before_disclaimer(self) -> None:
        """B-DIS-4: text that ends with a marker keeps it; the disclaimer comes after the marker."""
        target = await self.make_target()
        await self._post(target, body="text\n<!-- marker:x -->")
        (post,) = target.seeder.posts()
        assert post.body.startswith("text\n<!-- marker:x -->")
        assert post.body.endswith(DISCLAIMER)

    # -- helpers for the per-capability groups -------------------------------------------------------------------

    @staticmethod
    def _declares(target: ConformanceTarget, capability: Capability) -> bool:
        """False when the capability is undeclared. B-ERR-4 covers it instead of its group."""
        return capability in target.host.declaration.capabilities

    @staticmethod
    async def _unsupported_op(target: ConformanceTarget, operation: str, make_call: Callable[[], Any]) -> bool:
        """When the target lists ``operation`` as unsupported, assert that it raises and return True."""
        if operation not in target.unsupported:
            return False
        try:
            await make_call()
        except UnsupportedCapabilityError as exc:
            assert exc.capability == operation.split(".")[0], operation
        else:
            raise AssertionError(f"{operation} is listed as unsupported but did not raise")
        return True

    # -- session and repository ----------------------------------------------------------------------------------

    async def test_credential_repr_hides_token(self) -> None:
        """B-SES-3: credential() returns a Credential whose repr does not contain the token."""
        target = await self.make_target()
        if not self._declares(target, Capability.SESSION):
            return
        if await self._unsupported_op(target, "Session.credential", target.host.session.credential):
            return
        credential = await target.host.session.credential()
        assert isinstance(credential, Credential)
        assert credential.token
        assert credential.token not in repr(credential)

    async def test_origin_matches(self) -> None:
        """B-REP-4: a seeded URL of the target repository matches; another repository, an empty string, garbage and
        another host's URL do not; none of them raises."""
        target = await self.make_target()
        if not self._declares(target, Capability.REPOSITORY):
            return
        repository = target.host.repository
        assert target.origin_urls, "host must supply origin_urls for B-REP-4"
        assert target.foreign_origin_urls, "host must supply foreign_origin_urls for B-REP-4"
        for url in target.origin_urls:
            assert await repository.origin_matches(target.repository, url) is True
        for url in target.foreign_origin_urls:
            assert await repository.origin_matches(target.repository, url) is False
        for url in ("", "not a url", "https://other-host.invalid/example/repo.git"):
            assert await repository.origin_matches(target.repository, url) is False

    async def test_repository_current_default_branch_display_name(self) -> None:
        """B-REP-3: current() is the target repository, default_branch() the seeded name, display_name() a str."""
        target = await self.make_target()
        if not self._declares(target, Capability.REPOSITORY):
            return
        target.seeder.set_default_branch("trunk")
        current = await target.host.repository.current()
        assert current == target.repository
        assert await target.host.repository.default_branch(current) == "trunk"
        if await self._unsupported_op(
            target, "Repository.display_name", lambda: target.host.repository.display_name(current)
        ):
            return
        name = await target.host.repository.display_name(current)
        assert isinstance(name, str)
        assert name

    # -- discussion script ---------------------------------------------------------------------------------------

    async def test_comments_script_is_an_existing_python_file(self) -> None:
        """B-DIS-1: comments_script returns the path of an existing stdlib-only script file."""
        target = await self.make_target()
        if not self._declares(target, Capability.DISCUSSION):
            return
        path = await target.host.discussion.comments_script()
        assert path.is_file()
        assert path.suffix == ".py"
        text = path.read_text(encoding="utf-8")
        assert "import dotharness" not in text
        assert "from dotharness" not in text

    # -- change requests -----------------------------------------------------------------------------------------

    async def test_get_returns_seeded_change_request(self) -> None:
        """B-CR-1: get returns the seeded number, state and head revision. A missing number raises CodeHostError."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo = target.repository
        merged = target.seeder.add_change_request(
            repo, head_reference="feature/a", head_revision="abc123", state=ChangeRequestState.MERGED
        )
        open_one = target.seeder.add_change_request(repo, head_reference="feature/b", head_revision="def456")
        for seeded in (merged, open_one):
            got = await target.host.change_requests.get(repo, seeded.number)
            assert got.number == seeded.number
            assert got.state is seeded.state
            assert got.head_revision == seeded.head_revision
            assert await target.host.change_requests.state(repo, seeded.number) is seeded.state
        for call in (
            lambda: target.host.change_requests.get(repo, open_one.number + 100),
            lambda: target.host.change_requests.state(repo, open_one.number + 100),
        ):
            try:
                await call()
            except UnsupportedCapabilityError:
                raise AssertionError("a missing number must raise a plain CodeHostError") from None
            except CodeHostError:
                pass
            else:
                raise AssertionError("CodeHostError not raised")

    async def test_find_by_branch_honors_state(self) -> None:
        """B-CR-2: find_by_branch returns the change requests of the branch, by state (default open)."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo, seeder, crs = target.repository, target.seeder, target.host.change_requests
        closed = seeder.add_change_request(repo, head_reference="feature/a", state=ChangeRequestState.CLOSED)
        open_one = seeder.add_change_request(repo, head_reference="feature/a")
        seeder.add_change_request(repo, head_reference="feature/b")
        found = await crs.find_by_branch(repo, "feature/a")
        assert [c.number for c in found] == [open_one.number]
        assert found[0].head_reference == "feature/a"
        closed_found = await crs.find_by_branch(repo, "feature/a", state=ChangeRequestState.CLOSED)
        assert [c.number for c in closed_found] == [closed.number]
        # Any state: the most recent match comes first.
        any_state = await crs.find_by_branch(repo, "feature/a", state=None)
        assert any_state
        assert any_state[0].number == open_one.number
        assert await crs.find_by_branch(repo, "feature/none") == []
        assert await crs.find_by_branch(repo, "feature/none", state=None) == []

    async def test_create_draft_is_visible_and_unique(self) -> None:
        """B-CR-5: create_draft returns a draft that get and find_by_branch see. A second one for it raises."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo, crs = target.repository, target.host.change_requests
        created = await crs.create_draft(repo, head="feature/new", base="main", title="A title", body="A body")
        assert created.is_draft is True
        assert created.number > 0
        assert created.state is ChangeRequestState.OPEN
        assert (await crs.get(repo, created.number)).number == created.number
        assert [c.number for c in await crs.find_by_branch(repo, "feature/new")] == [created.number]
        try:
            await crs.create_draft(repo, head="feature/new", base="main", title="Again", body="")
        except UnsupportedCapabilityError:
            raise AssertionError("a duplicate must raise a plain CodeHostError") from None
        except CodeHostError:
            pass
        else:
            raise AssertionError("CodeHostError not raised")

    async def test_create_draft_rejects_body_over_limit(self) -> None:
        """B-CR-9: create_draft rejects a body over the declared limit with CodeHostError. Exactly the limit is stored."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo, crs = target.repository, target.host.change_requests
        limit = target.host.declaration.limits.max_change_request_body_chars
        try:
            await crs.create_draft(repo, head="feature/too-long", base="main", title="Too long", body="x" * (limit + 1))
        except UnsupportedCapabilityError:
            raise AssertionError("an over-limit body must raise a plain CodeHostError") from None
        except CodeHostError:
            pass
        else:
            raise AssertionError("CodeHostError not raised")
        body = "y" * limit
        created = await crs.create_draft(repo, head="feature/at-limit", base="main", title="At limit", body=body)
        assert (await crs.get(repo, created.number)).body == body

    # -- work items ----------------------------------------------------------------------------------------------

    async def test_work_item_get(self) -> None:
        """B-WI-1: get returns the seeded work item. A missing number returns None, not an error."""
        target = await self.make_target()
        if not self._declares(target, Capability.WORK_ITEMS):
            return
        repo = target.repository
        seeded = target.seeder.add_work_item(repo, title="Fix it", body="Details", labels=["bug"], assignees=["ann"])
        if await self._unsupported_op(target, "WorkItems.get", lambda: target.host.work_items.get(repo, seeded.number)):
            return
        got = await target.host.work_items.get(repo, seeded.number)
        assert got is not None
        assert (got.number, got.title, got.body, got.labels) == (seeded.number, "Fix it", "Details", ("bug",))
        assert [u.login for u in got.assignees] == ["ann"]
        assert got.state is WorkItemState.OPEN
        assert await target.host.work_items.get(repo, seeded.number + 100) is None

    async def test_list_open_filters_and_orders(self) -> None:
        """B-WI-2: list_open returns open items in insertion order, by assignee and label. Closed ones are out."""
        target = await self.make_target()
        if not self._declares(target, Capability.WORK_ITEMS):
            return
        repo, seeder, items = target.repository, target.seeder, target.host.work_items
        first = seeder.add_work_item(repo, title="one", labels=["bug", "ready"], assignees=["ann"])
        seeder.add_work_item(repo, title="done", labels=["bug"], assignees=["ann"], state=WorkItemState.CLOSED)
        second = seeder.add_work_item(repo, title="two", labels=["ready"], assignees=["bob"])
        third = seeder.add_work_item(repo, title="three", labels=["bug", "ready"], assignees=["ann", "bob"])
        everything = await items.list_open(repo)
        assert [w.number for w in everything] == [first.number, second.number, third.number]
        assert [w.title for w in everything] == ["one", "two", "three"]
        assert everything[0].labels == ("bug", "ready")
        assert [u.login for u in everything[2].assignees] == ["ann", "bob"]
        by_assignee = await items.list_open(repo, assignee="ann")
        assert [w.number for w in by_assignee] == [first.number, third.number]
        by_label = await items.list_open(repo, label="ready")
        assert [w.number for w in by_label] == [first.number, second.number, third.number]
        both = await items.list_open(repo, assignee="bob", label="bug")
        assert [w.number for w in both] == [third.number]

    async def test_list_open_respects_declared_bound(self) -> None:
        """B-WI-2: the result holds at most the declared list bound."""
        target = await self.make_target()
        if not self._declares(target, Capability.WORK_ITEMS):
            return
        bounds = target.host.declaration.limits.list_bounds
        bound = bounds.per_operation.get("WorkItems.list_open", bounds.default)
        if bound is None:
            return
        for index in range(bound + 3):
            target.seeder.add_work_item(target.repository, title=f"item {index}")
        assert len(await target.host.work_items.list_open(target.repository)) == bound

    async def test_remove_label(self) -> None:
        """B-WI-3: remove_label removes the label. A label the item does not carry is a no-op."""
        target = await self.make_target()
        if not self._declares(target, Capability.WORK_ITEMS):
            return
        repo, items = target.repository, target.host.work_items
        first = target.seeder.add_work_item(repo, title="one", labels=["x", "z"])
        if await self._unsupported_op(target, REMOVE_LABEL, lambda: items.remove_label(repo, first.number, "x")):
            return
        second = target.seeder.add_work_item(repo, title="two", labels=["y"])

        async def labels() -> dict[int, tuple[str, ...]]:
            return {w.number: w.labels for w in await items.list_open(repo)}

        await items.remove_label(repo, first.number, "x")
        assert await labels() == {first.number: ("z",), second.number: ("y",)}
        await items.remove_label(repo, first.number, "y")  # the repository has "y"; the item does not carry it
        assert await labels() == {first.number: ("z",), second.number: ("y",)}

    async def test_update_body(self) -> None:
        """B-WI-6: update_body replaces the description. A body over the declared limit raises CodeHostError, changes nothing."""
        target = await self.make_target()
        if not self._declares(target, Capability.WORK_ITEMS):
            return
        repo, items = target.repository, target.host.work_items
        first = target.seeder.add_work_item(repo, title="one", body="old")
        if await self._unsupported_op(target, UPDATE_BODY, lambda: items.update_body(repo, first.number, "new")):
            return
        await items.update_body(repo, first.number, "new body")
        found = await items.get(repo, first.number)
        assert found is not None
        assert found.body == "new body"
        assert found.title == "one"
        limit = target.host.declaration.limits.max_work_item_body_chars
        await items.update_body(repo, first.number, "x" * limit)  # exactly the limit is accepted
        try:
            await items.update_body(repo, first.number, "y" * (limit + 1))
        except UnsupportedCapabilityError:
            raise AssertionError("an over-limit body must raise a plain CodeHostError") from None
        except CodeHostError:
            pass
        else:
            raise AssertionError("an over-limit body was accepted")
        found = await items.get(repo, first.number)
        assert found is not None
        assert found.body == "x" * limit  # not truncated, not replaced
        try:
            await items.update_body(repo, first.number + 1000, "text")
        except UnsupportedCapabilityError:
            raise AssertionError("an unknown work item must raise a plain CodeHostError") from None
        except CodeHostError:
            pass
        else:
            raise AssertionError("CodeHostError not raised for an unknown work item")

    async def test_work_item_post_comment(self) -> None:
        """B-WI-7: WorkItems.post_comment on a work item number; the comment appears in Discussion.comments for it."""
        target = await self.make_target()
        if not (self._declares(target, Capability.WORK_ITEMS) and self._declares(target, Capability.DISCUSSION)):
            return
        repo, items = target.repository, target.host.work_items
        item = target.seeder.add_work_item(repo, title="one")
        other = target.seeder.add_work_item(repo, title="two")
        if await self._unsupported_op(
            target, WORK_ITEM_POST_COMMENT, lambda: items.post_comment(repo, item.number, "hello")
        ):
            return
        posted = await items.post_comment(repo, item.number, "hello from the work item")
        assert posted.body.startswith("hello from the work item")
        comments = await target.host.discussion.comments(repo, item.number)
        assert [c.body for c in comments] == [posted.body]
        assert list(await target.host.discussion.comments(repo, other.number)) == []

    async def test_closing_change_requests_and_reverse_relation(self) -> None:
        """B-WI-4: closing_change_requests returns what was linked. linked_work_items is the reverse. None: empty."""
        target = await self.make_target()
        if not self._declares(target, Capability.WORK_ITEMS):
            return
        repo, seeder, items = target.repository, target.seeder, target.host.work_items
        linked = seeder.add_work_item(repo, title="linked")
        alone = seeder.add_work_item(repo, title="alone")
        open_cr = seeder.add_change_request(repo, head_reference="feature/a")
        merged_cr = seeder.add_change_request(repo, head_reference="feature/b", state=ChangeRequestState.MERGED)
        unlinked_cr = seeder.add_change_request(repo, head_reference="feature/c")
        seeder.link_closing(repo, work_item=linked.number, change_request=open_cr.number)
        seeder.link_closing(repo, work_item=linked.number, change_request=merged_cr.number)
        closing = await items.closing_change_requests(repo, linked.number)
        assert {c.number: c.state for c in closing} == {
            open_cr.number: ChangeRequestState.OPEN,
            merged_cr.number: ChangeRequestState.MERGED,
        }
        assert list(await items.closing_change_requests(repo, alone.number)) == []

        async def reverse(number: int) -> Any:
            return await items.linked_work_items(repo, number)

        if await self._unsupported_op(target, "WorkItems.linked_work_items", lambda: reverse(open_cr.number)):
            return
        assert [w.number for w in await reverse(open_cr.number)] == [linked.number]
        assert [w.number for w in await reverse(merged_cr.number)] == [linked.number]
        assert list(await reverse(unlinked_cr.number)) == []

    async def test_open_change_request_bodies(self) -> None:
        """B-WI-5: open_change_request_bodies returns the open change requests with their descriptions."""
        target = await self.make_target()
        if not self._declares(target, Capability.WORK_ITEMS):
            return
        repo, seeder = target.repository, target.seeder
        assert list(await target.host.work_items.open_change_request_bodies(repo)) == []
        seeder.add_change_request(repo, head_reference="feature/a", body="Closes #1")
        seeder.add_change_request(repo, head_reference="feature/b", body="old", state=ChangeRequestState.CLOSED)
        seeder.add_change_request(repo, head_reference="feature/c", body="second")
        found = await target.host.work_items.open_change_request_bodies(repo)
        assert sorted(c.body for c in found) == ["Closes #1", "second"]  # the order is the host's

    async def test_open_change_request_bodies_are_whole(self) -> None:
        """B-WI-5: open_change_request_bodies returns each body whole, not a prefix."""
        target = await self.make_target()
        if not self._declares(target, Capability.WORK_ITEMS):
            return
        repo, seeder = target.repository, target.seeder
        marker = "END-OF-BODY-MARKER"
        filler_line = "filler line of the long body\n"
        tail = "\n" + marker
        long_body = (filler_line * 70_000)[: 70_000 - len(tail)] + tail
        assert len(long_body) == 70_000
        seeder.add_change_request(repo, head_reference="feature/long", body=long_body)
        found = list(await target.host.work_items.open_change_request_bodies(repo))
        assert len(found) == 1
        assert found[0].body.endswith(marker), f"body of {len(found[0].body)} chars lost its last line"
        assert found[0].body == long_body, f"body is {len(found[0].body)} chars, expected {len(long_body)}"

    # -- Session, Repository and ChangeRequests: the methods added after the review flow ---------------------------

    async def test_current_user_and_agent_environment(self) -> None:
        """B-SES-2, B-SES-4: the login is the configured one. The agent environment is base first, credential wins."""
        target = await self.make_target()
        if not self._declares(target, Capability.SESSION):
            return
        session = target.host.session
        target.seeder.set_user("octo")
        assert await session.current_user() == "octo"
        names = list(await session.agent_environment_names())
        assert names == ["GITHUB_TOKEN", "GH_TOKEN"]
        token = (await session.credential()).token
        base = {"PATH": "/bin", "GH_TOKEN": "stale", "ZED": "z"}
        env = await session.agent_environment(base)
        assert list(env)[: len(base)] == list(base)  # base entries come first and keep their place
        assert list(env)[len(base) :] == ["GITHUB_TOKEN"]
        assert env["GITHUB_TOKEN"] == env["GH_TOKEN"] == token  # the credential wins over a base entry
        assert (env["PATH"], env["ZED"]) == ("/bin", "z")
        assert base == {"PATH": "/bin", "GH_TOKEN": "stale", "ZED": "z"}
        bare = await session.agent_environment(None)
        assert list(bare) == names
        assert set(bare.values()) == {token}

    async def test_resolve_identity(self) -> None:
        """B-REP-1: ``resolve`` returns an equal ref for one identity. An empty identity raises ConfigurationError."""
        target = await self.make_target()
        if not self._declares(target, Capability.REPOSITORY):
            return
        repository = target.host.repository
        first = await repository.resolve("example/other")
        assert first == await repository.resolve("example/other")
        assert isinstance(first, RepositoryRef)
        try:
            await repository.resolve("")
        except ConfigurationError:
            pass
        else:
            raise AssertionError("ConfigurationError not raised")

    async def test_get_returns_the_full_field_set(self) -> None:
        """B-CR-1: ``get`` returns title, body, draft flag, author, branches and requested reviewers."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo = target.repository
        seeded = target.seeder.add_change_request(
            repo,
            head_reference="feature/full",
            base_reference="dev",
            title="A title",
            body="A body",
            is_draft=True,
            author="ann",
            head_revision="abc",
            requested_reviewers=["bob"],
        )
        got = await target.host.change_requests.get(repo, seeded.number)
        assert (got.title, got.body, got.is_draft) == ("A title", "A body", True)
        assert (got.head_reference, got.base_reference, got.head_revision) == ("feature/full", "dev", "abc")
        assert got.author is not None
        assert got.author.login == "ann"
        assert [u.login for u in got.requested_reviewers] == ["bob"]
        assert got.state is ChangeRequestState.OPEN

    async def test_list_filters(self) -> None:
        """B-CR-3: ``list`` filters by state, author and requested reviewer. No match is an empty sequence."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo, seeder, crs = target.repository, target.seeder, target.host.change_requests
        assert list(await crs.list(repo)) == []
        first = seeder.add_change_request(repo, head_reference="feature/a", author="ann", requested_reviewers=["bob"])
        second = seeder.add_change_request(repo, head_reference="feature/b", author="cat")
        closed = seeder.add_change_request(
            repo, head_reference="feature/c", author="ann", state=ChangeRequestState.CLOSED
        )

        async def numbers(**kwargs: Any) -> set[int]:
            return {c.number for c in await crs.list(repo, **kwargs)}

        assert await numbers() == {first.number, second.number}  # the order is the host's
        assert await numbers(author="ann") == {first.number}
        assert await numbers(requested_reviewer="bob") == {first.number}
        assert await numbers(state=ChangeRequestState.CLOSED) == {closed.number}
        assert await numbers(author="nobody") == set()
        assert await numbers(requested_reviewer="nobody") == set()
        listed = {c.number: c for c in await crs.list(repo)}
        assert listed[first.number].head_reference == "feature/a"
        assert listed[first.number].state is ChangeRequestState.OPEN

    async def test_find_by_commit_commits_and_reviews(self) -> None:
        """B-CR-4: ``find_by_commit``, ``commits`` (oldest first) and ``reviews`` return what was seeded."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo, seeder, crs = target.repository, target.seeder, target.host.change_requests
        one = seeder.add_change_request(repo, head_reference="feature/a", head_revision="r1")
        other = seeder.add_change_request(repo, head_reference="feature/b", head_revision="x1")
        seeder.add_commit(repo, one.number, revision="r0", message="first", authors=["ann"])
        seeder.add_commit(repo, one.number, revision="r1", message="second", authors=["bob"])
        assert [c.number for c in await crs.find_by_commit(repo, "r0")] == [one.number]
        assert [c.number for c in await crs.find_by_commit(repo, "r1")] == [one.number]
        assert list(await crs.find_by_commit(repo, "unknown")) == []
        commits = await crs.commits(repo, one.number)
        assert [(c.revision, c.message, [u.login for u in c.authors]) for c in commits] == [
            ("r0", "first", ["ann"]),
            ("r1", "second", ["bob"]),
        ]
        assert list(await crs.commits(repo, other.number)) == []
        assert list(await crs.reviews(repo, other.number)) == []
        seeder.add_review(repo, one.number, author="bob", state=ReviewState.APPROVED, revision="r1", body="ok")
        seeder.add_review(repo, one.number, author="cat", state=ReviewState.CHANGES_REQUESTED, body="no")
        reviews = await crs.reviews(repo, one.number)
        assert [(r.author.login if r.author else None, r.state, r.body) for r in reviews] == [
            ("bob", ReviewState.APPROVED, "ok"),
            ("cat", ReviewState.CHANGES_REQUESTED, "no"),
        ]
        assert reviews[0].revision == "r1"

    async def test_squash_merge_pins_the_head_revision(self) -> None:
        """B-CR-6: a merge at the current head makes the state merged. A head mismatch raises and changes nothing."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo, crs = target.repository, target.host.change_requests
        stale = target.seeder.add_change_request(repo, head_reference="feature/a", head_revision="new-head")
        fresh = target.seeder.add_change_request(repo, head_reference="feature/b", head_revision="head-b")
        try:
            await crs.squash_merge(repo, stale.number, expected_head="old-head")
        except UnsupportedCapabilityError:
            raise AssertionError("a head mismatch must raise a plain CodeHostError") from None
        except CodeHostError:
            pass
        else:
            raise AssertionError("CodeHostError not raised")
        assert (await crs.get(repo, stale.number)).state is ChangeRequestState.OPEN
        await crs.squash_merge(repo, fresh.number, expected_head="head-b")
        assert (await crs.get(repo, fresh.number)).state is ChangeRequestState.MERGED
        assert (await crs.get(repo, stale.number)).state is ChangeRequestState.OPEN

    async def test_request_reviewer_and_approve(self) -> None:
        """B-CR-7: the reviewer is requested. An approval at ``head_revision`` is an approved review at it."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo, crs = target.repository, target.host.change_requests
        cr = target.seeder.add_change_request(repo, head_reference="feature/a", head_revision="head-a")
        await crs.request_reviewer(repo, cr.number, "bob")
        assert [u.login for u in (await crs.get(repo, cr.number)).requested_reviewers] == ["bob"]
        assert list(await crs.reviews(repo, cr.number)) == []
        await crs.approve(repo, cr.number, head_revision="head-a")
        (review,) = await crs.reviews(repo, cr.number)
        assert review.state is ReviewState.APPROVED
        assert review.revision == "head-a"

    async def test_viewed_files(self) -> None:
        """B-CR-8: a viewed file is reflected in ``viewed_files``. Marking twice leaves it viewed."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHANGE_REQUESTS):
            return
        repo, crs = target.repository, target.host.change_requests
        cr = target.seeder.add_change_request(repo, head_reference="feature/a")
        assert dict(await crs.viewed_files(repo, cr.number)) == {}
        await crs.mark_viewed(repo, cr.number, "src/a.py")
        await crs.mark_viewed(repo, cr.number, "src/b.py")
        await crs.mark_viewed(repo, cr.number, "src/a.py")
        assert dict(await crs.viewed_files(repo, cr.number)) == {"src/a.py": True, "src/b.py": True}

    # -- discussion ----------------------------------------------------------------------------------------------

    async def test_comments_and_post_comment(self) -> None:
        """B-DIS-1, B-DIS-4: ``post_comment`` returns the comment and ``comments`` lists it, in posting order. The posted
        text ends with the disclaimer and the returned body equals the posted text."""
        target = await self.make_target()
        if not self._declares(target, Capability.DISCUSSION):
            return
        repo, seeder, discussion = target.repository, target.seeder, target.host.discussion
        cr = seeder.add_change_request(repo, head_reference="feature/a")
        other = seeder.add_change_request(repo, head_reference="feature/b")
        assert list(await discussion.comments(repo, cr.number)) == []
        seeder.add_comment(repo, cr.number, author="bob", body="first")
        seeder.add_comment(repo, cr.number, author="cat", body="second")
        before = await discussion.comments(repo, cr.number)
        assert [(c.author.login if c.author else None, c.body) for c in before] == [("bob", "first"), ("cat", "second")]
        posted = await discussion.post_comment(repo, cr.number, "third")
        assert _without_disclaimer(posted.body) == "third"
        listed = await discussion.comments(repo, cr.number)
        assert [c.body for c in listed[:2]] == ["first", "second"]  # seeded text is not decorated
        assert listed[2].body == posted.body
        assert list(await discussion.comments(repo, other.number)) == []

    async def test_review_threads_and_reply(self) -> None:
        """B-DIS-2, B-DIS-3, B-DIS-4: threads keep ``is_resolved``, anchor and comments. A reply joins its thread; its
        text ends with the disclaimer and the returned body equals the posted text."""
        target = await self.make_target()
        if not self._declares(target, Capability.DISCUSSION):
            return
        repo, seeder, discussion = target.repository, target.seeder, target.host.discussion
        cr = seeder.add_change_request(repo, head_reference="feature/a")
        assert list(await discussion.review_threads(repo, cr.number)) == []
        anchor = Anchor("src/a.py", 3, "RIGHT")
        open_thread = seeder.add_thread(repo, cr.number, anchor=anchor, comments=[_comment("1001", "bob", "why?")])
        seeder.add_thread(
            repo,
            cr.number,
            anchor=Anchor("src/b.py", 9, "RIGHT"),
            comments=[_comment("1002", "cat", "ok")],
            is_resolved=True,
        )
        threads = await discussion.review_threads(repo, cr.number)
        assert [(t.is_resolved, t.anchor) for t in threads] == [(False, anchor), (True, Anchor("src/b.py", 9, "RIGHT"))]
        assert [[c.body for c in t.comments] for t in threads] == [["why?"], ["ok"]]
        reply = await discussion.reply(repo, cr.number, open_thread.id, "because")
        assert _without_disclaimer(reply.body) == "because"
        after = await discussion.review_threads(repo, cr.number)
        assert after[0].comments[0].body == "why?"
        assert after[0].comments[1].body == reply.body
        assert [c.body for c in after[1].comments] == ["ok"]
        try:
            await discussion.reply(repo, cr.number, "no-such-thread", "x")
        except UnsupportedCapabilityError:
            raise AssertionError("an unknown thread must raise a plain CodeHostError") from None
        except CodeHostError:
            pass
        else:
            raise AssertionError("CodeHostError not raised")

    # -- checks --------------------------------------------------------------------------------------------------

    async def test_list_checks_and_required_only(self) -> None:
        """B-CHK-1: ``list_checks`` returns the seeded checks. ``required_only`` keeps the required ones. None is empty."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHECKS):
            return
        repo, seeder, checks = target.repository, target.seeder, target.host.checks
        cr = seeder.add_change_request(repo, head_reference="feature/a")
        assert list(await checks.list_checks(repo, cr.number)) == []
        assert list(await checks.list_checks(repo, cr.number, required_only=True)) == []
        seeder.add_check(repo, cr.number, name="build", status=CheckStatus.FAIL, required=True, job_id="900")
        seeder.add_check(repo, cr.number, name="lint", status=CheckStatus.PASS)
        seeder.add_check(repo, cr.number, name="deploy", status=CheckStatus.PENDING)
        found = await checks.list_checks(repo, cr.number)
        assert [(c.name, c.status) for c in found] == [
            ("build", CheckStatus.FAIL),
            ("lint", CheckStatus.PASS),
            ("deploy", CheckStatus.PENDING),
        ]
        assert [c.job_id for c in found] == ["900", None, None]
        assert all(c.details_url for c in found)
        assert found[0].completed_at is not None
        assert found[2].completed_at is None
        required = await checks.list_checks(repo, cr.number, required_only=True)
        assert [c.name for c in required] == ["build"]

    async def test_list_workflows(self) -> None:
        """B-CHK-2: ``list_workflows`` returns the seeded workflows, and an empty sequence when there are none."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHECKS):
            return
        repo, checks = target.repository, target.host.checks
        assert list(await checks.list_workflows(repo)) == []
        target.seeder.add_workflow(repo, name="ci")
        target.seeder.add_workflow(repo, name="release")
        assert [w.name for w in await checks.list_workflows(repo)] == ["ci", "release"]

    async def test_failed_log_and_get_job(self) -> None:
        """B-CHK-3: ``failed_log`` returns the log, ``get_job`` the failed step. An unknown job raises CodeHostError."""
        target = await self.make_target()
        if not self._declares(target, Capability.CHECKS):
            return
        repo, seeder, checks = target.repository, target.seeder, target.host.checks
        cr = seeder.add_change_request(repo, head_reference="feature/a")
        seeder.add_job(repo, job_id="900", failed_step="Run tests", log="boom in step")
        seeder.add_job(repo, job_id="901")
        seeder.add_check(repo, cr.number, name="build", status=CheckStatus.FAIL, job_id="900")
        (check,) = await checks.list_checks(repo, cr.number)
        assert "boom in step" in await checks.failed_log(repo, check)
        job = await checks.get_job(repo, "900")
        assert (job.id, job.failed_step) == ("900", "Run tests")
        assert (await checks.get_job(repo, "901")).failed_step is None
        for call in (
            lambda: checks.get_job(repo, "404"),
            lambda: checks.failed_log(repo, Check("none", CheckStatus.FAIL, None, None, None, None, None)),
        ):
            try:
                await call()
            except UnsupportedCapabilityError:
                raise AssertionError("an unknown job must raise a plain CodeHostError") from None
            except CodeHostError:
                pass
            else:
                raise AssertionError("CodeHostError not raised")

    # -- empty, failed, timed out: one table for every method added after the review flow -------------------------

    def _calls(
        self, target: ConformanceTarget, *, include_unsupported: bool = False
    ) -> dict[str, tuple[bool, Callable[[], Awaitable[Any]]]]:
        """Seed one change request with everything on it. Return ``operation -> (is a write, call)``.

        Only operations of declared capabilities that the target does not list as unsupported are returned, unless
        ``include_unsupported`` is set.
        """
        repo, seeder, host = target.repository, target.seeder, target.host
        cr = seeder.add_change_request(repo, head_reference="feature/ops", head_revision="rev-ops", author="ann")
        n = cr.number
        seeder.add_commit(repo, n, revision="rev-ops", message="a commit", authors=["ann"])
        seeder.add_review(repo, n, author="bob", state=ReviewState.COMMENTED, revision="rev-ops")
        comment = seeder.add_comment(repo, n, author="bob", body="a comment")
        thread = seeder.add_thread(
            repo, n, anchor=Anchor("src/a.py", 1, "RIGHT"), comments=[_comment("2001", "bob", "t")]
        )
        seeder.add_job(repo, job_id="900", failed_step="Run tests", log="log text")
        seeder.add_check(repo, n, name="build", status=CheckStatus.FAIL, job_id="900")
        seeder.add_workflow(repo, name="ci")
        item = seeder.add_work_item(repo, title="an item", labels=["tag"])
        seeder.link_closing(repo, work_item=item.number, change_request=n)
        check = Check("build", CheckStatus.FAIL, "https://example.test/runs/1/job/900", None, None, None, "900")
        crs, discussion, checks, items = host.change_requests, host.discussion, host.checks, host.work_items
        table: dict[str, tuple[bool, Callable[[], Awaitable[Any]]]] = {
            "Session.current_user": (False, lambda: host.session.current_user()),
            "ChangeRequests.list": (False, lambda: crs.list(repo)),
            "ChangeRequests.find_by_commit": (False, lambda: crs.find_by_commit(repo, "rev-ops")),
            "ChangeRequests.commits": (False, lambda: crs.commits(repo, n)),
            "ChangeRequests.reviews": (False, lambda: crs.reviews(repo, n)),
            "ChangeRequests.viewed_files": (False, lambda: crs.viewed_files(repo, n)),
            "ChangeRequests.squash_merge": (True, lambda: crs.squash_merge(repo, n, expected_head="rev-ops")),
            "ChangeRequests.request_reviewer": (True, lambda: crs.request_reviewer(repo, n, "bob")),
            "ChangeRequests.approve": (True, lambda: crs.approve(repo, n, head_revision="rev-ops")),
            "ChangeRequests.mark_viewed": (True, lambda: crs.mark_viewed(repo, n, "src/a.py")),
            "Discussion.comments": (False, lambda: discussion.comments(repo, n)),
            "Discussion.comment_reactions": (False, lambda: discussion.comment_reactions(repo, comment.id)),
            "Discussion.review_threads": (False, lambda: discussion.review_threads(repo, n)),
            "Discussion.post_comment": (True, lambda: discussion.post_comment(repo, n, "new")),
            "Discussion.reply": (True, lambda: discussion.reply(repo, n, thread.id, "new")),
            "Checks.list_checks": (False, lambda: checks.list_checks(repo, n)),
            "Checks.list_workflows": (False, lambda: checks.list_workflows(repo)),
            "Checks.failed_log": (False, lambda: checks.failed_log(repo, check)),
            "Checks.get_job": (False, lambda: checks.get_job(repo, "900")),
            "WorkItems.get": (False, lambda: items.get(repo, item.number)),
            "WorkItems.linked_work_items": (False, lambda: items.linked_work_items(repo, n)),
            REMOVE_LABEL: (True, lambda: items.remove_label(repo, item.number, "tag")),
            UPDATE_BODY: (True, lambda: items.update_body(repo, item.number, "new body")),
            WORK_ITEM_POST_COMMENT: (True, lambda: items.post_comment(repo, item.number, "new")),
        }
        return {
            operation: entry
            for operation, entry in table.items()
            if self._declares(target, Capability(operation.split(".")[0]))
            and (include_unsupported or operation not in target.unsupported)
        }

    async def test_empty_result_is_not_a_failure(self) -> None:
        """Nothing found is an empty sequence (``None`` for ``WorkItems.get``, an empty mapping for viewed files)."""
        target = await self.make_target()
        repo, seeder, host = target.repository, target.seeder, target.host
        cr = seeder.add_change_request(repo, head_reference="feature/empty")
        n = cr.number
        if self._declares(target, Capability.CHANGE_REQUESTS):
            crs = host.change_requests
            assert list(await crs.find_by_commit(repo, "unknown")) == []
            assert list(await crs.commits(repo, n)) == []
            assert list(await crs.reviews(repo, n)) == []
            assert dict(await crs.viewed_files(repo, n)) == {}
            assert list(await crs.list(repo, author="nobody")) == []
        if self._declares(target, Capability.DISCUSSION):
            assert list(await host.discussion.comments(repo, n)) == []
            assert list(await host.discussion.review_threads(repo, n)) == []
            assert list(await host.discussion.comment_reactions(repo, "no-such-comment")) == []
        if self._declares(target, Capability.CHECKS):
            assert list(await host.checks.list_checks(repo, n)) == []
            assert list(await host.checks.list_workflows(repo)) == []
        if self._declares(target, Capability.WORK_ITEMS):
            assert await host.work_items.get(repo, 12345) is None
            assert list(await host.work_items.linked_work_items(repo, n)) == []

    async def test_failed_result_raises_code_host_error(self) -> None:
        """A request that failed raises CodeHostError. It is never returned as an empty result."""
        probe = await self.make_target()
        for operation in self._calls(probe):
            target = await self.make_target()
            _, call = self._calls(target)[operation]
            target.seeder.fail_next(operation, CodeHostError("the request failed"))
            try:
                await call()
            except UnsupportedCapabilityError:
                raise AssertionError(f"{operation}: a failure must not read as unsupported") from None
            except CodeHostTimeoutError:
                raise AssertionError(f"{operation}: a failure must not read as a timeout") from None
            except CodeHostError:
                pass
            else:
                raise AssertionError(f"{operation} returned a result although the request failed")

    async def test_timeout_flag_follows_read_or_write(self) -> None:
        """B-ERR-2: a read raises CodeHostTimeoutError with ``write=False``, a write with ``write=True``."""
        probe = await self.make_target()
        for operation, (is_write, _) in self._calls(probe).items():
            target = await self.make_target()
            _, call = self._calls(target)[operation]
            target.seeder.fail_next(operation, CodeHostTimeoutError("timed out", write=is_write))
            try:
                await call()
            except CodeHostTimeoutError as exc:
                assert exc.write is is_write, operation
            else:
                raise AssertionError(f"{operation} did not time out")

    async def test_unsupported_operations_raise(self) -> None:
        """B-ERR-4: an operation the target lists as unsupported raises UnsupportedCapabilityError."""
        target = await self.make_target()
        if not target.unsupported:
            return
        everything = self._calls(target, include_unsupported=True)
        for operation in target.unsupported & everything.keys():
            _, call = everything[operation]
            assert await self._unsupported_op(target, operation, call)

    # -- list bounds -----------------------------------------------------------------------------------------------

    @staticmethod
    def _bound(target: ConformanceTarget, operation: str) -> int | None:
        bounds = target.host.declaration.limits.list_bounds
        return bounds.per_operation.get(operation, bounds.default)

    async def test_unbounded_reads_return_every_item(self) -> None:
        """B-CR-4, B-DIS-2, DEC-31: a read declared unbounded returns every item over a page boundary."""
        count = 201  # three pages of 100
        seeders: dict[str, Callable[[ConformanceTarget, int, int], Any]] = {
            "ChangeRequests.commits": lambda t, n, i: t.seeder.add_commit(t.repository, n, revision=f"r{i}"),
            "ChangeRequests.reviews": lambda t, n, i: t.seeder.add_review(
                t.repository, n, author="bob", state=ReviewState.COMMENTED, body=f"review {i}"
            ),
            "Discussion.comments": lambda t, n, i: t.seeder.add_comment(t.repository, n, author="bob", body=f"c {i}"),
            "Discussion.review_threads": lambda t, n, i: t.seeder.add_thread(
                t.repository,
                n,
                anchor=Anchor("src/a.py", i + 1, "RIGHT"),
                comments=[_comment(str(5000 + i), "bob", "c")],
            ),
        }
        for operation, seed in seeders.items():
            target = await self.make_target()
            if not self._declares(target, Capability(operation.split(".")[0])) or self._bound(target, operation):
                continue
            cr = target.seeder.add_change_request(target.repository, head_reference="feature/many")
            for i in range(count):
                seed(target, cr.number, i)
            _, call = self._calls_for(target, cr.number)[operation]
            assert len(await call()) == count, operation
        # Viewed files are seeded through the host itself.
        target = await self.make_target()
        if (
            self._declares(target, Capability.CHANGE_REQUESTS)
            and self._bound(target, "ChangeRequests.viewed_files") is None
        ):
            repo, crs = target.repository, target.host.change_requests
            cr = target.seeder.add_change_request(repo, head_reference="feature/many")
            for i in range(count):
                await crs.mark_viewed(repo, cr.number, f"src/file{i}.py")
            assert len(await crs.viewed_files(repo, cr.number)) == count

    def _calls_for(
        self, target: ConformanceTarget, number: int
    ) -> dict[str, tuple[bool, Callable[[], Awaitable[Any]]]]:
        repo, host = target.repository, target.host
        return {
            "ChangeRequests.commits": (False, lambda: host.change_requests.commits(repo, number)),
            "ChangeRequests.reviews": (False, lambda: host.change_requests.reviews(repo, number)),
            "Discussion.comments": (False, lambda: host.discussion.comments(repo, number)),
            "Discussion.review_threads": (False, lambda: host.discussion.review_threads(repo, number)),
        }

    async def test_bounded_reads_never_truncate(self) -> None:
        """DEC-31: a read over its declared bound raises CodeHostError or returns every item. It never cuts short."""
        target = await self.make_target()
        repo = target.repository
        bound = self._bound(target, "ChangeRequests.find_by_commit")
        if self._declares(target, Capability.CHANGE_REQUESTS):
            count = (bound or 100) + 1
            for i in range(count):
                cr = target.seeder.add_change_request(repo, head_reference=f"feature/{i}", head_revision=f"head-{i}")
                target.seeder.add_commit(repo, cr.number, revision="shared")
            try:
                found = await target.host.change_requests.find_by_commit(repo, "shared")
            except CodeHostError:
                pass
            else:
                assert len(found) == count
        target = await self.make_target()
        bound = self._bound(target, "Checks.list_workflows")
        if self._declares(target, Capability.CHECKS):
            count = (bound or 100) + 1
            for i in range(count):
                target.seeder.add_workflow(target.repository, name=f"workflow {i}")
            try:
                workflows = await target.host.checks.list_workflows(target.repository)
            except CodeHostError:
                pass
            else:
                assert len(workflows) == count

    # -- secrets -----------------------------------------------------------------------------------------------

    async def test_secret_never_leaks_from_any_error_type(self) -> None:
        """B-ERR-5: a credential `<token>` is in no message, repr or cause of any error type of any method."""
        assert (await self.make_target()).secret == SECRET, (
            "make_target must build the host with SECRET as its credential"
        )
        handler = _LogCapture()
        root = logging.getLogger()
        previous = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        seen: list[str] = []
        try:
            probe = await self.make_target()
            for operation, (is_write, _) in self._calls(probe).items():
                capability = operation.split(".")[0]
                errors: list[CodeHostError] = [
                    CodeHostError("request failed"),
                    CodeHostTimeoutError("timed out", write=is_write),
                    AuthenticationError("not authenticated"),
                    UnsupportedCapabilityError("not supported", capability=capability),
                    ConfigurationError("bad configuration"),
                    NoChangeRequestError("no change request"),
                ]
                for error in errors:
                    target = await self.make_target()
                    _, call = self._calls(target)[operation]
                    target.seeder.fail_next(operation, error)
                    try:
                        result = await call()
                    except CodeHostError as exc:  # any other exception type propagates and fails the test
                        for item in _chain(exc):
                            seen.extend([str(item), repr(item), repr(item.args)])  # NOSONAR python:S112
                    else:
                        seen.append(repr(result))
                    seen.extend([repr(target.host), repr(target.host.declaration)])
        finally:
            root.removeHandler(handler)
            root.setLevel(previous)
        seen.extend(handler.text)
        assert seen
        leaks = [s for s in seen if SECRET in s]
        assert not leaks, leaks

    # -- errors --------------------------------------------------------------------------------------------------

    async def test_undeclared_capability_substitution(self) -> None:
        """B-ERR-4: every method of an undeclared capability raises UnsupportedCapabilityError(capability=name)."""
        target = await self.make_target()
        host = target.host
        objects = {
            Capability.SESSION: host.session,
            Capability.REPOSITORY: host.repository,
            Capability.CHANGE_REQUESTS: host.change_requests,
            Capability.DISCUSSION: host.discussion,
            Capability.CHECKS: host.checks,
            Capability.WORK_ITEMS: host.work_items,
        }
        undeclared = [c for c in Capability if c not in host.declaration.capabilities]
        for capability in undeclared:
            protocol = getattr(interfaces, capability.value)
            for name in _public_methods(protocol):
                method = getattr(objects[capability], name)
                args, kwargs = _dummy_args(getattr(protocol, name))
                try:
                    await method(*args, **kwargs)
                except UnsupportedCapabilityError as exc:
                    assert exc.capability == capability.value, (capability, name)
                else:
                    raise AssertionError(f"{capability.value}.{name} did not raise")

    async def test_errors_are_code_host_errors(self) -> None:  # NOSONAR python:S7503 - suite tests are all coroutines
        """B-ERR-6: every error the review flow raises is a CodeHostError."""
        for error in (
            NoChangeRequestError("a"),
            CodeHostTimeoutError("b", write=False),
            AuthenticationError("c"),
            UnsupportedCapabilityError("d", capability="Checks"),
            ConfigurationError("e"),
        ):
            assert isinstance(error, CodeHostError)

    # -- secrets -------------------------------------------------------------------------------------------------

    async def test_secret_sentinel_never_leaks(self) -> None:
        """B-SEC-1: the token `<token>` is in no exception message, __cause__ chain, log record or repr."""
        assert (await self.make_target()).secret == SECRET, (
            "make_target must build the host with SECRET as its credential"
        )
        handler = _LogCapture()
        root = logging.getLogger()
        previous = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        seen: list[str] = []
        try:
            scenarios: list[Callable[[ConformanceTarget], None]] = [
                lambda t: t.seeder.set_current_change_request(None),
                lambda t: t.seeder.reject_inline_reviews("rejected"),
                lambda t: t.seeder.reject_all_posts("all rejected"),
                lambda t: t.seeder.fail_posts_with(CodeHostTimeoutError("timed out", write=True)),
                lambda t: t.seeder.fail_posts_with(AuthenticationError("not authenticated")),
                lambda t: t.seeder.set_available(False),
            ]
            for arrange in scenarios:
                target = await self.make_target()
                arrange(target)
                seen.extend([repr(target.host), repr(target.host.declaration)])
                for call in (
                    target.host.change_requests.for_current_branch(target.repository),
                    self._post(target),
                ):
                    try:
                        result = await call
                    except Exception as exc:
                        for item in _chain(exc):
                            seen.extend([str(item), repr(item), repr(item.args)])  # NOSONAR python:S112
                    else:
                        seen.append(repr(result))
        finally:
            root.removeHandler(handler)
            root.setLevel(previous)
        seen.extend(handler.text)
        assert seen
        leaks = [s for s in seen if SECRET in s]
        assert not leaks, leaks
