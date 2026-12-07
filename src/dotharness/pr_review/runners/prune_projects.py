import asyncio
import logging
import subprocess

from dotharness.pr_review.config import HarnessConfig, SubDir
from dotharness.pr_review.runners.common import env_file_args, env_file_error, log_called_process_output, run_cmd

logger = logging.getLogger(__name__)


async def run(config: HarnessConfig, env: dict) -> None:
    """Delete stale vibe_heal temp SonarQube projects in every configured subdir.

    A subdir's SonarQube project key comes from its configured `env_file` (passed to
    vibe_heal as `--env-file`), otherwise from vibe_heal's default `.env.vibeheal` /
    `.env` lookup in the subdir. A configured `env_file` that is not an existing
    regular file logs a warning and skips that subdir. This
    runs `vibe_heal prune-projects` once per subdir rather than once per repo. Disabled
    by default (`vibe_heal.prune_projects_enabled`) since it deletes projects with
    `--yes`, skipping the CLI's own confirmation prompt. A failure in one subdir is
    logged and never raised, so it can't block the base analysis or PR review that
    follow it in review-prs.
    """
    if not config.vibe_heal.prune_projects_enabled:
        return

    for subdir in config.repo.subdirs:
        await _prune_subdir(subdir, config, env)


async def _prune_subdir(subdir: SubDir, config: HarnessConfig, env: dict) -> None:
    subdir_path = str(config.repo.working_dir / subdir.path)
    env_error = env_file_error(config, subdir)
    if env_error:
        logger.warning("vibe_heal prune-projects skipped: %s", env_error)
        return
    cmd = [
        config.vibe_heal.python,
        "-m",
        "dotharness.vibe_heal",
        "prune-projects",
        "--yes",
        "--older-than",
        str(config.vibe_heal.prune_older_than_minutes),
    ]
    cmd += env_file_args(config.repo, subdir)
    logger.info("Running vibe_heal prune-projects in %s", subdir_path)
    try:
        async with asyncio.timeout(config.vibe_heal.prune_projects_timeout):
            await run_cmd(cmd, cwd=subdir_path, env=env)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, TimeoutError) as e:
        logger.warning("vibe_heal prune-projects failed in %s: %s", subdir_path, e)
        if isinstance(e, subprocess.CalledProcessError):
            log_called_process_output(e, logger.warning, "vibe_heal prune-projects")
