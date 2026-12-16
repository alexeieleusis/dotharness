from __future__ import annotations

import contextlib
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from dotharness import backends
from dotharness.backends.phases import PhaseResolution, resolve_phase
from dotharness.fileio import TOMLDecodeError, load_toml
from dotharness.language import resolve_target_language
from dotharness.lock import working_dir_lock_key
from dotharness.paths import default_knowledge_dir, fallback_repo_slug, repo_slug_from_name


class ConfigError(ValueError):
    pass


PHASES_SECTION = "harness.phases"
valid_phases: tuple[str, ...] = (
    "review",
    "focused_review",
    "self_review",
    "address_comments",
    "ci_fix",
    "local_review",
    "quint_triage",
    "quint_spec",
    "quint_consolidate",
    "quint_report",
)
_DEFAULT_BACKEND = "opencode"


@dataclass
class PreCommand:
    cmd: str
    critical: bool = False


def _parse_pre_command(entry: str | dict) -> PreCommand:
    if isinstance(entry, str):
        return PreCommand(cmd=entry)
    if "cmd" not in entry:
        raise ConfigError("pre_commands dict entry is missing required key 'cmd'")  # noqa: TRY003
    return PreCommand(cmd=entry["cmd"], critical=entry.get("critical", False))


@dataclass
class SubDir:
    path: str
    pre_commands: list[PreCommand] = field(default_factory=list)
    coverage: bool = False
    timeout: int = 300
    env_file: str | None = None


@dataclass
class VibehealConfig:
    enabled: bool = False
    python: str = ""
    authors: str | list[str] = "*"
    vibe_heal_timeout: int = 600
    vibe_heal_post_timeout: int = 120
    min_reanalysis_interval_hours: float = 24.0
    prune_projects_enabled: bool = False
    prune_older_than_minutes: int = 60
    prune_projects_timeout: int = 120


def default_vibe_types_repo() -> Path:
    """<repo>/vendor/vibe-types when locatable, else ~/.harness/vendor/vibe-types (installed package)."""
    from dotharness.vibe_heal.ai_tools.external_docs import default_vibe_types_checkout

    return default_vibe_types_checkout() or Path("~/.harness/vendor/vibe-types").expanduser()


@dataclass
class FocusedReviewConfig:
    enabled: bool = False


@dataclass
class AddressCommentsConfig:
    enabled: bool = True
    trusted_commenters: str | list[str] = "*"
    push_every_commits: int = 0
    push_every_minutes: int = 60
    push_wait_for_ci: bool = False
    push_on_cancel: bool = False


@dataclass
class RegretReviewConfig:
    enabled: bool = False
    max_diff_lines: int = 50
    authors: str | list[str] = "*"
    regret_review_timeout: int = 300


@dataclass
class QuintConfig:
    enabled: bool = False
    paths: list[str] = field(default_factory=list)
    max_files: int = 50
    quint_path: str | None = None
    max_samples: int = 50
    verify: bool = True
    verify_max_steps: int = 15
    keep: bool = False
    budget_minutes: int = 80
    step_timeout_minutes: int = 20


@dataclass
class LayerReviewConfig:
    enabled: bool = True


@dataclass
class ConventionDocsConfig:
    enabled: bool = True
    max_chars: int = 20000  # cap on total injected text across all docs, in characters


@dataclass
class AutoApproveConfig:
    enabled: bool = False
    viewed_max_lines: int = 75
    approve_max_lines: int = 500


@dataclass
class CiFixConfig:
    enabled: bool = False
    max_fix_attempts: int = 3


@dataclass
class MergeConfig:
    enabled: bool = False
    require_all_files_viewed: bool = True
    max_changed_lines: int = 500


@dataclass
class LocalReviewConfig:
    base: str | None = None
    output_dir: str | None = None


@dataclass
class RepoConfig:
    name: str  # "" when `repo.name` is absent (only possible with require_repo_name=False)
    working_dir: Path
    subdirs: list[SubDir] = field(default_factory=list)
    opencode_dir: Path | None = None
    name_provided: bool = True
    base_branch: str | None = None  # short name (`develop`, not `origin/develop`); None = auto-detect
    extra_convention_docs: list[str] = field(default_factory=list)  # paths relative to working_dir


@dataclass
class HarnessSection:
    backend: str = "opencode"
    host: str | None = None  # None means the built-in ``reference`` host
    host_options: dict[str, Any] = field(default_factory=dict)
    host_token_cmd: str | None = None
    disclaimer: bool = True  # False turns the AI disclaimer off for every host write and prompt
    backend_timeout_seconds: int = 900
    knowledge_dir: Path = field(default_factory=default_knowledge_dir)
    path_prepend: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    review_knowledge_file: Path | None = None
    # Raw ``[harness.phases.<phase>]`` entries (read-only) and the per-phase resolutions computed at load.
    phases: Mapping[str, Mapping[str, str]] = field(default_factory=lambda: MappingProxyType({}))
    resolutions: Mapping[str, PhaseResolution] = field(default_factory=lambda: MappingProxyType({}))

    def resolve(self, phase: str) -> PhaseResolution:
        """The backend/model resolution for ``phase``; computed on the fly for a section built without a load."""
        found = self.resolutions.get(phase)
        if found is not None:
            return found
        try:
            return resolve_phase(self.phases, phase, self.backend, _DEFAULT_BACKEND, valid_phases, PHASES_SECTION)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc


@dataclass
class HarnessConfig:
    harness: HarnessSection
    repo: RepoConfig
    vibe_heal: VibehealConfig = field(default_factory=VibehealConfig)
    focused_review: FocusedReviewConfig = field(default_factory=FocusedReviewConfig)
    address_comments: AddressCommentsConfig = field(default_factory=AddressCommentsConfig)
    regret_review: RegretReviewConfig = field(default_factory=RegretReviewConfig)
    quint: QuintConfig = field(default_factory=QuintConfig)
    test_layer_review: LayerReviewConfig = field(default_factory=LayerReviewConfig)
    convention_docs: ConventionDocsConfig = field(default_factory=ConventionDocsConfig)
    local_review: LocalReviewConfig = field(default_factory=LocalReviewConfig)
    auto_approve: AutoApproveConfig = field(default_factory=AutoApproveConfig)
    ci_fix: CiFixConfig = field(default_factory=CiFixConfig)
    merge: MergeConfig = field(default_factory=MergeConfig)
    vibe_types_repo: Path = field(default_factory=default_vibe_types_repo)
    target_language: str = "en"

    @property
    def repo_slug(self) -> str:
        if self.repo.name:
            return repo_slug_from_name(self.repo.name)
        return fallback_repo_slug(self.repo.working_dir)

    @property
    def lock_key(self) -> str:
        """Scoped to repo.working_dir, not just repo.name, so a second clone of the
        same origin (e.g. one dedicated to a cheaper backend for a single runner)
        doesn't contend for the same lock as the primary clone."""
        return working_dir_lock_key(self.repo_slug, self.repo.working_dir)


def _parse_env_file(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"repo.subdir[].env_file must be a string, got {value!r}")  # noqa: TRY003
    value = value.strip()
    if not value:
        return None
    return str(Path(value).expanduser())


def _parse_subdirs(raw_subdirs: list[dict]) -> list[SubDir]:
    subdirs = []
    for s in raw_subdirs:
        if "path" not in s:
            raise ConfigError("repo.subdir[].path is required")  # noqa: TRY003
        subdirs.append(
            SubDir(
                path=s["path"],
                pre_commands=[_parse_pre_command(pc) for pc in s.get("pre_commands", [])],
                coverage=s.get("coverage", False),
                timeout=s.get("timeout", 300),
                env_file=_parse_env_file(s.get("env_file")),
            )
        )
    return subdirs


def _parse_opencode_dir(raw_odir: str | None, working_dir: Path) -> Path | None:
    if not raw_odir:
        return None
    opencode_dir = Path(raw_odir).expanduser()
    try:
        opencode_dir.resolve().relative_to(working_dir.resolve())
    except ValueError:
        raise ConfigError(  # noqa: TRY003
            f"repo.opencode_dir '{opencode_dir}' must be inside repo.working_dir '{working_dir}'"
        ) from None
    return opencode_dir


_BASE_BRANCH_RE = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]*")


def _parse_base_branch(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"repo.base_branch must be a string, got {value!r}")  # noqa: TRY003
    name = value.strip()
    if not name:
        return None
    if name.startswith(("origin/", "refs/")):
        raise ConfigError(  # noqa: TRY003
            f"repo.base_branch must be a short branch name such as 'develop', got {value!r}"
        )
    if not _BASE_BRANCH_RE.fullmatch(name) or ".." in name or name.endswith((".lock", "/", ".")) or "//" in name:
        raise ConfigError(  # noqa: TRY003
            f"repo.base_branch {value!r} is not a valid git branch name "
            "(must not start with '-', and may contain only letters, digits, '.', '_', '-' and '/')"
        )
    return name


def _parse_extra_convention_docs(value: object) -> list[str]:
    if not isinstance(value, list):
        raise ConfigError(f"repo.extra_convention_docs must be a list of strings, got {value!r}")  # noqa: TRY003
    for item in value:
        if not isinstance(item, str):
            raise ConfigError(f"repo.extra_convention_docs entries must be strings, got {item!r}")  # noqa: TRY003
    return list(value)


def _parse_repo(r: dict, *, require_repo_name: bool) -> RepoConfig:
    if require_repo_name and not r.get("name"):
        raise ConfigError("repo.name is required")  # noqa: TRY003
    if r.get("name"):
        try:
            repo_slug_from_name(str(r["name"]))
        except ValueError:
            raise ConfigError(  # noqa: TRY003
                f"Invalid repo.name '{r['name']}': must match [A-Za-z0-9._/-]+ and not be '.' or '..'"
            ) from None
    if not r.get("working_dir"):
        raise ConfigError("repo.working_dir is required")  # noqa: TRY003

    subdirs = _parse_subdirs(r.get("subdir", []))

    working_dir = Path(r["working_dir"]).expanduser()
    opencode_dir = _parse_opencode_dir(r.get("opencode_dir"), working_dir)

    return RepoConfig(
        name=r.get("name") or "",
        working_dir=working_dir,
        subdirs=subdirs,
        opencode_dir=opencode_dir,
        name_provided=bool(r.get("name")),
        base_branch=_parse_base_branch(r.get("base_branch")),
        extra_convention_docs=_parse_extra_convention_docs(r.get("extra_convention_docs", [])),
    )


def _parse_auto_approve(section: dict) -> AutoApproveConfig:
    defaults = AutoApproveConfig()
    enabled = section.get("enabled", defaults.enabled)
    if not isinstance(enabled, bool):
        raise ConfigError(f"auto_approve.enabled must be a boolean, got {enabled!r}")  # noqa: TRY003
    values: dict[str, int] = {}
    for key in ("viewed_max_lines", "approve_max_lines"):
        value = section.get(key, getattr(defaults, key))
        # bool is an int subclass; reject it explicitly.
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"auto_approve.{key} must be a non-negative integer, got {value!r}")  # noqa: TRY003
        if value < 0:
            raise ConfigError(f"auto_approve.{key} must be a non-negative integer, got {value!r}")  # noqa: TRY003
        values[key] = value
    return AutoApproveConfig(enabled=enabled, **values)


def _parse_strict_section(
    name: str,
    section: dict,
    *,
    bool_keys: tuple[str, ...],
    int_keys: tuple[str, ...],
    defaults: object,
    min_value: int = 1,
    extra_keys: tuple[str, ...] = (),
) -> dict:
    """Validate a section that rejects unknown keys and integers below ``min_value``.

    ``extra_keys`` are accepted as known but are not validated here (the caller parses them).
    """
    for key in section:
        if key not in (*bool_keys, *int_keys, *extra_keys):
            raise ConfigError(f"{name}.{key} is not a recognized key")  # noqa: TRY003
    values: dict = {}
    for key in bool_keys:
        value = section.get(key, getattr(defaults, key))
        if not isinstance(value, bool):
            raise ConfigError(f"{name}.{key} must be a boolean, got {value!r}")  # noqa: TRY003
        values[key] = value
    for key in int_keys:
        value = section.get(key, getattr(defaults, key))
        # bool is an int subclass; reject it explicitly.
        if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
            kind = "positive" if min_value >= 1 else "non-negative"
            raise ConfigError(f"{name}.{key} must be a {kind} integer, got {value!r}")  # noqa: TRY003
        values[key] = value
    return values


def _parse_ci_fix(section: dict) -> CiFixConfig:
    return CiFixConfig(
        **_parse_strict_section(
            "ci_fix",
            section,
            bool_keys=("enabled",),
            int_keys=("max_fix_attempts",),
            defaults=CiFixConfig(),
        )
    )


def _parse_merge(section: dict) -> MergeConfig:
    return MergeConfig(
        **_parse_strict_section(
            "merge",
            section,
            bool_keys=("enabled", "require_all_files_viewed"),
            int_keys=("max_changed_lines",),
            defaults=MergeConfig(),
        )
    )


def _parse_test_layer_review(section: dict) -> LayerReviewConfig:
    return LayerReviewConfig(
        **_parse_strict_section(
            "test_layer_review",
            section,
            bool_keys=("enabled",),
            int_keys=(),
            defaults=LayerReviewConfig(),
        )
    )


def _parse_convention_docs(section: dict) -> ConventionDocsConfig:
    return ConventionDocsConfig(
        **_parse_strict_section(
            "convention_docs",
            section,
            bool_keys=("enabled",),
            int_keys=("max_chars",),
            defaults=ConventionDocsConfig(),
        )
    )


def _parse_host_keys(h: dict) -> tuple[str | None, dict[str, Any], str | None, bool]:
    """Validate ``[harness] host``, ``[harness.host_options]`` and ``host_token_cmd`` types. Reads no environment."""
    if "gh_token_cmd" in h:
        raise ConfigError(  # noqa: TRY003
            "harness.gh_token_cmd was removed; use harness.host_token_cmd "
            "(the command is no longer run through a shell: pipes, redirects and variable expansion are not interpreted)"
        )
    host = h.get("host")
    if host is not None and not isinstance(host, str):
        raise ConfigError(f"harness.host must be a string, got {host!r}")  # noqa: TRY003
    options = h.get("host_options", {})
    if not isinstance(options, dict):
        raise ConfigError(f"harness.host_options must be a table, got {options!r}")  # noqa: TRY003
    token_cmd = h.get("host_token_cmd")
    if token_cmd is not None and not isinstance(token_cmd, str):
        raise ConfigError(f"harness.host_token_cmd must be a string, got a {type(token_cmd).__name__}")  # noqa: TRY003
    disclaimer = h.get("disclaimer", True)
    if not isinstance(disclaimer, bool):
        raise ConfigError(f"harness.disclaimer must be a boolean, got {disclaimer!r}")  # noqa: TRY003
    return host, dict(options), token_cmd, disclaimer


def _parse_phases(
    raw: Any, tool_backend: str | None
) -> tuple[Mapping[str, Mapping[str, str]], dict[str, PhaseResolution]]:
    if not isinstance(raw, dict):
        raise ConfigError(f"[{PHASES_SECTION}] must be a table, got {type(raw).__name__}")  # noqa: TRY003
    try:
        resolutions = {
            key: resolve_phase(raw, key, tool_backend, _DEFAULT_BACKEND, valid_phases, PHASES_SECTION)
            for key in valid_phases
        }
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    return MappingProxyType({k: MappingProxyType(dict(v)) for k, v in raw.items()}), resolutions


def _parse_harness_section(h: dict) -> HarnessSection:
    backend = h.get("backend", _DEFAULT_BACKEND)
    if backend not in backends.names():
        raise ConfigError(f"Invalid backend '{backend}': must be {backends.describe_names()}")  # noqa: TRY003
    phases, resolutions = _parse_phases(h.get("phases", {}), h.get("backend"))

    path_prepend = list(h.get("path_prepend", {}).values())
    rkf = h.get("review_knowledge_file")
    host, host_options, host_token_cmd, disclaimer = _parse_host_keys(h)
    return HarnessSection(
        backend=backend,
        host=host,
        host_options=host_options,
        host_token_cmd=host_token_cmd,
        disclaimer=disclaimer,
        backend_timeout_seconds=h.get("backend_timeout_seconds", 900),
        knowledge_dir=Path(h["knowledge_dir"]).expanduser() if "knowledge_dir" in h else default_knowledge_dir(),
        path_prepend=path_prepend,
        env=h.get("env", {}),
        review_knowledge_file=Path(rkf).expanduser() if rkf else None,
        phases=phases,
        resolutions=MappingProxyType(resolutions),
    )


def _parse_vibe_heal(vh: dict) -> VibehealConfig:
    return VibehealConfig(
        enabled=vh.get("enabled", False),
        python=vh.get("python", ""),
        authors=vh.get("authors", "*"),
        vibe_heal_timeout=vh.get("vibe_heal_timeout", 600),
        vibe_heal_post_timeout=vh.get("vibe_heal_post_timeout", 120),
        min_reanalysis_interval_hours=vh.get("min_reanalysis_interval_hours", 24.0),
        prune_projects_enabled=vh.get("prune_projects_enabled", False),
        prune_older_than_minutes=vh.get("prune_older_than_minutes", 60),
        prune_projects_timeout=vh.get("prune_projects_timeout", 120),
    )


def _parse_focused_review(fr: dict) -> FocusedReviewConfig:
    return FocusedReviewConfig(
        enabled=fr.get("enabled", False),
    )


def _parse_target_language(data: dict) -> str:
    """Top-level ``target_language`` (``en`` or ``es``); absent is ``en``, invalid warns and falls back to ``en``."""
    return resolve_target_language(data.get("target_language"), "target_language")


def _parse_vibe_types_repo(data: dict) -> Path:
    """Top-level ``vibe_types_repo``; the deprecated ``[focused_review] vibe_types_repo`` is the fallback."""
    raw = data.get("vibe_types_repo", data.get("focused_review", {}).get("vibe_types_repo"))
    return Path(raw).expanduser() if raw else default_vibe_types_repo()


def _parse_address_comments(ac: dict) -> AddressCommentsConfig:
    raw_tc = ac.get("trusted_commenters", "*")
    if isinstance(raw_tc, str):
        trusted_commenters: str | list[str] = raw_tc
    else:
        trusted_commenters = list(raw_tc)
    return AddressCommentsConfig(
        trusted_commenters=trusted_commenters,
        **_parse_strict_section(
            "address_comments",
            ac,
            bool_keys=("enabled", "push_wait_for_ci", "push_on_cancel"),
            int_keys=("push_every_commits", "push_every_minutes"),
            defaults=AddressCommentsConfig(),
            min_value=0,
            extra_keys=("trusted_commenters",),
        ),
    )


def _parse_regret_review(rr: dict) -> RegretReviewConfig:
    raw_rr_authors = rr.get("authors", "*")
    return RegretReviewConfig(
        enabled=rr.get("enabled", False),
        max_diff_lines=rr.get("max_diff_lines", 50),
        authors=raw_rr_authors if isinstance(raw_rr_authors, str) else list(raw_rr_authors),
        regret_review_timeout=rr.get("regret_review_timeout", 300),
    )


def _parse_quint(section: Any) -> QuintConfig:
    if not isinstance(section, dict):
        raise ConfigError(f"[quint] must be a table, got {type(section).__name__}")  # noqa: TRY003
    values = _parse_strict_section(
        "quint",
        section,
        bool_keys=("enabled", "verify", "keep"),
        int_keys=("max_files", "max_samples", "verify_max_steps", "budget_minutes", "step_timeout_minutes"),
        defaults=QuintConfig(),
        extra_keys=("paths", "quint_path"),
    )
    paths = section.get("paths", [])
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise ConfigError(f"quint.paths must be a list of strings, got {paths!r}")  # noqa: TRY003
    quint_path = section.get("quint_path")
    if quint_path is not None and not isinstance(quint_path, str):
        raise ConfigError(f"quint.quint_path must be a string, got {quint_path!r}")  # noqa: TRY003
    return QuintConfig(paths=list(paths), quint_path=quint_path, **values)


def _parse_local_review(lr: dict) -> LocalReviewConfig:
    return LocalReviewConfig(
        base=lr.get("base") or None,
        output_dir=lr.get("output_dir") or None,
    )


def load_config(path: Path, *, require_repo_name: bool = True) -> HarnessConfig:
    try:
        data = load_toml(path)
    except TOMLDecodeError as e:
        raise ConfigError(f"Invalid TOML in config file: {e}") from None  # noqa: TRY003

    harness_section = _parse_harness_section(data.get("harness", {}))
    repo = _parse_repo(data.get("repo", {}), require_repo_name=require_repo_name)
    vibe_heal = _parse_vibe_heal(data.get("vibe_heal", {}))
    focused_review = _parse_focused_review(data.get("focused_review", {}))
    address_comments = _parse_address_comments(data.get("address_comments", {}))
    regret_review = _parse_regret_review(data.get("regret_review", {}))
    quint = _parse_quint(data.get("quint", {}))
    test_layer_review = _parse_test_layer_review(data.get("test_layer_review", {}))
    convention_docs = _parse_convention_docs(data.get("convention_docs", {}))
    auto_approve = _parse_auto_approve(data.get("auto_approve", {}))
    ci_fix = _parse_ci_fix(data.get("ci_fix", {}))
    merge = _parse_merge(data.get("merge", {}))
    local_review = _parse_local_review(data.get("local_review", {}))

    return HarnessConfig(
        harness=harness_section,
        repo=repo,
        vibe_heal=vibe_heal,
        focused_review=focused_review,
        address_comments=address_comments,
        regret_review=regret_review,
        quint=quint,
        test_layer_review=test_layer_review,
        convention_docs=convention_docs,
        local_review=local_review,
        auto_approve=auto_approve,
        ci_fix=ci_fix,
        merge=merge,
        vibe_types_repo=_parse_vibe_types_repo(data),
        target_language=_parse_target_language(data),
    )


# --- Quint availability (#325) ------------------------------------------------------------------------------------

QUINT_MIN_VERSION: tuple[int, int, int] = (0, 35, 0)
QUINT_SUBMODULE = "vendor/quint"
_QUINT_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_QUINT_CMD_TIMEOUT = 120
_QUINT_BINARY_NOT_FOUND = "quint binary not found"


@dataclass(frozen=True)
class QuintAvailability:
    """Result of the per-pass Quint availability gate; ``reason`` names the failing check when not active."""

    active: bool
    reason: str | None = None
    binary: str | None = None
    version: tuple[int, int, int] | None = None
    skills_dir: Path | None = None
    java_available: bool = False


def default_quint_checkout() -> Path | None:
    """Return <repo>/vendor/quint, found by walking up from this file to the first dir containing .git."""
    for parent in Path(__file__).resolve().parents:
        if (parent / ".git").exists():
            return (parent / "vendor" / "quint").resolve()
    return None


def _parse_quint_version(text: str) -> tuple[int, int, int] | None:
    match = _QUINT_VERSION_RE.search(text)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def check_quint_availability(
    quint: QuintConfig,
    *,
    checkout: Path | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> QuintAvailability:
    """Decide whether Quint is active this pass; checks run in order and stop at the first failure.

    With ``quint.enabled`` false nothing is probed (no PATH lookup, subprocess or submodule sync).
    ``which`` and ``run`` are injectable so tests need no real Quint.
    """
    if not quint.enabled:
        return QuintAvailability(active=False, reason="quint disabled")
    # shutil.which resolves both a bare command name (PATH) and an explicit path.
    binary = which(quint.quint_path or "quint")
    if not binary:
        return QuintAvailability(active=False, reason=_QUINT_BINARY_NOT_FOUND)
    try:
        proc = run([binary, "--version"], capture_output=True, text=True, timeout=_QUINT_CMD_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return QuintAvailability(active=False, reason=_QUINT_BINARY_NOT_FOUND, binary=binary)
    version = _parse_quint_version(proc.stdout or "") if proc.returncode == 0 else None
    if version is None:
        # An unparsable --version is treated exactly like a missing binary.
        return QuintAvailability(active=False, reason=_QUINT_BINARY_NOT_FOUND, binary=binary)
    if version < QUINT_MIN_VERSION:
        need = ".".join(map(str, QUINT_MIN_VERSION))
        got = ".".join(map(str, version))
        return QuintAvailability(
            active=False, reason=f"quint version {got} is older than {need}", binary=binary, version=version
        )
    root = checkout if checkout is not None else default_quint_checkout()
    if root is None:
        return QuintAvailability(active=False, reason="vendor/quint not synced", binary=binary, version=version)
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        run(
            ["git", "-C", str(root.parent.parent), "submodule", "update", "--init", QUINT_SUBMODULE],
            capture_output=True,
            text=True,
            timeout=_QUINT_CMD_TIMEOUT,
            check=False,
        )
    skills = root / "skills"
    if not skills.is_dir():
        return QuintAvailability(active=False, reason="vendor/quint not synced", binary=binary, version=version)
    return QuintAvailability(
        active=True,
        binary=binary,
        version=version,
        skills_dir=skills,
        java_available=which("java") is not None,
    )
