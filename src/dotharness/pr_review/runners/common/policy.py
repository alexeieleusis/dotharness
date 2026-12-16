import logging
from collections.abc import Awaitable, Callable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Literal, TypeVar, cast

from dotharness.code_host import CodeHostError, UnsupportedCapabilityError

logger = logging.getLogger(__name__)


UnsupportedPolicy = Literal["degrade", "warn", "stop"]


class Site(StrEnum):
    """Where a host call is made: the first half of a policy key. A ``StrEnum``, so a mistyped member is an
    ``AttributeError`` at import time instead of a silent fall back to ``stop``; the values are the names the
    documentation table uses."""

    MERGE = "merge"
    AUTO_APPROVE = "auto_approve"
    AUTO_APPROVE_VIEWED = "auto_approve_viewed"
    CI_FIX = "ci_fix"
    CI_CHECKS_WORKFLOWS = "ci_checks_workflows"
    REQUIRED_CHECKS = "required_checks"
    REVIEWER_REQUEST = "reviewer_request"
    REGRET_REVIEW = "regret_review"
    TRACEABILITY = "traceability"
    CURRENT_USER = "current_user"
    CHANGE_REQUEST_READ = "change_request_read"
    ADDRESS_COMMENTS_REACTIONS = "address_comments_reactions"


_CR_GET = "ChangeRequests.get"

# One table: (site, operation) -> policy. ``Interface.*`` covers every operation of that capability at the site. The
# same rows are documented in docs/pr_review/configuration.md; tests/pr_review/test_policy.py keeps them in sync.
# degrade: skip silently. warn: log the capability name and continue. stop: re-raise (the top-level handler exits
# non-zero). A pair not listed is "stop".
UNSUPPORTED_CAPABILITY_POLICY: Mapping[tuple[Site, str], UnsupportedPolicy] = MappingProxyType({
    (Site.MERGE, "ChangeRequests.squash_merge"): "stop",
    (Site.MERGE, _CR_GET): "stop",
    (Site.AUTO_APPROVE, "ChangeRequests.approve"): "stop",
    (Site.AUTO_APPROVE, "ChangeRequests.reviews"): "stop",
    (Site.AUTO_APPROVE, "ChangeRequests.commits"): "stop",
    (Site.AUTO_APPROVE_VIEWED, "ChangeRequests.viewed_files"): "degrade",
    (Site.AUTO_APPROVE_VIEWED, "ChangeRequests.mark_viewed"): "degrade",
    (Site.CI_FIX, "Checks.*"): "stop",
    (Site.CI_CHECKS_WORKFLOWS, "Checks.list_workflows"): "degrade",
    (Site.REQUIRED_CHECKS, "Checks.list_checks"): "stop",
    (Site.REVIEWER_REQUEST, "ChangeRequests.request_reviewer"): "warn",
    (Site.REVIEWER_REQUEST, _CR_GET): "warn",
    (Site.REGRET_REVIEW, "ChangeRequests.find_by_commit"): "stop",
    (Site.TRACEABILITY, "WorkItems.get"): "stop",
    (Site.TRACEABILITY, "WorkItems.linked_work_items"): "stop",
    (Site.CURRENT_USER, "Session.current_user"): "warn",
    (Site.ADDRESS_COMMENTS_REACTIONS, "Discussion.comment_reactions"): "degrade",
})

_T = TypeVar("_T")


def unsupported_policy(site: Site | str, operation: str) -> UnsupportedPolicy:
    """The policy for ``operation`` (``Interface.method``) at ``site``: exact row, then ``Interface.*``, else stop."""
    # A StrEnum member hashes and compares equal to its str value, so a plain-str site finds the same row.
    table = cast("Mapping[tuple[Site | str, str], UnsupportedPolicy]", UNSUPPORTED_CAPABILITY_POLICY)
    exact = table.get((site, operation))
    if exact is not None:
        return exact
    return table.get((site, f"{operation.split('.', 1)[0]}.*"), "stop")


async def call_with_policy(site: Site | str, operation: str, call: Callable[[], Awaitable[_T]], fallback: _T) -> _T:
    """Await ``call()`` under the unsupported-capability policy of ``(site, operation)``.

    Only ``UnsupportedCapabilityError`` is handled; any other ``CodeHostError`` propagates. stop re-raises, degrade
    returns ``fallback`` silently, warn logs the capability name and returns ``fallback``. The log line holds the
    capability name only, never a token or token command.
    """
    try:
        return await call()
    except UnsupportedCapabilityError as e:
        policy = unsupported_policy(site, operation)
        if policy == "stop":
            raise
        if policy == "warn":
            logger.warning("%s: host capability %s is not supported; continuing without it", site, e.capability)
        return fallback


async def call_or(
    site: Site | str,
    operation: str,
    call: Callable[[], Awaitable[_T]],
    fallback: _T,
    *,
    on_error: Callable[[CodeHostError], None] | None = None,
) -> _T:
    """``call_with_policy`` plus the fallback for every other ``CodeHostError``.

    ``UnsupportedCapabilityError`` follows the policy of ``(site, operation)`` (stop re-raises it). Any other
    ``CodeHostError`` is passed to ``on_error`` (when given, e.g. to log it) and gives ``fallback``. This replaces
    the ``except UnsupportedCapabilityError: raise`` / ``except CodeHostError`` pair at a call site.
    """
    try:
        return await call_with_policy(site, operation, call, fallback)
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as e:
        if on_error is not None:
            on_error(e)
        return fallback
