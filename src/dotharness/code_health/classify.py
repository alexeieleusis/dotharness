"""Classify repo-relative paths as source or test files.

This is a copy of the rule in ``dotharness.sisyphus.stack`` (``classify_paths``, ``_kind``), kept
separate on purpose so the two tools do not import each other.

- Source suffixes are ``.py``, ``.ts``, ``.tsx``, ``.js`` and ``.jsx``, compared case-insensitively.
- A path with any other suffix is dropped.
- A source-suffix path is a test if any directory component is ``tests``, ``test`` or ``__tests__``,
  or if its name matches ``test_*.py``, ``*_test.py``, ``*.test.*`` or ``*.spec.*`` (case-sensitive).
- The test check runs first; every other source-suffix path is a source.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from typing import Literal

_SOURCE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".jsx"})
_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__"})
_TEST_NAME_PATTERNS = ("test_*.py", "*_test.py", "*.test.*", "*.spec.*")


def classify_path(path: str) -> Literal["source", "test"] | None:
    """Return ``"source"``, ``"test"`` or ``None`` (dropped) for a POSIX ``path``."""
    pure = PurePosixPath(path)
    if pure.suffix.lower() not in _SOURCE_SUFFIXES:
        return None
    if any(part in _TEST_DIR_NAMES for part in pure.parts[:-1]):
        return "test"
    if any(fnmatchcase(pure.name, pattern) for pattern in _TEST_NAME_PATTERNS):
        return "test"
    return "source"


@dataclass(frozen=True)
class Classified:
    """Sorted, deduplicated source and test paths."""

    sources: tuple[str, ...]
    tests: tuple[str, ...]


def classify_paths(paths: Sequence[str]) -> Classified:
    """Split ``paths`` into sorted, deduplicated sources and tests; other paths are dropped."""
    sources: set[str] = set()
    tests: set[str] = set()
    for path in paths:
        kind = classify_path(path)
        if kind == "source":
            sources.add(path)
        elif kind == "test":
            tests.add(path)
    return Classified(sources=tuple(sorted(sources)), tests=tuple(sorted(tests)))
