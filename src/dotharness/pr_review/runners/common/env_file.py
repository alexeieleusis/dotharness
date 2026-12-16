from pathlib import Path

from dotharness.pr_review.config import HarnessConfig, RepoConfig, SubDir


def resolve_env_file(repo: RepoConfig, subdir: SubDir) -> Path | None:
    """Absolute path of the subdir's vibe_heal env file, or None when unset.

    Relative paths resolve against ``repo.working_dir`` (not the subdir path or the process cwd).
    No containment check and no symlink resolution: the file may live anywhere.
    """
    if subdir.env_file is None:
        return None
    return repo.working_dir.absolute() / subdir.env_file


def env_file_args(repo: RepoConfig, subdir: SubDir) -> list[str]:
    """Argv tail ``["--env-file", <path>]`` for vibe_heal, or ``[]`` when the subdir has no env file."""
    resolved = resolve_env_file(repo, subdir)
    return [] if resolved is None else ["--env-file", str(resolved)]


def env_file_error(config: HarnessConfig, subdir: SubDir) -> str | None:
    """Return an error message when the subdir's configured env_file is not an existing regular file.

    None when env_file is unset or the file exists. Only the path is checked; the file is never opened.
    """
    resolved = resolve_env_file(config.repo, subdir)
    if resolved is None or resolved.is_file():
        return None
    return f"env_file for subdir {subdir.path} is not an existing regular file: {resolved}"
