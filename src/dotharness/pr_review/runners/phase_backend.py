"""Per-phase backend resolution shared by the runners: pre-flight availability check and start-of-run logging.

Neither the log line nor the error carries argv, environment or backend output.
"""

import logging
import os
from shutil import which

from dotharness import backends
from dotharness.backends.phases import PhaseResolution, format_phase
from dotharness.pr_review.config import ConfigError, HarnessConfig

__all__ = ["start_phase"]

logger = logging.getLogger(__name__)


def start_phase(config: HarnessConfig, phase: str) -> PhaseResolution:
    """Resolve ``phase``, fail fast when its backend binary is missing, and log the resolution at INFO.

    There is no fallback to ``[harness] backend``. ``Backend.run`` itself still returns 127 for a missing executable.
    The search path is the one the agent runs with: ``path_prepend`` entries first, then ``PATH``.
    """
    resolution = config.harness.resolve(phase)
    executable = backends.get(resolution.backend.value).executable
    search_path = os.pathsep.join([*config.harness.path_prepend, os.environ.get("PATH", os.defpath)])
    if which(executable, path=search_path) is None:
        raise ConfigError(  # noqa: TRY003
            f"phase {phase}: backend {resolution.backend.value} is unavailable: "
            f"executable {executable!r} not found on PATH"
        )
    logger.info("%s", format_phase(resolution))
    return resolution
