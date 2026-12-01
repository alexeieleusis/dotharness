"""``react-hooks`` smell provider, ported from the TS refactor hotspot script.

One function per check keeps each under the ruff ``C90`` limit. Smell output order is the order the
checks run in ``ReactHooksProvider.analyze``.
"""

import re
from pathlib import Path

from dotharness.code_health.providers import ProviderResult, Smell
from dotharness.code_health.units import FileInfo, Unit

NO_DOMAIN_FILE = 3
DOMAIN_FILE_UNTESTED = 2
NO_HOOK_SEPARATION = 3
STATE_OUTSIDE_STATE_HOOK = 1
MUTATION_OUTSIDE_MUTATIONS_HOOK = 2
MONOLITHIC_FILE = 2
MAX_OCCURRENCES = 3
MONOLITHIC_LINE_THRESHOLD = 250

_USE_STATE = re.compile(r"\buseState\(")
_USE_MUTATION = re.compile(r"\buseMutation\(")
_HOOK_FILE = re.compile(r"^use-.*\.ts$")


def _check_no_domain_file(domain: list[FileInfo], hooks: list[FileInfo]) -> list[Smell]:
    if not domain and hooks:
        return [Smell("no-domain-file", NO_DOMAIN_FILE)]
    return []


def _check_file_size(files: tuple[FileInfo, ...], hooks: list[FileInfo]) -> list[Smell]:
    if hooks:
        return [
            Smell(f"monolithic-file({f.base_name}:{f.lines}L)", MONOLITHIC_FILE)
            for f in files
            if f.lines > MONOLITHIC_LINE_THRESHOLD
        ]
    big = next((f for f in files if f.lines > MONOLITHIC_LINE_THRESHOLD), None)
    if big is None:
        return []
    return [Smell(f"no-hook-separation({big.base_name}:{big.lines}L)", NO_HOOK_SEPARATION)]


def _count(files: list[FileInfo], pattern: re.Pattern[str]) -> int:
    return sum(len(pattern.findall(f.content)) for f in files)


def _check_state_outside(files: tuple[FileInfo, ...]) -> list[Smell]:
    n = _count([f for f in files if not f.base_name.endswith("-state.ts")], _USE_STATE)
    if n == 0:
        return []
    return [Smell(f"state-outside-state-hook({n})", min(n, MAX_OCCURRENCES) * STATE_OUTSIDE_STATE_HOOK)]


def _check_mutation_outside(files: tuple[FileInfo, ...]) -> list[Smell]:
    n = _count([f for f in files if not f.base_name.endswith("-mutations.ts")], _USE_MUTATION)
    if n == 0:
        return []
    return [
        Smell(
            f"mutation-outside-mutations-hook({n})",
            min(n, MAX_OCCURRENCES) * MUTATION_OUTSIDE_MUTATIONS_HOOK,
        )
    ]


def _check_domain_untested(unit: Unit, domain: list[FileInfo], cwd: Path) -> list[Smell]:
    if not domain:
        return []
    test_file = cwd / unit.dir / "__tests__" / f"{unit.slug}-domain.test.ts"
    if test_file.exists():
        return []
    return [Smell("domain-file-untested", DOMAIN_FILE_UNTESTED)]


class ReactHooksProvider:
    """Structural smells for React hook/domain separation."""

    name = "react-hooks"

    def analyze(self, unit: Unit, *, cwd: Path) -> ProviderResult:
        files = unit.files
        domain = [f for f in files if f.base_name.endswith("-domain.ts")]
        hooks = [f for f in files if _HOOK_FILE.match(f.base_name)]
        smells = [
            *_check_no_domain_file(domain, hooks),
            *_check_file_size(files, hooks),
            *_check_state_outside(files),
            *_check_mutation_outside(files),
            *_check_domain_untested(unit, domain, cwd),
        ]
        return ProviderResult(smells=tuple(smells))
