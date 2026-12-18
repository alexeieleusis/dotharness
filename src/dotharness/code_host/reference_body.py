"""Private to the reference code host: the review-body size rules.

Pure functions, no I/O. Nothing but ``reference`` imports this module.
"""

from dotharness.code_host.limits import DISCLAIMER_SUFFIX_LEN, append_disclaimer

_MAX_REVIEW_BODY_CHARS = 60_000  # The host limit is about 65536. Keep headroom.
_TRUNCATION_NOTICE = "\n\n_...review body truncated to fit GitHub's size limit._"


def _decorate(body: str, *, disclaimer: bool = True) -> str:
    """Return ``body`` ending with the disclaimer (unchanged when off). The one place in this module that appends it."""
    return append_disclaimer(body) if disclaimer else body


def _reserve(*, disclaimer: bool = True) -> int:
    """Code points ``_decorate`` may add to a body. The one place in this module that reads the suffix length."""
    return DISCLAIMER_SUFFIX_LEN if disclaimer else 0


def _truncate_body(body: str, *, disclaimer: bool = True) -> str:
    """Return the review body with the disclaimer, cut so the result fits ``_MAX_REVIEW_BODY_CHARS``.

    A cut body ends with the truncation notice and then the disclaimer, so the disclaimer is always last.
    """
    decorated = _decorate(body, disclaimer=disclaimer)
    if len(decorated) <= _MAX_REVIEW_BODY_CHARS:
        return decorated
    cut = _MAX_REVIEW_BODY_CHARS - len(_TRUNCATION_NOTICE) - _reserve(disclaimer=disclaimer)
    return _decorate(body[:cut] + _TRUNCATION_NOTICE, disclaimer=disclaimer)
