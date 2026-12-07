"""Pure parsing of linked-ticket references out of change-request comment text (no host I/O)."""

import re

from dotharness.pr_review.runners.review_sections import LinkedTicket

# Matches, in priority order: a full GitHub issue URL, an "owner/repo#N" cross-repo
# shorthand, or a bare "#N" same-repo shorthand (requirement-traceability-requirements.md
# §7.2). The negative lookbehind on the bare form stops it from also matching the "#N"
# tail of an owner/repo#N reference that failed to match as such (it won't, in practice,
# since alternation already consumes that case first) or from matching mid-identifier.
_ISSUE_REF_RE = re.compile(
    r"https://github\.com/(?P<owner1>[\w.-]+)/(?P<repo1>[\w.-]+)/issues/(?P<num1>\d+)"
    r"|(?P<owner2>[\w.-]+)/(?P<repo2>[\w.-]+)#(?P<num2>\d+)"
    r"|(?<![\w/])#(?P<num3>\d+)"
)

# The `linear[bot]` GitHub App's marker for the comment it posts on a PR that closes a
# Linear ticket (requirement-traceability-requirements.md §4/G5 update: a repo that uses
# Linear exclusively has no GitHub Issues at all, so neither _resolve_native_linked_tickets
# nor _ISSUE_REF_RE can ever find anything there — this comment is that repo's only signal).
LINEAR_LINKBACK_MARKER = "<!-- linear-linkback -->"

# Matches the bot comment's `<details><summary><a href="...">TICKET-ID Title</a></summary>`
# opening line, from which the ticket id/URL/title are read directly — no Linear API call.
_LINEAR_LINKBACK_RE = re.compile(
    r'<summary><a href="(?P<url>https://linear\.app/\S+?)">'
    r"(?P<ticket_id>[A-Z][A-Z0-9]*-\d+)\s+(?P<title>[^<]*)</a></summary>"
)


def _match_identity_and_number(match: re.Match) -> tuple[str | None, int | None]:
    """The repository identity text and issue number a reference names. Identity None means the change request's
    own repository (a bare ``#N``)."""
    if match.group("num1"):
        return f"{match.group('owner1')}/{match.group('repo1')}", int(match.group("num1"))
    if match.group("num2"):
        return f"{match.group('owner2')}/{match.group('repo2')}", int(match.group("num2"))
    if match.group("num3"):
        return None, int(match.group("num3"))
    return None, None


def _parse_linear_linkback_comment(body: str) -> LinkedTicket | None:
    """Parses a `linear[bot]` linkback comment (identified by LINEAR_LINKBACK_MARKER) into
    a LinkedTicket shaped like the work-item tickets _resolve_native_linked_tickets/the
    rest of _resolve_comment_linked_tickets produce. No Linear API call is made — the bot
    already embeds the ticket's title and full description directly in the comment body it
    posts to GitHub, which is enough to synthesize the "formal requirement"
    review-traceability.md needs. Returns None if the marker is present but the expected
    `<summary><a href=...>` shape isn't found (unrecognized/changed bot output) — treated
    by the caller the same as "no ticket in this comment", not as an inconclusive lookup,
    since there's no API failure to distinguish from a confirmed absence here."""
    if LINEAR_LINKBACK_MARKER not in body:
        return None
    match = _LINEAR_LINKBACK_RE.search(body)
    if match is None:
        return None
    detail_body = body[match.end() :].split("<!-- linear-review-link -->", 1)[0]
    detail_body = re.sub(r"</?(?:details|p)>", "", detail_body).strip()
    return LinkedTicket(
        number=match.group("ticket_id"),
        repo="Linear",
        title=match.group("title").strip(),
        body=detail_body,
        source="linear_linkback",
    )
