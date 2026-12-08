from dotharness.pr_review.runners.linked_ticket_parse import (
    _ISSUE_REF_RE,
    _match_identity_and_number,
    _parse_linear_linkback_comment,
)


def _identity(text: str):
    match = _ISSUE_REF_RE.search(text)
    assert match is not None
    return _match_identity_and_number(match)


def test_full_url_reference():
    assert _identity("see https://github.com/o/r/issues/7") == ("o/r", 7)


def test_cross_repo_shorthand():
    assert _identity("fixes o/r#12") == ("o/r", 12)


def test_bare_reference_has_no_identity():
    assert _identity("closes #3") == (None, 3)


def test_linkback_without_marker_is_none():
    assert _parse_linear_linkback_comment('<summary><a href="https://linear.app/x">AB-1 T</a></summary>') is None


def test_linkback_parses_ticket():
    body = (
        '<!-- linear-linkback -->\n<details><summary><a href="https://linear.app/x/AB-1">AB-1 Title</a></summary>'
        "<p>Desc</p><!-- linear-review-link -->"
    )
    ticket = _parse_linear_linkback_comment(body)
    assert ticket is not None
    assert (ticket.number, ticket.repo, ticket.title, ticket.body, ticket.source) == (
        "AB-1",
        "Linear",
        "Title",
        "Desc",
        "linear_linkback",
    )
