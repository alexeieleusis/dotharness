"""Prose review of a plan document via the shared backend layer.

Awaits ``ai_backend.launch``; the CLI boundary owns the event loop. Neither argv, env nor prompt text is logged.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from importlib import resources
from pathlib import Path

from dotharness.ai_backend import BackendOptions, launch
from dotharness.backends import BackendName
from dotharness.backends.claude import ClaudeOptions
from dotharness.backends.opencode import OpencodeOptions
from dotharness.backends.phases import PhaseResolution, format_phase, with_model
from dotharness.backends.pi import PiOptions
from dotharness.git_utils import git_toplevel
from dotharness.language import DEFAULT_LANGUAGE
from dotharness.spec_prism_flow.config import ProseReviewConfig

# Not either backend's own 1800-second full-build-cycle default: a prose review is a
# single-file copy-edit, not a full agent build cycle.
DEFAULT_PROSE_REVIEW_TIMEOUT_SECONDS = 900  # 15 minutes

_SKILL_RELATIVE_PATH = "skills/asd-ste100/SKILL.md"

logger = logging.getLogger(__name__)


def _skill_path() -> Path:
    return Path(str(resources.files("dotharness") / _SKILL_RELATIVE_PATH))


def _build_prompt(skill_path: Path, relative_target: Path) -> str:
    return (
        f"Read {skill_path}. Apply it, in Strict mode, to {relative_target}.\n\n"
        f"Edit {relative_target} in place using your file-editing tools. Do not print "
        "the rewritten text back as your response instead of editing the file. The "
        "skill's default behavior of returning rewritten text and nothing else does "
        "not apply here. There is no human to paste it back in.\n\n"
        "Preserve the document's meaning and its section structure. Preserve every "
        "code identifier, CLI command, file path, and quoted name exactly, per the "
        "skill's 'Code and names' rule.\n\n"
        "Do not add, remove, or reorder sections. Do not add any commentary about "
        "the changes you made."
    )


# One entry per registered backend; tests/backends asserts the keys equal ``BackendName``.
PROSE_REVIEW_PROFILES: dict[BackendName, Callable[[Path], BackendOptions]] = {
    # Deliberately no auto=True: asymmetric with the Claude options.
    BackendName.OPENCODE: lambda toplevel: OpencodeOptions(standalone=True, opencode_dir=toplevel),
    # cwd (the target's toplevel) scopes Pi; context files stay on, like opencode.
    BackendName.PI: lambda _toplevel: PiOptions(no_session=True),
    BackendName.CLAUDE: lambda _toplevel: ClaudeOptions(skip_permissions=True, disable_slash_commands=True),
}


# Profiles for an unattended agent that only answers on stdout (refine-work-item). Neither profile allows a shell
# where the backend can express that. ``READ_ONLY_PROFILES`` is for a configured checkout (the argument is its
# path); ``NO_TOOLS_PROFILES`` is for an ungrounded run in an empty scratch directory.
# Claude profiles remove tools with ``--tools`` (``--allowedTools`` only pre-approves, so host settings could
# otherwise let a default tool run); ``--disallowedTools`` is defence in depth.
# Opencode has no tool restriction flag: without ``auto`` its unattended run cannot approve a shell command.
# Pi cannot express "read tools only" through ``PiOptions``, so its read-only profile also disables every tool.
READ_ONLY_PROFILES: dict[BackendName, Callable[[Path], BackendOptions]] = {
    BackendName.OPENCODE: lambda checkout: OpencodeOptions(standalone=True, opencode_dir=checkout),
    BackendName.PI: lambda _checkout: PiOptions(no_session=True, no_tools=True),
    BackendName.CLAUDE: lambda _checkout: ClaudeOptions(
        tools="Read,Grep,Glob",
        permission_mode="default",
        disallowed_tools="Bash,Write,Edit,WebFetch",
        disable_slash_commands=True,
    ),
}

NO_TOOLS_PROFILES: dict[BackendName, Callable[[Path], BackendOptions]] = {
    BackendName.OPENCODE: lambda scratch: OpencodeOptions(standalone=True, opencode_dir=scratch),
    BackendName.PI: lambda _scratch: PiOptions(no_session=True, no_tools=True, no_context_files=True),
    BackendName.CLAUDE: lambda _scratch: ClaudeOptions(
        tools="", permission_mode="default", disallowed_tools="Bash,Write,Edit,WebFetch", disable_slash_commands=True
    ),
}


def _backend_options(backend: str, target_toplevel: Path) -> BackendOptions:
    return PROSE_REVIEW_PROFILES[BackendName(backend)](target_toplevel)


def _phase_label(cfg: ProseReviewConfig) -> str:
    """Render the phase, backend and model for a failure warning; never raises.

    An unknown backend string cannot become a ``BackendName``, so the raw string is named instead."""
    try:
        return format_phase(PhaseResolution("prose_review", BackendName(cfg.backend), cfg.model, "phase"))
    except ValueError:
        line = f"phase prose_review -> backend {cfg.backend}"
        return line if cfg.model is None else f"{line} [model {cfg.model}]"


def _failure_reasons(
    timed_out: bool,
    not_found: bool,
    returncode: int,
    timeout_seconds: float = DEFAULT_PROSE_REVIEW_TIMEOUT_SECONDS,
) -> list[str]:
    """Describe each way a finished backend run failed, in report order; empty when it succeeded."""
    reasons: list[str] = []
    if timed_out:
        reasons.append(f"timed out after {timeout_seconds:g}s")
    if not_found:
        reasons.append("backend executable not found")
    if returncode != 0:
        reasons.append(f"exited with code {returncode}")
    return reasons


async def review_document(
    cfg: ProseReviewConfig,
    target_path: Path,
    target_language: str = DEFAULT_LANGUAGE,
) -> None:
    """Review `target_path` in place using the asd-ste100 Strict-mode skill, via the `cfg.backend` CLI harness.

    No-op when `cfg.enabled` is False. Never raises: any failure is logged as a warning and swallowed. The backend
    runs in the target's git toplevel; no retry, no cleanup.
    A non-English `target_language` does not skip the review; it is best effort for those languages."""
    if not cfg.enabled:
        return

    label = _phase_label(cfg)
    try:
        resolved_target = target_path.resolve()
        target_toplevel = await git_toplevel(resolved_target.parent)
        relative_target = resolved_target.relative_to(target_toplevel.resolve())

        skill_path = _skill_path()
        if not skill_path.exists():
            logger.warning("prose review skipped for %s: skill file not found at %s", target_path, skill_path)
            return

        prompt = _build_prompt(skill_path, relative_target)
        options = _backend_options(cfg.backend, target_toplevel)
        options = with_model(options, cfg.model)
        result = await launch(
            cfg.backend,
            prompt,
            cwd=target_toplevel,
            timeout=DEFAULT_PROSE_REVIEW_TIMEOUT_SECONDS,
            max_retries=0,
            backend_options=options,
            target_language=target_language,
        )
        for reason in _failure_reasons(result.timed_out, result.not_found, result.returncode):
            logger.warning("prose review of %s failed (%s): %s", target_path, label, reason)
    except Exception as exc:
        logger.warning("prose review of %s failed (%s): %s", target_path, label, exc)
