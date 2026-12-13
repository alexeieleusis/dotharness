"""Pure parsers for the git output that ``orchestrator`` reads when it selects refactor candidates.

No subprocess and no I/O: each function turns the text git printed into plain values.
"""


def parse_name_status(stdout: str) -> list[tuple[str, str]]:
    """``(status, path)`` pairs of ``git diff --name-status -z`` output, in git order.

    Renames and copies (``R``/``C``, which carry two paths) are skipped.
    """
    tokens = stdout.split("\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i + 1 < len(tokens):
        status = tokens[i]
        if status[:1] in ("R", "C"):
            i += 3
            continue
        entries.append((status, tokens[i + 1]))
        i += 2
    return entries


def parse_numstat_added(stdout: str) -> int | None:
    """Added-line count on the first line of ``git diff --numstat`` output; ``None`` for binary or unparsable output."""
    first = stdout.split("\n", 1)[0].split("\t")
    if len(first) < 3 or not first[0].isdigit():
        return None
    return int(first[0])


def count_lines(text: str) -> int:
    """Number of lines in ``text``; a final line without a newline counts, an empty text has none."""
    return text.count("\n") + (0 if not text or text.endswith("\n") else 1)
