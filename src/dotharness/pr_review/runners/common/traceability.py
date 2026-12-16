import logging
from datetime import datetime, timedelta

from dotharness.code_host import (
    ChangeRequest,
    CodeHost,
    CodeHostError,
    Comment,
    RepositoryRef,
    UnsupportedCapabilityError,
    WorkItem,
)
from dotharness.pr_review.runners.common.markers import TRACEABILITY_REVIEW_MARKER
from dotharness.pr_review.runners.linked_ticket_parse import (
    _ISSUE_REF_RE,
    _match_identity_and_number,
    _parse_linear_linkback_comment,
)
from dotharness.pr_review.runners.review_sections import LinkedTicket

logger = logging.getLogger(__name__)

# requirement-traceability-requirements.md §7.2/§11.2: the early-comment window is a
# hardcoded constant this iteration, not a harness.toml field.
TRACEABILITY_COMMENT_WINDOW_SECONDS = 300


def _window_end(created_at: datetime) -> datetime:
    """``created_at`` + TRACEABILITY_COMMENT_WINDOW_SECONDS, truncated to whole seconds (the host's comment
    timestamps carry no finer resolution), so a comment at exactly the end of the window still counts."""
    return (created_at + timedelta(seconds=TRACEABILITY_COMMENT_WINDOW_SECONDS)).replace(microsecond=0)


async def _fetch_early_window_comments(
    host: CodeHost, repo: RepositoryRef, pr_number: int, pr_created_at: datetime, cache: dict | None = None
) -> list[Comment] | None:
    """All change-request-level comments on pr_number posted at or before the end of the
    early-comment window, regardless of author. Shared by build_early_comment_context and
    resolve_linked_tickets' comment-scan fallback (§7.2). When both are needed for the
    same PR in the same pass invocation, callers pass the same `cache` dict to each call
    so there's exactly one fetch, not two. Returns None on a fetch failure (as
    opposed to a confirmed-empty window), so callers can fail open without confusing "API
    call failed" with "no comments in the window". An unsupported capability stops."""
    if cache is not None and "early_window_comments" in cache:
        return cache["early_window_comments"]
    try:
        comments = list(await host.discussion.comments(repo, pr_number))
    except UnsupportedCapabilityError:
        raise
    except CodeHostError:
        logger.exception("PR #%d: reading the early comments failed", pr_number)
        result = None
    else:
        window_end = _window_end(pr_created_at)
        result = [c for c in comments if c.created_at <= window_end]
    if cache is not None:
        cache["early_window_comments"] = result
    return result


async def build_early_comment_context(
    host: CodeHost, repo: RepositoryRef, pr_number: int, pr_created_at: datetime, cache: dict | None = None
) -> str:
    """Concatenated bodies of every change-request-level comment (any author, including bots)
    posted within TRACEABILITY_COMMENT_WINDOW_SECONDS of pr_created_at
    (requirement-traceability-requirements.md §7.2). Included in the traceability prompt
    regardless of how the linked ticket was resolved — a clarifying comment posted right
    after opening is useful context even for a natively-linked ticket. Returns "" if there
    are none, or if the fetch itself fails (fails open — a missing early-comment fetch
    degrades the pass's context, not its correctness). Pass the same `cache` dict given to
    resolve_linked_tickets to reuse its comment-scan fallback's fetch instead of repeating
    it."""
    comments = await _fetch_early_window_comments(host, repo, pr_number, pr_created_at, cache)
    if not comments:
        return ""
    return "\n\n".join(c.body for c in comments if c.body)


# -- Traceability: linked-ticket resolution ------------------------------------------------------------------


async def _ticket_from_work_item(host: CodeHost, item: WorkItem, source: str) -> LinkedTicket:
    return LinkedTicket(
        number=item.number,
        repo=await host.repository.display_name(item.repository),
        title=item.title,
        body=item.body,
        source=source,
    )


async def _resolve_native_linked_tickets(
    host: CodeHost, repo: RepositoryRef, pr: ChangeRequest
) -> list[LinkedTicket] | None:
    """Primary mechanism (§7.2 step 1): the work items the host records as closed by the change request
    (``WorkItems.linked_work_items``; each may live in a different repository from the change request's own).
    Items the host confirms absent are not returned. Returns None — rather than the confirmed-empty `[]` — if the
    read failed inconclusively (rate limit, transient 5xx), so resolve_linked_tickets can tell "no ticket" apart
    from "don't know yet" instead of treating a transient API hiccup as proof there's no linked ticket. An
    unsupported capability stops (policy ``traceability``)."""
    try:
        items = await host.work_items.linked_work_items(repo, pr.number)
    except UnsupportedCapabilityError:
        raise
    except CodeHostError:
        logger.exception("PR #%d: reading the linked work items failed", pr.number)
        return None
    tickets: list[LinkedTicket] = []
    seen: set[tuple[RepositoryRef, int]] = set()
    for item in items:
        key = (item.repository, item.number)
        if key in seen:
            continue
        seen.add(key)
        tickets.append(await _ticket_from_work_item(host, item, "closing_keyword"))
    return tickets


_MAX_BODY_ISSUE_REFS = 5


async def _resolve_ref_repo(
    host: CodeHost, repo: RepositoryRef, identity: str | None, resolved: dict[str, RepositoryRef | None]
) -> RepositoryRef | None:
    """The repository a reference names, or None when it can't be resolved. Results are cached in ``resolved``
    per identity. ``UnsupportedCapabilityError`` propagates (stop policy); other ``CodeHostError`` means None."""
    if identity is None:
        return repo
    if identity in resolved:
        return resolved[identity]
    try:
        found: RepositoryRef | None = await host.repository.resolve(identity)
    except UnsupportedCapabilityError:
        raise
    except CodeHostError:
        found = None
    resolved[identity] = found
    return found


async def _get_work_item_or_none(host: CodeHost, ticket_repo: RepositoryRef, number: int):
    """``WorkItems.get`` where any ``CodeHostError`` means None; ``UnsupportedCapabilityError`` propagates."""
    try:
        return await host.work_items.get(ticket_repo, number)
    except UnsupportedCapabilityError:
        raise
    except CodeHostError:
        return None


def _refs_budget_spent(attempted: set, max_refs: int | None) -> bool:
    return max_refs is not None and len(attempted) >= max_refs


async def _resolve_comment_ref_repo(
    host: CodeHost,
    repo: RepositoryRef,
    identity: str | None,
    resolved: dict,
    *,
    same_repo_only: bool,
    own_name: str | None,
) -> tuple[RepositoryRef | None, str | None]:
    """The ticket repository a single issue reference names, or None when the reference must be
    dropped: a foreign identity under ``same_repo_only`` (dropped by text before any host call,
    so the body can't drive unbounded resolves), a repository that can't be resolved, or — under
    ``same_repo_only`` — one that resolved somewhere other than ``repo``. ``own_name`` is the
    lazily-computed, lowercased ``Repository.display_name(repo)``; it is returned so the caller
    can cache it across the references in one body."""
    if same_repo_only and identity is not None:
        own_name = own_name or (await host.repository.display_name(repo)).lower()
        if identity.lower() != own_name:
            return None, own_name
    ticket_repo = await _resolve_ref_repo(host, repo, identity, resolved)
    if ticket_repo is None or (same_repo_only and ticket_repo != repo):
        return None, own_name
    return ticket_repo, own_name


async def _resolve_comment_issue_refs(
    host: CodeHost,
    repo: RepositoryRef,
    body: str,
    seen: set[tuple[RepositoryRef | str, int | str]],
    *,
    source: str = "comment",
    same_repo_only: bool = False,
    max_refs: int | None = None,
) -> list[LinkedTicket]:
    """Scans a single comment body (or, with source="body", the PR body) for issue references and resolves each via
    ``WorkItems.get``, split out of _resolve_comment_linked_tickets purely to keep that
    function's branching complexity down. A match that is absent, names a pull request rather
    than an issue, or fails to resolve for any other reason (rate limit, transient 5xx) is
    dropped rather than treated as a ticket — unlike the native
    mechanism, a regex match in free-text comments is already a guess, so an API failure
    here doesn't warrant the same inconclusive-vs-absent distinction resolve_linked_tickets
    makes for closing-keyword references. An unsupported capability stops. A reference
    that names another repository is resolved with ``Repository.resolve`` on the text
    of the reference. `seen` is shared and mutated across every
    comment in the scan, so a ticket already found (by this or the Linear-linkback path)
    isn't re-fetched or duplicated. `source` is the tag stamped on each returned ticket.
    `same_repo_only` drops refs naming any repository other than `repo` before any host call (the identity
    text is compared case-insensitively with ``Repository.display_name(repo)``, so foreign identities are
    never resolved) — used for the author-controlled PR body so it can't steer cross-repo
    reads with the harness token. `max_refs` bounds the number of distinct refs fetched."""
    tickets: list[LinkedTicket] = []
    attempted: set[tuple[RepositoryRef | str, int | str]] = set()
    resolved: dict = {}  # per-call cache: one resolve per distinct identity in this body
    own_name: str | None = None
    for match in _ISSUE_REF_RE.finditer(body):
        identity, number = _match_identity_and_number(match)
        if number is None:
            continue
        ticket_repo, own_name = await _resolve_comment_ref_repo(
            host, repo, identity, resolved, same_repo_only=same_repo_only, own_name=own_name
        )
        if ticket_repo is None:
            continue
        key = (ticket_repo, number)
        if key in seen or key in attempted:
            continue
        if _refs_budget_spent(attempted, max_refs):
            break
        attempted.add(key)
        item = await _get_work_item_or_none(host, ticket_repo, number)
        if item is None:
            continue
        seen.add(key)
        tickets.append(await _ticket_from_work_item(host, item, source))
    return tickets


async def _resolve_comment_linked_tickets(
    host: CodeHost, repo: RepositoryRef, pr: ChangeRequest, cache: dict | None = None
) -> list[LinkedTicket]:
    """Fallback mechanism (§7.2 step 2), only ever called when native linking finds
    nothing: scan every early-window comment (any author, including bots — §1 decision 4)
    for a Linear linkback (_parse_linear_linkback_comment) or an issue reference
    (_resolve_comment_issue_refs). A comment recognized as a Linear linkback is not also
    scanned for issue references, since it's bot-authored structured output, not
    free text a manual `#N` mention could appear in."""
    comments = await _fetch_early_window_comments(host, repo, pr.number, pr.created_at, cache)
    if not comments:
        return []
    tickets: list[LinkedTicket] = []
    seen: set[tuple[RepositoryRef | str, int | str]] = set()
    for comment in comments:
        body = comment.body or ""
        linear_ticket = _parse_linear_linkback_comment(body)
        if linear_ticket is not None:
            key = (linear_ticket.repo, linear_ticket.number)
            if key not in seen:
                seen.add(key)
                tickets.append(linear_ticket)
            continue
        tickets.extend(await _resolve_comment_issue_refs(host, repo, body, seen))
    return tickets


async def resolve_linked_tickets(
    host: CodeHost, repo: RepositoryRef, pr: ChangeRequest, cache: dict | None = None
) -> list[LinkedTicket] | None:
    """Resolve the ticket(s) this PR answers (requirement-traceability-requirements.md
    §7.2, §4/G5 update): the host's own closing-keyword linking is tried first and, only if
    it finds nothing, an early-comment scan is tried as a fallback — a `linear[bot]`
    linkback comment first, then an issue reference (see
    _resolve_comment_linked_tickets). If both find nothing, the PR body is scanned last
    for issue references (source "body"; a missing body is treated as empty). Returns a
    possibly-empty list of LinkedTicket, `source` being "closing_keyword", "comment",
    "linear_linkback", or "body" — or None if the
    native mechanism could not read the linked work items due to an API
    failure rather than a confirmed absence (see
    _resolve_native_linked_tickets). The body scan only resolves refs to this PR's own repo
    (cross-repo refs in the author-controlled body are ignored) and fetches at most
    _MAX_BODY_ISSUE_REFS distinct refs. Callers must treat None as "inconclusive, retry next
    run" and never as "no linked ticket" — the comment-scan fallback is skipped in that
    case rather than risked as a second source of false negatives (the body scan is
    skipped too). Pass the same `cache`
    dict to a later build_early_comment_context call for this PR so its comment-scan
    fallback's fetch (if it ran) is reused instead of repeated."""
    tickets = await _resolve_native_linked_tickets(host, repo, pr)
    if tickets is None:
        return None
    if tickets:
        return tickets
    tickets = await _resolve_comment_linked_tickets(host, repo, pr, cache)
    if tickets:
        return tickets
    # Fresh `seen`: equivalent to sharing the comment scan's, since that scan found nothing.
    # The body is author-controlled: same-repo refs only, and a bounded number of fetches.
    return await _resolve_comment_issue_refs(
        host, repo, pr.body or "", set(), source="body", same_repo_only=True, max_refs=_MAX_BODY_ISSUE_REFS
    )


async def post_no_linked_ticket_comment(host: CodeHost, repo: RepositoryRef, pr_number: int) -> bool:
    """Posts the §7.3 "no linked ticket found" PR-level comment directly — no backend
    invocation, since there's nothing for a model to judge when resolve_linked_tickets
    found nothing via native linking, the comment scan or the PR body scan. This outcome is terminal (§7.3/§11.1): once
    posted, has_traceability_review_comment treats this PR as done forever. Returns True
    if the comment was posted successfully. A failed post (including a timeout) is logged
    and gives False: a write is never retried and has no fallback post. An unsupported
    capability follows the ``traceability`` policy for ``Discussion.post_comment``
    (unlisted: stop) and propagates."""
    body = (
        "# Requirement Traceability\n"
        "No linked ticket found (no closing-keyword link, no issue reference in the PR body, "
        "and none in the first 5 minutes of comments) — skipping scope/gap comparison.\n"
        f"{TRACEABILITY_REVIEW_MARKER}"
    )
    try:
        await host.discussion.post_comment(repo, pr_number, body)
    except UnsupportedCapabilityError:
        raise
    except CodeHostError as exc:
        logger.error("PR #%d: failed to post 'no linked ticket found' comment: %s", pr_number, exc)  # noqa: TRY400
        return False
    return True
