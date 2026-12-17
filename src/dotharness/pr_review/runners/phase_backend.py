"""Per-phase backend resolution shared by the runners: pre-flight availability check, start-of-run logging, and
backend construction.

Neither the log line nor the error carries argv, environment or backend output.
"""

import logging
import os
from shutil import which

from dotharness import backends
from dotharness.backends.phases import PhaseResolution, format_phase
from dotharness.pr_review.backend import Backend
from dotharness.pr_review.config import ConfigError, HarnessConfig
from dotharness.repo_guard import IdentityCheck

__all__ = ["backend_available", "build_backend", "start_phase"]

logger = logging.getLogger(__name__)


def backend_available(config: HarnessConfig, backend_name: str) -> bool:
    """Whether ``backend_name``'s executable is findable under the search path the runner uses.

    The search path is the one the agent runs with: ``path_prepend`` entries first, then ``PATH``. This is the single
    place that defines "is this backend available right now"; ``start_phase`` (the runtime pre-flight) and ``validate``
    (config-time check) both call it, so a config cannot pass validation yet fail at run time (or vice versa) because
    one of them forgot ``path_prepend``.
    """
    executable = backends.get(backend_name).executable
    search_path = os.pathsep.join([*config.harness.path_prepend, os.environ.get("PATH", os.defpath)])
    return which(executable, path=search_path) is not None


def start_phase(config: HarnessConfig, phase: str) -> PhaseResolution:
    """Resolve ``phase``, fail fast when its backend binary is missing, and log the resolution at INFO.

    There is no fallback to ``[harness] backend``. ``Backend.run`` itself still returns 127 for a missing executable.
    The availability check is shared with ``validate`` via :func:`backend_available`, so the search path is the one
    the agent runs with: ``path_prepend`` entries first, then ``PATH``.
    """
    resolution = config.harness.resolve(phase)
    if not backend_available(config, resolution.backend.value):
        executable = backends.get(resolution.backend.value).executable
        raise ConfigError(  # noqa: TRY003
            f"phase {phase}: backend {resolution.backend.value} is unavailable: "
            f"executable {executable!r} not found on PATH"
        )
    logger.info("%s", format_phase(resolution))
    return resolution


def build_backend(
    config: HarnessConfig,
    phase: str,
    env: dict[str, str],
    *,
    identity_check: IdentityCheck | None = None,
    max_retries: int = 1,
    timeout: int | None = None,
) -> Backend:
    """Resolve the phase, pre-flight its backend, log it, and construct a :class:`Backend`.

    This is the single entry point that ties ``phase → Backend`` together: resolve, availability check, start-of-run
    log, and construction. A new phase that forgets the pre-flight or the model is not possible — every step lives
    here. Callers supply only the env, identity check and max_retries; everything else is derived from config and
    the phase name.
    """
    resolution = start_phase(config, phase)
    return Backend(
        resolution.backend.value,
        timeout if timeout is not None else config.harness.backend_timeout_seconds,
        config.harness.path_prepend,
        env,
        identity_check=identity_check,
        max_retries=max_retries,
        model=resolution.model,
        target_language=config.target_language,
    )
