import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from dotharness.code_host import CodeHost, CodeHostError, RepositoryRef
from dotharness.pr_review.runners.common.policy import _CR_GET, Site, call_or, call_with_policy

logger = logging.getLogger(__name__)

# -- Reviewer-request preservation ---------------------------------------------------------------------------


async def get_requested_reviewers(host: CodeHost, repo: RepositoryRef, number: int) -> list[str]:
    """Logins of the requested reviewers. A failed read gives ``[]``; an unsupported capability follows the
    ``reviewer_request`` policy (warn)."""

    async def read() -> list[str]:
        return [u.login for u in (await host.change_requests.get(repo, number)).requested_reviewers]

    return await call_or(Site.REVIEWER_REQUEST, _CR_GET, read, [])


async def was_review_requested(host: CodeHost, repo: RepositoryRef, number: int, login: str) -> bool:
    """Whether `login` was already a requested reviewer before processing started.

    Submitting a review via the host's API clears the submitter from a change request's
    requested-reviewers list, which would hide it from any runner's
    "review requested of me" search. Callers check this up front and re-add
    the reviewer with add_reviewer() afterward so the PR stays visible — none of
    these runners ever remove the reviewer themselves; only the human's own
    submitted review (or the host's own bookkeeping around it) does that."""
    return login in await get_requested_reviewers(host, repo, number)


async def add_reviewer(host: CodeHost, repo: RepositoryRef, number: int, login: str) -> None:
    """Request ``login`` as a reviewer. A failure is logged and swallowed: ``preserve_reviewer_request`` calls this
    from a ``finally``. A timeout (``write=True``) is never retried. An unsupported capability follows the
    ``reviewer_request`` policy (warn)."""
    try:
        await call_with_policy(
            Site.REVIEWER_REQUEST,
            "ChangeRequests.request_reviewer",
            lambda: host.change_requests.request_reviewer(repo, number, login),
            None,
        )
    except CodeHostError as e:
        # The display text is resolved defensively: a raise here would escape this handler and replace the
        # in-flight exception of the caller's `finally` without being logged.
        try:
            repo_text = await host.repository.display_name(repo)
        except CodeHostError:
            repo_text = repr(repo)
        # preserve_reviewer_request calls this from a `finally`, so a failure here has
        # nowhere else to surface — without this log line, the reviewer silently stays
        # dropped from the PR with no trace it was ever supposed to be restored.
        logger.error(  # noqa: TRY400
            "add_reviewer: failed to re-add %s as a reviewer on PR #%d (%s): %s",
            login,
            number,
            repo_text,
            e,
        )


@asynccontextmanager
async def preserve_reviewer_request(
    host: CodeHost, repo: RepositoryRef, pr_number: int, login: str
) -> AsyncGenerator[None]:
    """Wrap a PR-processing block that might submit a GitHub review as a side effect
    (e.g. replying to comments via the backend, or vibe_heal posting a static-analysis
    review), re-adding `login` as a requested reviewer afterward if it held that status
    beforehand — regardless of whether the wrapped block succeeds, fails, or raises,
    since none of these runners decide on their own that a human's review is "done".
    None of them ever remove the reviewer themselves: the human is expected to review
    and approve (or GitHub itself clears the request once they submit that review), so
    the runners' only job here is to undo their own side effects, not to conclude
    anything. review_prs, focused_review, address_comments, and review_requested all
    wrap their per-PR work in this.

    A falsy `login` (e.g. address_comments's get_current_user lookup failing) skips the
    check entirely rather than querying GitHub with an empty login, which could never match
    a real requested reviewer anyway."""
    was_requested = bool(login) and await was_review_requested(host, repo, pr_number, login)
    try:
        yield
    finally:
        if was_requested:
            await add_reviewer(host, repo, pr_number, login)
