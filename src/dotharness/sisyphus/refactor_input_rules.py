"""Private to the sisyphus orchestrator: pure validation of the refactor input file's parsed JSON.

No I/O, no clock. Nothing but ``orchestrator`` imports this module.
"""

from typing import Any

REFACTOR_INPUT_KEYS = ("set", "files", "tests", "evidence", "fallback", "head_before")


def refactor_input_problem(data: Any) -> str | None:
    """Why the parsed top-level value is not a valid refactor input, or ``None`` when it is.

    The strings are the reasons the strict reader reports: ``not a list``, ``entry is not an object`` or the
    comma-joined missing keys of the first bad entry, quoted (kept as ``str(KeyError(...))`` rendered them).
    """
    if not isinstance(data, list):
        return "not a list"
    for entry in data:
        if not isinstance(entry, dict):
            return "entry is not an object"
        missing = [k for k in REFACTOR_INPUT_KEYS if k not in entry]
        if missing:
            return repr(", ".join(missing))
    return None
