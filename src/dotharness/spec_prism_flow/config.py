from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from dotharness import backends
from dotharness.backends.phases import resolve_phase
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
    # Accepted and validated but unused (D6).
    backend: str = DEFAULT_AGENT_BACKEND


@dataclass
class PlanConfig:
    workspace_dir: Path
    phase_dir: Path
    conventions_path: Path | None = None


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


def _expand_optional(raw: str | None) -> Path | None:
    return Path(raw).expanduser() if raw else None


def _parse_agent(data: dict) -> AgentConfig:
    a = data.get("agent", {})
    return AgentConfig(backend=parse_backend(a.get("backend", DEFAULT_AGENT_BACKEND), "agent.backend"))


def _parse_plan(data: dict) -> PlanConfig:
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
    return SpecPrismFlowConfig(
        agent=_parse_agent(data),
        plan=_parse_plan(data),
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
