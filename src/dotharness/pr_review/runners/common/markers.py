FOCUSED_REVIEW_MARKER = "[focused-review-bot]"
INLINE_REVIEW_MARKER = "<!-- dotharness-review-inline -->"
DESIGN_REVIEW_MARKER = "<!-- dotharness-review-design -->"
TRACEABILITY_REVIEW_MARKER = "<!-- dotharness-review-traceability -->"
REGRET_REVIEW_MARKER = "<!-- dotharness-review-regret -->"
CONVENTIONS_REVIEW_MARKER = "<!-- dotharness-review-conventions -->"
QUINT_REVIEW_MARKER = "<!-- dotharness-review-quint -->"
# Carried by the non-final "did not complete" comment only, so review_requested can count attempts. It must not
# contain QUINT_REVIEW_MARKER as a substring (the done signal matches by substring).
QUINT_INCOMPLETE_MARKER = "<!-- dotharness-review-quint-incomplete -->"

# Every PR-level pass marker shares the `dotharness-review` prefix that
# is_review_summary_comment's substring check looks for, so a comment carrying one of
# these (e.g. the traceability pass's terminal "no linked ticket" comment) must be
# excluded there — otherwise it gets mistaken for the file/summary pass's own
# completion marker and short-circuits correctness review.
_PR_LEVEL_PASS_MARKERS = (
    INLINE_REVIEW_MARKER,
    DESIGN_REVIEW_MARKER,
    TRACEABILITY_REVIEW_MARKER,
    REGRET_REVIEW_MARKER,
    CONVENTIONS_REVIEW_MARKER,
    QUINT_REVIEW_MARKER,
    QUINT_INCOMPLETE_MARKER,
)


def is_review_summary_comment(body: str) -> bool:
    if any(marker in body for marker in _PR_LEVEL_PASS_MARKERS):
        return False
    lower = body.lower()
    return "review summary" in lower or "dotharness-review" in lower


def is_inline_review_comment(body: str) -> bool:
    return INLINE_REVIEW_MARKER in body


def is_design_review_comment(body: str) -> bool:
    return DESIGN_REVIEW_MARKER in body


def is_traceability_review_comment(body: str) -> bool:
    return TRACEABILITY_REVIEW_MARKER in body
