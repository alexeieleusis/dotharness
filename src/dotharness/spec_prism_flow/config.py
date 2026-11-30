from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from dotharness.ai_backend import BACKEND_NAMES
from dotharness.fileio import TOMLDecodeError, load_toml
from dotharness.paths import default_knowledge_dir

DEFAULT_AGENT_BACKEND = "claude"
DEFAULT_CONFIG_FILE = ".spec-prism-flow.toml"


class ConfigError(ValueError):
    pass


def parse_backend(value: str, field_name: str) -> str:
    if value not in BACKEND_NAMES:
        raise ConfigError(f"Invalid {field_name} '{value}': must be 'claude' or 'opencode'")  # noqa: TRY003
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


@dataclass
class HarnessSection:
    knowledge_dir: Path = field(default_factory=default_knowledge_dir)


@dataclass
class SpecPrismFlowConfig:
    agent: AgentConfig
    plan: PlanConfig
    harness: HarnessSection
    prose_review: ProseReviewConfig = field(default_factory=ProseReviewConfig)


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
    return ProseReviewConfig(
        enabled=pr.get("enabled", False),
        backend=parse_backend(pr.get("backend", DEFAULT_AGENT_BACKEND), "prose_review.backend"),
    )


def load_config(path: Path) -> SpecPrismFlowConfig:
    """Load the config. Unknown keys and tables (e.g. legacy ``[build]``, ``[review]``, ``[vibe_heal]``) are ignored."""
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")  # noqa: TRY003

    try:
        data = load_toml(path)
    except TOMLDecodeError as e:
        raise ConfigError(f"Invalid TOML in config file: {e}") from None  # noqa: TRY003

    return SpecPrismFlowConfig(
        agent=_parse_agent(data),
        plan=_parse_plan(data),
        harness=_parse_harness(data),
        prose_review=_parse_prose_review(data),
    )
