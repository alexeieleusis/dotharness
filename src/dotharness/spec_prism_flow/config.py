from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotharness import backends
from dotharness.backends.phases import resolve_phase
from dotharness.code_host.factory import HostSelection
from dotharness.fileio import TOMLDecodeError, load_toml
from dotharness.language import DEFAULT_LANGUAGE, resolve_target_language
from dotharness.paths import default_knowledge_dir

DEFAULT_AGENT_BACKEND = "claude"
DEFAULT_CONFIG_FILE = ".spec-prism-flow.toml"


class ConfigError(ValueError):
    pass


def parse_backend(value: str, field_name: str) -> str:
    if value not in backends.names():
        raise ConfigError(f"Invalid {field_name} '{value}': must be {backends.describe_names()}")  # noqa: TRY003
    return value


def resolve_config_path(config_path_str: str | None) -> Path:
    return Path(config_path_str).expanduser() if config_path_str else Path(DEFAULT_CONFIG_FILE)


@dataclass
class AgentConfig:
    # Validated against the known backends. The refine-work-item command uses it to run its agent.
    backend: str = DEFAULT_AGENT_BACKEND


@dataclass
class PlanConfig:
    workspace_dir: Path
    phase_dir: Path
    conventions_path: Path | None = None


class _AbsentPlanConfig(PlanConfig):
    """Stands in for ``[plan]`` when only ``[work_items]`` is configured (refine-work-item).

    Reading ``workspace_dir`` or ``phase_dir`` raises ``ConfigError``, so a plan-flow command still fails loudly.
    """

    def __init__(self) -> None:
        self.conventions_path = None

    @property  # type: ignore[override]
    def workspace_dir(self) -> Path:  # ty: ignore[incompatible-property-override]
        raise ConfigError("plan.workspace_dir is required")  # noqa: TRY003

    @property  # type: ignore[override]
    def phase_dir(self) -> Path:  # ty: ignore[incompatible-property-override]
        raise ConfigError("plan.phase_dir is required")  # noqa: TRY003


@dataclass
class WorkItemsConfig:
    """The ``[work_items]`` table: which work items to refine, where, and which code host to ask."""

    label: str
    repository: str
    host: HostSelection
    checkout_path: Path | None = None


@dataclass
class ProseReviewConfig:
    enabled: bool = False
    backend: str = DEFAULT_AGENT_BACKEND
    model: str | None = None


@dataclass
class HarnessSection:
    knowledge_dir: Path = field(default_factory=default_knowledge_dir)


@dataclass
class SpecPrismFlowConfig:
    agent: AgentConfig
    plan: PlanConfig
    harness: HarnessSection
    prose_review: ProseReviewConfig = field(default_factory=ProseReviewConfig)
    target_language: str = DEFAULT_LANGUAGE
    work_items: WorkItemsConfig | None = None

    def require_work_items(self) -> WorkItemsConfig:
        """Return the ``[work_items]`` config, or raise ``ConfigError`` when the table is absent."""
        if self.work_items is None:
            raise ConfigError(_WORK_ITEMS_REQUIRED)
        return self.work_items


_WORK_ITEMS_REQUIRED = "[work_items] section is required"
_NEITHER_SECTION = f"{_WORK_ITEMS_REQUIRED} (or a [plan] section for the plan flow)"
_HOST_SETTING = "[work_items.host] name"


def _expand_optional(raw: str | None) -> Path | None:
    return Path(raw).expanduser() if raw else None


def _parse_agent(data: dict) -> AgentConfig:
    a = data.get("agent", {})
    return AgentConfig(backend=parse_backend(a.get("backend", DEFAULT_AGENT_BACKEND), "agent.backend"))


def _required_str(table: dict, key: str) -> str:
    value = table.get(key)
    if value is None or value == "":
        raise ConfigError(f"work_items.{key} is required")  # noqa: TRY003
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"work_items.{key} must be a non-empty string")  # noqa: TRY003
    return value


def _parse_host(table: dict, working_directory: Path | None) -> HostSelection:
    raw = table.get("host", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"[work_items.host] must be a table, got {type(raw).__name__}")  # noqa: TRY003
    name: Any = raw.get("name")
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise ConfigError("work_items.host.name must be a non-empty string")  # noqa: TRY003
    options = raw.get("options", {})
    if not isinstance(options, dict):
        raise ConfigError(f"[work_items.host] options must be a table, got {type(options).__name__}")  # noqa: TRY003
    if options and name is None:
        raise ConfigError("work_items.host.options requires work_items.host.name")  # noqa: TRY003
    token_cmd = raw.get("token_cmd")
    if token_cmd is not None and not isinstance(token_cmd, str):
        raise ConfigError("work_items.host.token_cmd must be a string")  # noqa: TRY003
    return HostSelection(
        setting=_HOST_SETTING,
        name=name,
        options=dict(options),
        token_cmd=token_cmd or None,
        working_directory=working_directory,
    )


def _parse_work_items(data: dict) -> WorkItemsConfig:
    """Parse ``[work_items]``. Raises ``ConfigError`` when the table or a required key is missing."""
    w = data.get("work_items")
    if w is None:
        raise ConfigError(_WORK_ITEMS_REQUIRED)
    if not isinstance(w, dict):
        raise ConfigError(f"[work_items] must be a table, got {type(w).__name__}")  # noqa: TRY003
    checkout_raw = w.get("checkout_path")
    if checkout_raw is not None and not isinstance(checkout_raw, str):
        raise ConfigError("work_items.checkout_path must be a string")  # noqa: TRY003
    checkout_path = _expand_optional(checkout_raw)
    return WorkItemsConfig(
        label=_required_str(w, "label"),
        repository=_required_str(w, "repository"),
        host=_parse_host(w, checkout_path),
        checkout_path=checkout_path,
    )


def _parse_plan(data: dict) -> PlanConfig:
    if "plan" not in data and "work_items" in data:
        return _AbsentPlanConfig()
    p = data.get("plan", {})
    if not p.get("workspace_dir"):
        raise ConfigError("plan.workspace_dir is required")  # noqa: TRY003
    if not p.get("phase_dir"):
        raise ConfigError("plan.phase_dir is required")  # noqa: TRY003
    return PlanConfig(
        workspace_dir=Path(p["workspace_dir"]).expanduser(),
        phase_dir=Path(p["phase_dir"]).expanduser(),
        conventions_path=_expand_optional(p.get("conventions_path")),
    )


def _parse_harness(data: dict) -> HarnessSection:
    h = data.get("harness", {})
    return HarnessSection(knowledge_dir=_expand_optional(h.get("knowledge_dir")) or default_knowledge_dir())


def _parse_prose_review(data: dict) -> ProseReviewConfig:
    pr = data.get("prose_review", {})
    parse_backend(pr.get("backend", DEFAULT_AGENT_BACKEND), "prose_review.backend")
    flat_model = pr.get("model")
    if "model" in pr and (not isinstance(flat_model, str) or not flat_model.strip()):
        raise ConfigError("prose_review.model must be a non-empty string")  # noqa: TRY003
    phases = pr.get("phases", {})
    if not isinstance(phases, dict):
        raise ConfigError(f"[prose_review.phases] must be a table, got {type(phases).__name__}")  # noqa: TRY003
    try:
        resolution = resolve_phase(
            phases, "prose_review", pr.get("backend"), DEFAULT_AGENT_BACKEND, ("prose_review",), "prose_review.phases"
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    return ProseReviewConfig(
        enabled=pr.get("enabled", False),
        backend=resolution.backend.value,
        model=resolution.model if resolution.model is not None else flat_model,
    )


def _parse_target_language(data: dict) -> str:
    return resolve_target_language(data.get("target_language"), "target_language")


def _config_from_data(data: dict) -> SpecPrismFlowConfig:
    if "work_items" not in data and "plan" not in data:
        raise ConfigError(_NEITHER_SECTION)
    return SpecPrismFlowConfig(
        agent=_parse_agent(data),
        plan=_parse_plan(data),
        work_items=_parse_work_items(data) if "work_items" in data else None,
        harness=_parse_harness(data),
        prose_review=_parse_prose_review(data),
        target_language=_parse_target_language(data),
    )


def load_config(path: Path) -> SpecPrismFlowConfig:
    """Load the config. Unknown keys and tables (e.g. legacy ``[build]``, ``[review]``, ``[vibe_heal]``) are ignored."""
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")  # noqa: TRY003

    try:
        data = load_toml(path)
    except TOMLDecodeError as e:
        raise ConfigError(f"Invalid TOML in config file: {e}") from None  # noqa: TRY003

    return _config_from_data(data)
