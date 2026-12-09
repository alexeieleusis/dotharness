"""Pure text rules for the build-complete check (C5) that ``orchestrator`` composes.

No I/O: the caller lists the directory and passes the names in.
"""

from collections.abc import Sequence

MAX_UNMATCHED_HANDOFFS = 20  # names listed in the C5 "not matched to any leaf" clause


def missing_handoff_clause(missing: Sequence[str], unclaimed: Sequence[str] | None) -> str:
    """The clause naming leaves without a handoff.

    ``unclaimed`` is the sorted names of ``.md`` files no leaf claimed, or ``None`` when the handoff directory does not
    exist (no explanation is appended then).
    """
    clause = f"no handoff for leaves: {', '.join(missing)}"
    if unclaimed is None:
        return clause
    if unclaimed:
        shown = ", ".join(unclaimed[:MAX_UNMATCHED_HANDOFFS])
        extra = len(unclaimed) - MAX_UNMATCHED_HANDOFFS
        more = f" and {extra} more" if extra > 0 else ""
        clause += f"; handoff files not matched to any leaf: {shown}{more}"
    else:
        clause += "; handoff directory has no unmatched .md files"
    return clause
