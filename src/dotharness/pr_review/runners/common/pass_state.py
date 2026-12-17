import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from dotharness.code_host import (
    CodeHost,
    CodeHostError,
    Comment,
    RepositoryRef,
    ReviewThread,
    UnsupportedCapabilityError,
)
from dotharness.pr_review.runners.common.markers import (
    CONVENTIONS_REVIEW_MARKER,
    DESIGN_REVIEW_MARKER,
    REGRET_REVIEW_MARKER,
    TRACEABILITY_REVIEW_MARKER,
    is_inline_review_comment,
    is_review_summary_comment,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def _is_author(comment: Comment, login: str) -> bool:
    return comment.author is not None and comment.author.login == login


async def _read_or_none(read: Callable[[], Awaitable[_T]], what: str, pr_number: int) -> _T | None:
    """Result of a host read, or None (logged) when the host could not answer, so a failed read stays distinct
    from an empty result. An unsupported capability stops (no policy row, default "stop")."""
    try:
        return await read()
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as e:
        logger.warning("PR #%d: reading %s failed: %s", pr_number, what, e)
        return None


async def _matching_comments(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str, predicate: Callable[[str], bool]
) -> list[Comment] | None:
    """Returns the current_user's change-request-level comments matching predicate (possibly empty), or None
    if the host call itself failed (e.g. rate limit, transient 5xx) and the result is inconclusive."""
    comments = await _read_or_none(lambda: host.discussion.comments(repo, pr_number), "comments", pr_number)
    if comments is None:
        return None
    return [c for c in comments if _is_author(c, current_user) and predicate(c.body or "")]


async def _matching_inline_comments(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str, predicate: Callable[[str], bool]
) -> list[tuple[Comment, ReviewThread]] | None:
    """The current_user's inline review comments matching predicate, each with its thread (possibly empty),
    or None if the host call itself failed."""
    threads = await _read_or_none(lambda: host.discussion.review_threads(repo, pr_number), "review threads", pr_number)
    if threads is None:
        return None
    return [(c, t) for t in threads for c in t.comments if _is_author(c, current_user) and predicate(c.body or "")]


async def has_review_summary_comment(host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str) -> bool:
    return bool(await check_review_summary_comment_status(host, repo, pr_number, current_user))


async def check_review_summary_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_review_summary_comment: None means the check itself was
    inconclusive (API failure), as opposed to a confirmed absence of the comment."""
    matches = await _matching_comments(host, repo, pr_number, current_user, is_review_summary_comment)
    return None if matches is None else bool(matches)


async def has_inline_review_comments(host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str) -> bool:
    return bool(await _matching_inline_comments(host, repo, pr_number, current_user, is_inline_review_comment))


async def has_pr_level_pass_comment(
    host: CodeHost, repo: RepositoryRef, marker: str, pr_number: int, current_user: str
) -> bool:
    """Shared by every PR-level pass (design review, requirement-traceability review,
    ...) whose completion signal is "did I already post an issue-level PR comment
    containing this marker" — extracted per requirement-traceability-requirements.md §7.6,
    closing the reuse pointer design-review-requirements.md §11.5 left here. A PR-level
    pass always posts exactly one PR-level comment per successful run (findings, or a
    "nothing to report" quiet path), so checking issue-level comments alone is enough —
    no need to also check the inline review comments the way
    has_inline_review_comments does."""
    return bool(await check_pr_level_pass_comment_status(host, repo, marker, pr_number, current_user))


async def check_pr_level_pass_comment_status(
    host: CodeHost, repo: RepositoryRef, marker: str, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_pr_level_pass_comment: None means the check itself was
    inconclusive (API failure), as opposed to a confirmed absence of the comment."""
    matches = await _matching_comments(host, repo, pr_number, current_user, lambda body: marker in body)
    return None if matches is None else bool(matches)


async def get_pr_level_flagged_locations(
    host: CodeHost, repo: RepositoryRef, marker: str, pr_number: int, current_user: str
) -> list[tuple[str, int]]:
    """Shared by every PR-level pass's flagged-locations fetch (design review,
    requirement-traceability review, ...), mirroring has_pr_level_pass_comment's
    extraction (requirement-traceability-requirements.md §7.6). (path, line) pairs
    already flagged by a prior inline comment containing marker on this PR. Reads the
    inline review threads directly and is meant to be called on every invocation, not
    just when deciding whether to skip the pass: a pass posts inline findings and the
    closing PR-level comment as separate calls, so a crash in between leaves the
    PR-level marker comment absent while inline comments already exist. Feeding those
    locations back into the prompt lets a retry avoid re-flagging them. Returns an empty
    list on an inconclusive API failure, rather than blocking the run — worst case a
    retry re-flags an already-posted location instead of the whole pass silently never
    running."""
    matches = await _matching_inline_comments(host, repo, pr_number, current_user, lambda body: marker in body)
    if not matches:
        return []
    return [(t.anchor.path, t.anchor.line) for _c, t in matches if t.anchor is not None and t.anchor.path]


@dataclass(frozen=True)
class PassSpec:
    name: str
    marker: str


# Only idempotency signal in review-requested (no persisted state there); defense-in-depth in self-review,
# alongside its own persisted design_reviewed_prs state.
DESIGN_PASS = PassSpec("design", DESIGN_REVIEW_MARKER)
# Mirrors the design pass (requirement-traceability-requirements.md section 7.4/7.5). Also covers the terminal
# "no linked ticket found" outcome (section 7.3/11.1): any comment carrying this marker counts as done.
TRACEABILITY_PASS = PassSpec("traceability", TRACEABILITY_REVIEW_MARKER)
# Mirrors the design pass (regret-review-requirements.md section 7.4/7.6); self-review's defense-in-depth check
# sits alongside its persisted regret_reviewed_prs state (section 7.3).
REGRET_PASS = PassSpec("regret", REGRET_REVIEW_MARKER)
# True when the current user already posted this PR's conventions-review marker comment.
CONVENTIONS_PASS = PassSpec("conventions", CONVENTIONS_REVIEW_MARKER)


async def has_pass_comment(
    host: CodeHost, repo: RepositoryRef, spec: PassSpec, pr_number: int, current_user: str
) -> bool:
    """True when the current user already posted spec's marker comment on this PR."""
    return bool(await check_pass_comment_status(host, repo, spec, pr_number, current_user))


async def check_pass_comment_status(
    host: CodeHost, repo: RepositoryRef, spec: PassSpec, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_pass_comment: None means the check itself was inconclusive
    (API failure), as opposed to a confirmed absence of the comment."""
    return await check_pr_level_pass_comment_status(host, repo, spec.marker, pr_number, current_user)


async def get_pass_flagged_locations(
    host: CodeHost, repo: RepositoryRef, spec: PassSpec, pr_number: int, current_user: str
) -> list[tuple[str, int]]:
    """(path, line) pairs already flagged by a prior inline comment carrying spec's marker; see
    get_pr_level_flagged_locations."""
    return await get_pr_level_flagged_locations(host, repo, spec.marker, pr_number, current_user)


async def has_design_review_comment(host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str) -> bool:
    """Whether the design pass already posted its marker comment. Deprecated: use has_pass_comment."""
    return await has_pass_comment(host, repo, DESIGN_PASS, pr_number, current_user)


async def check_design_review_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_design_review_comment. Deprecated: use check_pass_comment_status."""
    return await check_pass_comment_status(host, repo, DESIGN_PASS, pr_number, current_user)


async def has_traceability_review_comment(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool:
    """Whether the traceability pass already posted its marker comment. Deprecated: use has_pass_comment."""
    return await has_pass_comment(host, repo, TRACEABILITY_PASS, pr_number, current_user)


async def check_traceability_review_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_traceability_review_comment. Deprecated: use check_pass_comment_status."""
    return await check_pass_comment_status(host, repo, TRACEABILITY_PASS, pr_number, current_user)


async def has_regret_review_comment(host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str) -> bool:
    """Whether the regret pass already posted its marker comment. Deprecated: use has_pass_comment."""
    return await has_pass_comment(host, repo, REGRET_PASS, pr_number, current_user)


async def check_regret_review_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_regret_review_comment. Deprecated: use check_pass_comment_status."""
    return await check_pass_comment_status(host, repo, REGRET_PASS, pr_number, current_user)


async def has_conventions_review_comment(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool:
    """Whether the conventions pass already posted its marker comment. Deprecated: use has_pass_comment."""
    return await has_pass_comment(host, repo, CONVENTIONS_PASS, pr_number, current_user)


async def check_conventions_review_comment_status(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> bool | None:
    """Tri-state version of has_conventions_review_comment. Deprecated: use check_pass_comment_status."""
    return await check_pass_comment_status(host, repo, CONVENTIONS_PASS, pr_number, current_user)


async def get_design_review_flagged_locations(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> list[tuple[str, int]]:
    """(path, line) pairs the design pass already flagged. Deprecated: use get_pass_flagged_locations."""
    return await get_pass_flagged_locations(host, repo, DESIGN_PASS, pr_number, current_user)


async def get_conventions_review_flagged_locations(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> list[tuple[str, int]]:
    """(path, line) pairs the conventions pass already flagged. Deprecated: use get_pass_flagged_locations."""
    return await get_pass_flagged_locations(host, repo, CONVENTIONS_PASS, pr_number, current_user)


async def get_traceability_review_flagged_locations(
    host: CodeHost, repo: RepositoryRef, pr_number: int, current_user: str
) -> list[tuple[str, int]]:
    """(path, line) pairs the traceability pass already flagged. Deprecated: use get_pass_flagged_locations."""
    return await get_pass_flagged_locations(host, repo, TRACEABILITY_PASS, pr_number, current_user)


async def fetch_review_threads(host: CodeHost, repo: RepositoryRef, pr_number: int) -> list[ReviewThread] | None:
    """Every review thread of a PR (all pages, with ids, resolved state and comments), or None if the host
    could not answer. An unsupported capability stops."""
    threads = await _read_or_none(
        lambda: host.discussion.review_threads(repo, pr_number), "review thread state", pr_number
    )
    return None if threads is None else list(threads)
