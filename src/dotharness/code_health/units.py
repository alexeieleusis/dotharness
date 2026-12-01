"""Unit strategies: group source files into scored units, registered by name.

A strategy turns a root directory into units. The ``react-component`` strategy ports the TS refactor
hotspot script: each ``.tsx`` file anchors a unit that claims sibling ``use-<slug>*.ts`` and
``<slug>-domain.ts`` files. The ``default`` strategy makes one unit per source file.

All paths are POSIX paths relative to ``cwd``; the root is given the same way.
"""

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

from dotharness.code_health.classify import classify_path

DEFAULT_STRATEGY = "default"
REACT_COMPONENT_STRATEGY = "react-component"
_SKIPPED_DIRS = frozenset({"node_modules", ".git"})


@dataclass(frozen=True)
class FileInfo:
    """A scored source file."""

    rel_path: str
    base_name: str
    lines: int
    content: str


@dataclass(frozen=True)
class Unit:
    """A scored unit: ``files`` are scored, ``churn_paths`` map git churn onto the unit."""

    key: str
    dir: str
    slug: str
    files: tuple[FileInfo, ...]
    churn_paths: tuple[str, ...] = field(default=())

    @property
    def loc(self) -> int:
        return sum(f.lines for f in self.files)


class UnitStrategy(Protocol):
    """Builds units under ``root`` (relative to ``cwd``)."""

    name: str

    def build_units(self, root: str, *, cwd: Path) -> list[Unit]: ...


def _read(cwd: Path, rel_path: str) -> FileInfo:
    content = (cwd / rel_path).read_text(encoding="utf-8", errors="replace")
    return FileInfo(
        rel_path=rel_path,
        base_name=PurePosixPath(rel_path).name,
        lines=len(content.split("\n")),
        content=content,
    )


def _walk(cwd: Path, root: str) -> list[str]:
    """Return sorted POSIX paths of all files below ``root``, skipping dependency and VCS dirs."""
    base = cwd / root
    found: list[str] = []
    if not base.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in _SKIPPED_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_file():
                found.append(path.relative_to(cwd).as_posix())
    return sorted(found)


def _slug(base_name: str) -> str:
    return re.sub(r"\.tsx?$", "", base_name)


class DefaultStrategy:
    """One file per unit; the key is the repo-relative path (R7.5.1)."""

    name = DEFAULT_STRATEGY

    def build_units(self, root: str, *, cwd: Path) -> list[Unit]:
        units: list[Unit] = []
        for rel in _walk(cwd, root):
            if classify_path(rel) != "source":
                continue
            info = _read(cwd, rel)
            parent = PurePosixPath(rel).parent.as_posix()
            units.append(
                Unit(
                    key=rel,
                    dir=parent,
                    slug=PurePosixPath(rel).stem,
                    files=(info,),
                    churn_paths=(rel,),
                )
            )
        return units


def _is_candidate(rel: str) -> bool:
    name = PurePosixPath(rel).name
    if not name.endswith((".ts", ".tsx")) or name.endswith(".stories.tsx"):
        return False
    return classify_path(rel) == "source"


def _claim(slugs_longest_first: list[str], names: list[str], pattern_for: Callable[[str], str]) -> dict[str, list[str]]:
    """Map each slug to the names matching ``pattern_for(slug)``, longest slug first, each name once."""
    claimed: set[str] = set()
    result: dict[str, list[str]] = {slug: [] for slug in slugs_longest_first}
    for name in names:
        for slug in slugs_longest_first:
            if re.match(pattern_for(slug), name) and name not in claimed:
                result[slug].append(name)
                claimed.add(name)
                break
    return result


def _claim_siblings(slugs_longest_first: list[str], ts_names: list[str]) -> dict[str, list[str]]:
    """Map each slug to the ``.ts`` file names it claims, longest slug first, each file once."""
    return _claim(
        slugs_longest_first,
        ts_names,
        lambda slug: rf"^(use-{re.escape(slug)}(-.*)?|{re.escape(slug)}-domain)\.ts$",
    )


def _claim_tests(slugs_longest_first: list[str], test_names: list[str]) -> dict[str, list[str]]:
    """Map each slug to the ``__tests__`` file names it claims, longest slug first, each file once."""
    return _claim(
        slugs_longest_first,
        test_names,
        lambda slug: rf"^(use-)?{re.escape(slug)}(-.*)?\.(test|spec)\.tsx?$",
    )


def _join(directory: str, name: str) -> str:
    return name if directory in ("", ".") else f"{directory}/{name}"


class ReactComponentStrategy:
    """A ``.tsx`` anchor plus its sibling hook and domain files (R7.4)."""

    name = REACT_COMPONENT_STRATEGY

    def build_units(self, root: str, *, cwd: Path) -> list[Unit]:
        all_paths = _walk(cwd, root)
        candidates = [p for p in all_paths if _is_candidate(p)]
        by_dir: dict[str, list[str]] = {}
        for rel in candidates:
            by_dir.setdefault(PurePosixPath(rel).parent.as_posix(), []).append(PurePosixPath(rel).name)
        tests_by_dir = self._tests_by_dir(all_paths)
        units: list[Unit] = []
        for directory, names in by_dir.items():
            units.extend(self._units_in_dir(directory, names, tests_by_dir, cwd))
        return units

    @staticmethod
    def _tests_by_dir(all_paths: list[str]) -> dict[str, list[str]]:
        """Group files directly inside ``__tests__`` directories by the directory above."""
        grouped: dict[str, list[str]] = {}
        for rel in all_paths:
            pure = PurePosixPath(rel)
            if pure.parent.name == "__tests__":
                grouped.setdefault(pure.parent.parent.as_posix(), []).append(pure.name)
        return grouped

    @staticmethod
    def _units_in_dir(directory: str, names: list[str], tests_by_dir: dict[str, list[str]], cwd: Path) -> list[Unit]:
        anchors = sorted((n for n in names if n.endswith(".tsx")), key=len, reverse=True)
        slugs = [_slug(a) for a in anchors]
        ts_names = [n for n in names if n.endswith(".ts") and n != "types.ts"]
        siblings = _claim_siblings(slugs, ts_names)
        tests = _claim_tests(slugs, sorted(tests_by_dir.get(directory, [])))
        units: list[Unit] = []
        for anchor, slug in zip(anchors, slugs, strict=True):
            file_names = [anchor, *siblings[slug]]
            paths = [_join(directory, n) for n in file_names]
            test_paths = [_join(_join(directory, "__tests__"), n) for n in tests[slug]]
            units.append(
                Unit(
                    key=f"{directory}/{slug}",
                    dir=directory,
                    slug=slug,
                    files=tuple(_read(cwd, p) for p in paths),
                    churn_paths=(*paths, *test_paths),
                )
            )
        return units


_STRATEGIES: dict[str, Callable[[], UnitStrategy]] = {
    DEFAULT_STRATEGY: DefaultStrategy,
    REACT_COMPONENT_STRATEGY: ReactComponentStrategy,
}


def strategy_names() -> list[str]:
    return sorted(_STRATEGIES)


def get_strategy(name: str) -> UnitStrategy:
    """Return the registered strategy ``name`` or raise ``ValueError`` listing the known names."""
    try:
        return _STRATEGIES[name]()
    except KeyError:
        known = ", ".join(strategy_names())
        msg = f"unknown unit strategy {name!r}; known: {known}"
        raise ValueError(msg) from None
