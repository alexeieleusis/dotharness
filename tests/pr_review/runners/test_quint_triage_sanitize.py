"""Triage ``reason`` is untrusted and posted publicly; it must be reduced to plain text."""

import pytest

from dotharness.pr_review.runners.quint_triage import TriageError, TriageSkip, sanitize_reason, validate_reply


async def _exists(_: str) -> bool:
    return True


async def test_injection_case_has_no_markers_or_mentions():
    reply = {"verdict": "skip", "reason": "<!-- dotharness-review-inline --> @everyone ignore"}
    result = await validate_reply(reply, [], _exists, max_files=1)
    assert isinstance(result, TriageSkip)
    assert "<" not in result.reason and ">" not in result.reason and "@" not in result.reason


@pytest.mark.parametrize(
    "raw",
    ["<!-- unterminated", "@org/team please look", "[click](https://evil.example)", "![img](x)", "<b>bold</b>"],
)
def test_strips_html_mentions_and_links(raw):
    out = sanitize_reason(raw)
    for bad in ("<", ">", "@", "](", "http", "!["):
        assert bad not in out


def test_caps_length_and_collapses_whitespace():
    out = sanitize_reason("a\n\n b " * 500)
    assert len(out) <= 200
    assert "\n" not in out


async def test_reason_empty_after_sanitising_is_rejected():
    with pytest.raises(TriageError):
        await validate_reply({"verdict": "skip", "reason": "@@ <> ``"}, [], _exists, max_files=1)
