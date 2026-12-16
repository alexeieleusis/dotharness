import logging

from dotharness.code_host import (
    ChangeRequest,
    ChangeRequestState,
    CodeHost,
    CodeHostError,
    RepositoryRef,
    UnsupportedCapabilityError,
)
from dotharness.pr_review.runners.common.policy import _CR_GET, Site, call_or, call_with_policy

logger = logging.getLogger(__name__)

# The plain change-request reads below use ``Site.CHANGE_REQUEST_READ``. It has no policy row, so an unsupported
# capability stops.


# -- Change-request reads ------------------------------------------------------------------------------------


async def get_change_request(host: CodeHost, repo: RepositoryRef, number: int) -> ChangeRequest | None:
    """Change request ``number``, or None (logged) when the host could not read it.

    ``UnsupportedCapabilityError`` follows the policy of ``(change_request_read, ChangeRequests.get)`` and stops.
    """
    return await call_or(
        Site.CHANGE_REQUEST_READ,
        _CR_GET,
        lambda: host.change_requests.get(repo, number),
        None,
        on_error=lambda e: logger.error("Failed to fetch PR #%d: %s", number, e),
    )


async def pr_from_url(host: CodeHost, repo: RepositoryRef, url: str) -> ChangeRequest | None:
    """The change request a ``.../<number>`` URL names, or None (logged) when the read failed."""
    number = int(url.rstrip("/").split("/")[-1])
    return await get_change_request(host, repo, number)


# -- Author filtering and PR metadata reads ------------------------------------------------------------------


def author_matches(login: str, authors_config: str | list) -> bool:
    if authors_config == "*":
        return True
    if isinstance(authors_config, str):
        return login == authors_config
    return login in authors_config


async def list_open_change_requests_matching_authors(
    host: CodeHost, repo: RepositoryRef, authors_config: str | list, current_user: str
) -> list[ChangeRequest] | None:
    """List open change requests whose author matches authors_config, sorted ascending by number.

    Drafts are skipped unless authored by ``current_user`` (the acting user, exact login match). An empty
    ``current_user`` (unresolved) never matches, so no draft is included then. Own drafts must still match
    ``authors_config``.

    Returns None (rather than []) when the host read fails (logged), so callers can distinguish "the list failed"
    from "confirmed zero open change requests" instead of treating a transient hiccup as an authoritative empty
    set. An unsupported capability follows the ``review_prs`` policy for ``ChangeRequests.list`` (unlisted: stop)
    and propagates.
    """

    async def list_open() -> list[ChangeRequest]:
        return list(await host.change_requests.list(repo, state=ChangeRequestState.OPEN))

    try:
        found = await call_with_policy("review_prs", "ChangeRequests.list", list_open, [])
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as e:
        logger.error("Failed to list PRs: %s", e)  # noqa: TRY400
        return None
    # A change request with no known author only matches the wildcard config.
    eligible = [
        c
        for c in found
        if (not c.is_draft or (c.author is not None and current_user != "" and c.author.login == current_user))
        and (author_matches(c.author.login, authors_config) if c.author else authors_config == "*")
    ]
    return sorted(eligible, key=lambda c: c.number)


async def get_pr_base_branch(host: CodeHost, repo: RepositoryRef, pr_number: int) -> str:
    """Base branch name, or "" when the read failed (logged)."""
    pr = await get_change_request(host, repo, pr_number)
    return "" if pr is None else pr.base_reference


async def get_pr_head_sha(host: CodeHost, repo: RepositoryRef, pr_number: int) -> str:
    """Head revision, or "" when the read failed (logged)."""
    pr = await get_change_request(host, repo, pr_number)
    return "" if pr is None else pr.head_revision


async def get_pr_description(host: CodeHost, repo: RepositoryRef, pr_number: int) -> str:
    """The prompt's "## PR Description" block (title and body), or "" when the read failed (logged)."""
    pr = await get_change_request(host, repo, pr_number)
    if pr is None:
        return ""
    return f"## PR Description\n**Title:** {pr.title}\n\n{pr.body or ''}".strip()
