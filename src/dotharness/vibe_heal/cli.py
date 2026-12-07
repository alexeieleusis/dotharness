"""Command-line interface for vibe_heal."""

import asyncio
import json
import logging
import sys
from importlib.metadata import version as _package_version
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.logging import RichHandler
from rich.markup import escape as rich_escape

from dotharness.backends import BackendName
from dotharness.code_host import CodeHost, CodeHostError, HostSelection, NoChangeRequestError, create_code_host
from dotharness.code_host import ConfigurationError as CodeHostConfigurationError
from dotharness.vibe_heal.ai_tools.base import AITool, display_name, no_tool_found_message, normalize_tool_name
from dotharness.vibe_heal.ai_tools.factory import AIToolFactory
from dotharness.vibe_heal.cleanup.orchestrator import CleanupOrchestrator
from dotharness.vibe_heal.cleanup_pr.orchestrator import (
    CleanupPrOrchestrator,
)
from dotharness.vibe_heal.cli_convert import default_output_path, validate_oxlint_report
from dotharness.vibe_heal.cli_presentation import (
    display_baseline_results as _display_baseline_results,
)
from dotharness.vibe_heal.cli_presentation import (
    display_branch_operation_header as _display_branch_operation_header,
)
from dotharness.vibe_heal.cli_presentation import (
    display_cleanup_pr_results as _display_cleanup_pr_results,
)
from dotharness.vibe_heal.cli_presentation import (
    display_cleanup_results as _display_cleanup_results,
)
from dotharness.vibe_heal.cli_presentation import (
    display_dedupe_branch_results as _display_dedupe_branch_results,
)
from dotharness.vibe_heal.cli_presentation import (
    display_review_results as _display_review_results,
)
from dotharness.vibe_heal.cli_presentation import (
    display_stale_projects as _display_stale_projects,
)
from dotharness.vibe_heal.config import CodeHostSettings, ConfigurationError, VibeHealConfig
from dotharness.vibe_heal.converters.oxlint import convert_oxlint_to_eslint
from dotharness.vibe_heal.deduplication.orchestrator import (
    DedupeBranchOrchestrator,
    DeduplicationOrchestrator,
)
from dotharness.vibe_heal.git.base_branch import BaseResolution, resolve_default_base
from dotharness.vibe_heal.git.branch_analyzer import BranchAnalyzer
from dotharness.vibe_heal.orchestrator import VibeHealOrchestrator
from dotharness.vibe_heal.output import bold, console, cyan, dim, error, info, success, warn
from dotharness.vibe_heal.review import ReviewOrchestrator
from dotharness.vibe_heal.review.orchestrator import (
    post_report,
    resolve_change_request_number,
)
from dotharness.vibe_heal.review.render import build_review
from dotharness.vibe_heal.review.reporter import default_report_dir
from dotharness.vibe_heal.sonarqube.client import SonarQubeClient
from dotharness.vibe_heal.sonarqube.project_manager import ProjectManager

app = typer.Typer(
    name="vibe_heal",
    help="AI-powered SonarQube issue remediation tool\n\nGitHub: https://github.com/alexeieleusis/dotharness",
    add_completion=False,
)

# Help text constants
VERBOSE_OUTPUT_HELP = "Verbose output"
DRY_RUN_HELP = "Preview fixes without committing"
ENV_FILE_HELP = "Path to custom environment file (default: .env.vibeheal or .env)"
AI_TOOL_OVERRIDE_HELP = "AI tool to use (overrides config); 'claude-code' is accepted as an alias of 'claude'"
FILE_PATTERN_HELP = "File patterns to filter (e.g., '*.py', 'src/**/*.ts')"
BASE_BRANCH_HELP = (
    "Base branch to compare against. If omitted: DOTHARNESS_BASE_BRANCH, then the repository's "
    "default branch on the code host, then origin/main."
)


def _parse_ai_tool_option(value: str | None) -> BackendName | None:
    """Typer callback: resolve ``--ai-tool`` to a registered backend name, accepting aliases such as ``claude-code``."""
    if value is None:
        return None
    try:
        return normalize_tool_name(value)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e


# Shared option type aliases (avoid duplicating option declarations across commands)
FilePatternsOption = Annotated[
    list[str] | None,
    typer.Option("--pattern", "-p", help=FILE_PATTERN_HELP),
]
AIToolOption = Annotated[
    str | None,
    typer.Option("--ai-tool", help=AI_TOOL_OVERRIDE_HELP, callback=_parse_ai_tool_option),
]
EnvFileOption = Annotated[
    str | None,
    typer.Option("--env-file", help=ENV_FILE_HELP),
]
VerboseOption = Annotated[
    bool,
    typer.Option("--verbose", "-v", help=VERBOSE_OUTPUT_HELP),
]


def _start_code_host(config: CodeHostSettings) -> CodeHost:
    """Create the code host from the settings. Runs after the config load and before the first host call."""
    return create_code_host(
        HostSelection(
            setting="DOTHARNESS_CODE_HOST",
            name=config.code_host or None,
            options=config.code_host_options,
            token_cmd=None,
            disclaimer=config.disclaimer,
        )
    )


def _resolve_cleanup_base(config: VibeHealConfig, base_branch: str | None) -> str:
    """Resolve the base ref once for a cleanup-family command.

    An explicit flag wins and is returned unchanged. Otherwise the shared resolver applies the setting, then
    the host default branch, then origin/main. When the host default branch cannot be read a warning names the
    guessed base, because the fallback may differ from the repository's real default branch.
    """
    if base_branch is not None:
        return base_branch

    async def _resolve() -> BaseResolution:
        code_host: CodeHost | None
        try:
            code_host = _start_code_host(config)
        except CodeHostError:
            code_host = None
        return await resolve_default_base(config, code_host, BranchAnalyzer(Path.cwd()))

    resolution = asyncio.run(_resolve())
    if resolution.host_read_failed:
        warn(
            f"Could not determine the default branch from the code host; falling back to {resolution.ref}. "
            "Pass --base-branch or set DOTHARNESS_BASE_BRANCH if that is not your default branch."
        )
    return resolution.ref


def _exit_configuration_error(exc: Exception) -> NoReturn:
    """Report a configuration failure and exit with status 1."""
    error(f"Configuration error: {exc}")
    sys.exit(1)


def _exit_unexpected_error(exc: Exception, verbose: bool) -> NoReturn:
    """Report an unexpected failure (with traceback when verbose) and exit with status 1."""
    error(f"Error: {exc}")
    if verbose:
        console.print_exception()
    sys.exit(1)


def setup_logging(verbose: bool) -> None:
    """Setup logging configuration.

    Args:
        verbose: If True, enable debug logging
    """
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(message)s",
        handlers=[RichHandler(console=console, rich_tracebacks=True)],
    )

    # Suppress httpx logs unless in verbose mode
    # These INFO-level HTTP request logs break the progress display
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)


def initialize_ai_tool(config: VibeHealConfig) -> AITool:
    """Initialize and validate AI tool.

    Args:
        config: Configuration object with optional ai_tool setting

    Returns:
        Initialized AI tool instance

    Raises:
        SystemExit: If no AI tool is found or tool is not available
    """
    # Determine which AI tool to use
    if config.ai_tool:
        tool_type = config.ai_tool
        info(f"Using configured AI tool: {display_name(tool_type)}")
    else:
        detected_tool = AIToolFactory.detect_available()
        if not detected_tool:
            error(no_tool_found_message())
            sys.exit(1)
        tool_type = detected_tool
        info(f"Auto-detected AI tool: {display_name(tool_type)}")

    # Create AI tool instance
    ai_tool_instance = AIToolFactory.create(tool_type, config)

    # Validate AI tool is available
    if not ai_tool_instance.is_available():
        error(f"{display_name(tool_type)} is not available")
        sys.exit(1)

    return ai_tool_instance


@app.command()
def fix(
    file_path: str = typer.Argument(..., help="Path to file to fix"),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=DRY_RUN_HELP,
    ),
    max_issues: int | None = typer.Option(
        None,
        "--max-issues",
        "-n",
        help="Maximum number of issues to fix",
    ),
    min_severity: str | None = typer.Option(
        None,
        "--min-severity",
        help="Minimum severity (BLOCKER, CRITICAL, MAJOR, MINOR, INFO)",
    ),
    ai_tool: Annotated[
        str | None,
        typer.Option(
            "--ai-tool",
            help=AI_TOOL_OVERRIDE_HELP,
            callback=_parse_ai_tool_option,
        ),
    ] = None,
    env_file: str | None = typer.Option(
        None,
        "--env-file",
        help=ENV_FILE_HELP,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help=VERBOSE_OUTPUT_HELP,
    ),
) -> None:
    """Fix SonarQube issues in a file."""
    setup_logging(verbose)

    try:
        # Load configuration
        config = VibeHealConfig(env_file=env_file)

        # Override AI tool if specified
        if ai_tool:
            config.ai_tool = BackendName(ai_tool)

        # Initialize AI tool
        ai_tool_instance = initialize_ai_tool(config)

        # Create orchestrator
        orchestrator = VibeHealOrchestrator(config, ai_tool_instance)

        # Run fix
        summary = asyncio.run(
            orchestrator.fix_file(
                file_path=file_path,
                dry_run=dry_run,
                max_issues=max_issues,
                min_severity=min_severity,
            )
        )

        # Exit with error if there were failures
        if summary.has_failures:
            sys.exit(1)

    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except Exception as e:
        _exit_unexpected_error(e, verbose)


@app.command()
def dedupe(
    file_path: str = typer.Argument(..., help="Path to file to deduplicate"),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=DRY_RUN_HELP,
    ),
    max_duplications: int | None = typer.Option(
        None,
        "--max-duplications",
        "-n",
        help="Maximum number of duplication groups to fix",
    ),
    ai_tool: Annotated[
        str | None,
        typer.Option(
            "--ai-tool",
            help=AI_TOOL_OVERRIDE_HELP,
            callback=_parse_ai_tool_option,
        ),
    ] = None,
    env_file: str | None = typer.Option(
        None,
        "--env-file",
        help=ENV_FILE_HELP,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help=VERBOSE_OUTPUT_HELP,
    ),
) -> None:
    """Remove code duplications in a file."""
    setup_logging(verbose)

    try:
        # Load configuration
        config = VibeHealConfig(env_file=env_file)

        # Override AI tool if specified
        if ai_tool:
            config.ai_tool = BackendName(ai_tool)

        # Initialize AI tool
        ai_tool_instance = initialize_ai_tool(config)

        # Create orchestrator
        orchestrator = DeduplicationOrchestrator(
            config=config,
            ai_tool=ai_tool_instance,
        )

        # Run deduplication
        summary = asyncio.run(
            orchestrator.dedupe_file(
                file_path=file_path,
                dry_run=dry_run,
                max_duplications=max_duplications,
            )
        )

        # Exit with error if there were failures
        if summary.has_failures:
            sys.exit(1)

    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except Exception as e:
        _exit_unexpected_error(e, verbose)


async def _run_cleanup(
    config: VibeHealConfig,
    ai_tool_instance: AITool,
    base_branch: str,
    max_iterations: int,
    file_patterns: list[str] | None,
    verbose: bool,
) -> None:
    """Run branch cleanup workflow.

    Args:
        config: Configuration object
        ai_tool_instance: AI tool instance to use for fixing
        base_branch: Base branch to compare against
        max_iterations: Maximum fix iterations per file
        file_patterns: Optional file patterns to filter
        verbose: Enable verbose output
    """
    async with SonarQubeClient(config) as client:
        orchestrator = CleanupOrchestrator(config, client, ai_tool_instance)

        result = await orchestrator.cleanup_branch(
            base_branch=base_branch,
            max_iterations=max_iterations,
            file_patterns=file_patterns,
            verbose=verbose,
        )

        _display_cleanup_results(result)
        if not result.success:
            sys.exit(1)


@app.command()
def cleanup(
    base_branch: str | None = typer.Option(
        None,
        "--base-branch",
        "-b",
        help=BASE_BRANCH_HELP,
    ),
    max_iterations: int = typer.Option(
        10,
        "--max-iterations",
        "-i",
        help="Maximum fix iterations per file",
    ),
    file_patterns: FilePatternsOption = None,
    ai_tool: AIToolOption = None,
    env_file: EnvFileOption = None,
    verbose: VerboseOption = False,
) -> None:
    """Clean up all modified files in current branch.

    Creates a temporary SonarQube project, analyzes all modified files,
    and fixes issues iteratively until the branch is clean.
    """
    setup_logging(verbose)

    try:
        # Load configuration
        config = VibeHealConfig(env_file=env_file)

        # Override AI tool if specified
        if ai_tool:
            config.ai_tool = BackendName(ai_tool)

        resolved_base = _resolve_cleanup_base(config, base_branch)

        # Display what we're doing
        _display_branch_operation_header(
            operation_name="Branch Cleanup",
            base_branch=resolved_base,
            max_iterations=max_iterations,
            file_patterns=file_patterns,
        )

        # Initialize AI tool
        ai_tool_instance = initialize_ai_tool(config)

        # Run cleanup
        asyncio.run(
            _run_cleanup(
                config=config,
                ai_tool_instance=ai_tool_instance,
                base_branch=resolved_base,
                max_iterations=max_iterations,
                file_patterns=file_patterns,
                verbose=verbose,
            )
        )

    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except Exception as e:
        _exit_unexpected_error(e, verbose)


async def _run_cleanup_pr(
    config: VibeHealConfig,
    ai_tool_instance: AITool,
    base_branch: str,
    max_iterations: int,
    file_patterns: list[str] | None,
    min_severity: str | None,
    include_main_duplications: bool,
    dry_run: bool,
    verbose: bool,
) -> None:
    """Run PR-scoped branch cleanup workflow.

    Args:
        config: Configuration object
        ai_tool_instance: AI tool instance to use for fixing
        base_branch: Base branch to compare against
        max_iterations: Maximum analyze/fix rounds for the whole branch
        file_patterns: Optional file patterns to filter
        min_severity: Optional minimum issue severity
        include_main_duplications: Also handle duplications from main (runs a baseline scan)
        dry_run: Preview without AI calls or commits
        verbose: Enable verbose output
    """
    async with SonarQubeClient(config) as client:
        orchestrator = CleanupPrOrchestrator(config, client, ai_tool_instance)

        result = await orchestrator.cleanup_pr(
            base_branch=base_branch,
            max_iterations=max_iterations,
            file_patterns=file_patterns,
            min_severity=min_severity,
            include_main_duplications=include_main_duplications,
            dry_run=dry_run,
            verbose=verbose,
        )

        _display_cleanup_pr_results(result, dry_run=dry_run)
        if not result.success:
            sys.exit(1)


@app.command()
def cleanup_pr(
    base_branch: str | None = typer.Option(
        None,
        "--base-branch",
        "-b",
        help=BASE_BRANCH_HELP,
    ),
    max_iterations: int = typer.Option(
        10,
        "--max-iterations",
        "-i",
        help="Maximum analyze/fix rounds for the whole branch",
    ),
    file_patterns: Annotated[
        list[str] | None,
        typer.Option(
            "--pattern",
            "-p",
            help=FILE_PATTERN_HELP,
        ),
    ] = None,
    min_severity: str | None = typer.Option(
        None,
        "--min-severity",
        help="Minimum severity (BLOCKER, CRITICAL, MAJOR, MINOR, INFO)",
    ),
    include_main_duplications: bool = typer.Option(
        False,
        "--include-main-duplications",
        help=(
            "Also fix duplications that existed in the base branch and were modified or removed by "
            "this branch. Runs a baseline scan of the base branch that overwrites the real project's "
            "SonarQube analysis (even with --dry-run)."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=DRY_RUN_HELP,
    ),
    ai_tool: Annotated[
        str | None,
        typer.Option(
            "--ai-tool",
            help=AI_TOOL_OVERRIDE_HELP,
            callback=_parse_ai_tool_option,
        ),
    ] = None,
    env_file: str | None = typer.Option(
        None,
        "--env-file",
        help=ENV_FILE_HELP,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help=VERBOSE_OUTPUT_HELP,
    ),
) -> None:
    """Clean up issues and duplications introduced by the current branch (PR scope).

    Creates a temporary SonarQube project, analyzes the branch, and fixes only
    findings on lines changed relative to the base branch.
    """
    setup_logging(verbose)

    try:
        config = VibeHealConfig(env_file=env_file)

        if ai_tool:
            config.ai_tool = BackendName(ai_tool)

        resolved_base = _resolve_cleanup_base(config, base_branch)

        _display_branch_operation_header(
            operation_name="Branch Cleanup (PR scope)",
            base_branch=resolved_base,
            max_iterations=max_iterations,
            file_patterns=file_patterns,
            iterations_label="Max analysis rounds (whole branch)",
        )

        ai_tool_instance = initialize_ai_tool(config)

        asyncio.run(
            _run_cleanup_pr(
                config=config,
                ai_tool_instance=ai_tool_instance,
                base_branch=resolved_base,
                max_iterations=max_iterations,
                file_patterns=file_patterns,
                min_severity=min_severity,
                include_main_duplications=include_main_duplications,
                dry_run=dry_run,
                verbose=verbose,
            )
        )

    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except Exception as e:
        _exit_unexpected_error(e, verbose)


async def _run_dedupe_branch(
    config: VibeHealConfig,
    ai_tool_instance: AITool,
    base_branch: str,
    max_iterations: int,
    file_patterns: list[str] | None,
    verbose: bool,
) -> None:
    """Run branch deduplication workflow.

    Args:
        config: Configuration object
        ai_tool_instance: AI tool instance to use for fixing
        base_branch: Base branch to compare against
        max_iterations: Maximum dedup iterations per file
        file_patterns: Optional file patterns to filter
        verbose: Enable verbose output
    """
    async with SonarQubeClient(config) as client:
        orchestrator = DedupeBranchOrchestrator(config, client, ai_tool_instance)

        result = await orchestrator.dedupe_branch(
            base_branch=base_branch,
            max_iterations=max_iterations,
            file_patterns=file_patterns,
            verbose=verbose,
        )

        _display_dedupe_branch_results(result)
        if not result.success:
            sys.exit(1)


@app.command()
def dedupe_branch(
    base_branch: str | None = typer.Option(
        None,
        "--base-branch",
        "-b",
        help=BASE_BRANCH_HELP,
    ),
    max_iterations: int = typer.Option(
        10,
        "--max-iterations",
        "-i",
        help="Maximum dedup iterations per file",
    ),
    file_patterns: FilePatternsOption = None,
    ai_tool: AIToolOption = None,
    env_file: EnvFileOption = None,
    verbose: VerboseOption = False,
) -> None:
    """Remove code duplications from all modified files in current branch.

    Creates a temporary SonarQube project, analyzes all modified files,
    and removes duplications iteratively until the branch is clean.
    """
    setup_logging(verbose)

    try:
        # Load configuration
        config = VibeHealConfig(env_file=env_file)

        # Override AI tool if specified
        if ai_tool:
            config.ai_tool = BackendName(ai_tool)

        resolved_base = _resolve_cleanup_base(config, base_branch)

        # Display what we're doing
        _display_branch_operation_header(
            operation_name="Branch Deduplication",
            base_branch=resolved_base,
            max_iterations=max_iterations,
            file_patterns=file_patterns,
        )

        # Initialize AI tool
        ai_tool_instance = initialize_ai_tool(config)

        # Run deduplication
        asyncio.run(
            _run_dedupe_branch(
                config=config,
                ai_tool_instance=ai_tool_instance,
                base_branch=resolved_base,
                max_iterations=max_iterations,
                file_patterns=file_patterns,
                verbose=verbose,
            )
        )

    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except Exception as e:
        _exit_unexpected_error(e, verbose)


async def _run_prune_projects(
    config: VibeHealConfig,
    older_than: int,
    dry_run: bool,
    yes: bool,
) -> None:
    """Run the prune-projects workflow.

    Args:
        config: Configuration object
        older_than: Minimum age in minutes before a zero-analysis temp project is considered stale
        dry_run: List stale projects without deleting them
        yes: Skip the confirmation prompt before deleting
    """
    async with SonarQubeClient(config) as client:
        project_manager = ProjectManager(client)
        stale_projects = await project_manager.find_stale_projects(
            base_key=config.sonarqube_project_key,
            older_than_minutes=older_than,
        )

        if not stale_projects:
            success("No stale projects found.")
            return

        _display_stale_projects(stale_projects)

        if dry_run:
            dim("\n[dry-run] No projects deleted.")
            return

        if not yes and not typer.confirm(f"\nDelete {len(stale_projects)} project(s)?"):
            warn("Aborted. No projects deleted.")
            return

        result = await project_manager.prune_stale_projects(stale_projects)

        bold(f"\nPruned {result.deleted_count}/{result.total_count} project(s).")
        if result.failed_count:
            sys.exit(1)


@app.command()
def prune_projects(
    older_than: int = typer.Option(
        60,
        "--older-than",
        min=1,
        help="Minimum age in minutes before a zero-analysis temp project is considered stale",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="List stale projects without deleting them",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip confirmation prompt",
    ),
    env_file: str | None = typer.Option(
        None,
        "--env-file",
        help=ENV_FILE_HELP,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help=VERBOSE_OUTPUT_HELP,
    ),
) -> None:
    """Delete stale vibe_heal temp SonarQube projects that never completed an analysis.

    Finds temp projects (created by review/cleanup/dedupe-branch) matching the
    configured project key that have zero finished analyses and are older than
    --older-than minutes, then deletes them after confirmation.
    """
    setup_logging(verbose)

    try:
        config = VibeHealConfig(env_file=env_file)

        asyncio.run(
            _run_prune_projects(
                config=config,
                older_than=older_than,
                dry_run=dry_run,
                yes=yes,
            )
        )
    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except Exception as e:
        _exit_unexpected_error(e, verbose)


async def _run_review(
    config: VibeHealConfig,
    base_branch: str | None,
    file_patterns: list[str] | None,
    report_file: Path | None,
    verbose: bool,
    code_host: CodeHost,
    coverage: bool = False,
) -> None:
    """Run review analysis workflow.

    Args:
        config: Configuration object.
        base_branch: Base branch to compare against. None auto-detects via the PR's actual base branch.
        file_patterns: Optional file patterns to filter.
        report_file: Optional path override for the report; None uses the default.
        verbose: Enable verbose output.
        code_host: The code host created at startup.
        coverage: When True, fetch and display line coverage for changed lines.
    """
    async with SonarQubeClient(config) as client:
        orchestrator = ReviewOrchestrator(config, client, code_host=code_host)
        result = await orchestrator.run_analysis(
            base_branch=base_branch,
            file_patterns=file_patterns,
            report_file=report_file,
            verbose=verbose,
            coverage=coverage,
        )
        _display_review_results(result)
        if not result.success:
            if result.error_message:
                error(result.error_message or "")
            sys.exit(1)


async def _run_review_post(
    report_file: Path,
    pr_number: int | None,
    verbose: bool,
    code_host: CodeHost,
    dry_run: bool = False,
) -> None:
    """Run review post workflow (no SonarQube config needed).

    Loads a previously saved report and posts it to the pull request through the code host.

    Args:
        report_file: Path to the saved review.json file.
        pr_number: Optional explicit PR number.
        verbose: Enable verbose output.
        code_host: The code host created at startup.
        dry_run: Preview what would be posted without making host API calls.
    """
    from dotharness.vibe_heal.review.reporter import load_report_from_path

    report = load_report_from_path(report_file)
    if verbose:
        dim(f"  Report: branch={report.branch}, {report.total_issues} issue(s), {len(report.files)} file(s)")

    pr = await resolve_change_request_number(code_host, pr_number, verbose)

    if dry_run:
        body, comments = build_review(report, code_host.declaration.limits.max_inline_comments_per_review)
        warn(f"[dry-run] Would post {len(comments)} inline comment(s) to PR #{pr}:")
        dim(f"Review body: {body}")
        for comment in comments:
            dim(f"\n  {comment.anchor.path}:{comment.anchor.line}")
            console.print(comment.body)
        return

    await post_report(code_host, report, pr)


def _start_code_host_for_post(env_file: str | None) -> CodeHost:
    """Create the code host for --post, which needs no SonarQube settings."""
    return _start_code_host(CodeHostSettings(env_file=env_file))


def _review_post_mode(
    report_file: Path | None,
    pr_number: int | None,
    env_file: str | None,
    verbose: bool,
    dry_run: bool = False,
) -> None:
    """Handle the --post branch of the review command.

    Loads a previously saved report and posts it to the pull request through the code host.
    SonarQube config is only required to determine the default report path;
    pass ``--report-file`` to skip the config lookup entirely.

    Args:
        report_file: Path to the saved report. If None, derive from config.
        pr_number: Explicit PR number (None = auto-detect).
        env_file: Optional path to a custom env file (for config loading).
        verbose: Enable verbose output.
        dry_run: Preview what would be posted without making host API calls.
    """
    try:
        code_host = _start_code_host_for_post(env_file)
        if report_file is None:
            branch = BranchAnalyzer(Path.cwd()).get_current_branch()
            try:
                _cfg = VibeHealConfig(env_file=env_file)
                report_file = default_report_dir(_cfg.sonarqube_project_key, branch) / "review.json"
            except Exception:
                error(
                    "Cannot determine default report path: no SonarQube config found. "
                    "Pass --report-file to specify the report location."
                )
                sys.exit(1)

        asyncio.run(
            _run_review_post(
                report_file=report_file,
                pr_number=pr_number,
                verbose=verbose,
                code_host=code_host,
                dry_run=dry_run,
            )
        )
    except NoChangeRequestError as e:
        warn(str(e))
        console.print("[dim]Report saved; use --post later when a PR is available.[/dim]")
    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except FileNotFoundError as e:
        error(str(e))
        sys.exit(1)
    except Exception as e:
        _exit_unexpected_error(e, verbose)


async def _run_baseline(config: VibeHealConfig, code_host: CodeHost) -> None:
    """Run the baseline scan workflow.

    Args:
        config: Configuration object.
        code_host: The code host created at startup.
    """
    async with SonarQubeClient(config) as client:
        orchestrator = ReviewOrchestrator(config, client, code_host=code_host)
        result = await orchestrator.run_baseline_scan()
        _display_baseline_results(result)
        if not result.success:
            sys.exit(1)


def _review_baseline_mode(env_file: str | None, verbose: bool) -> None:
    """Handle the --baseline branch of the review command.

    Args:
        env_file: Optional path to a custom env file (for config loading).
        verbose: Enable verbose output.
    """
    try:
        config = VibeHealConfig(env_file=env_file)
        code_host = _start_code_host(config)
        asyncio.run(_run_baseline(config=config, code_host=code_host))
    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except Exception as e:
        _exit_unexpected_error(e, verbose)


@app.command()
def review(
    post: bool = typer.Option(
        False,
        "--post",
        help="Post saved report to the pull request through the code host",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview what would be posted to the code host without making API calls (only applies with --post)",
    ),
    pr_number: int | None = typer.Option(
        None,
        "--pr",
        help="Pull request number (override auto-detection)",
    ),
    base_branch: str | None = typer.Option(
        None,
        "--base-branch",
        "-b",
        help=(
            "Base branch to compare against. If omitted, auto-detects the "
            "current PR's actual base branch, then uses DOTHARNESS_BASE_BRANCH, then the "
            "repository's default branch on the code host, then origin/main."
        ),
    ),
    file_patterns: Annotated[
        list[str] | None,
        typer.Option(
            "--pattern",
            "-p",
            help=FILE_PATTERN_HELP,
        ),
    ] = None,
    report_file: Annotated[
        Path | None,
        typer.Option(
            "--report-file",
            help="Override report output path",
        ),
    ] = None,
    env_file: str | None = typer.Option(
        None,
        "--env-file",
        help=ENV_FILE_HELP,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help=VERBOSE_OUTPUT_HELP,
    ),
    coverage: bool = typer.Option(False, "--coverage", help="Report test coverage for changed lines."),
    baseline: bool = typer.Option(
        False,
        "--baseline",
        help="Run a full SonarQube scan against the real project to refresh its baseline (no diff, no report).",
    ),
) -> None:
    """Analyze SonarQube issues on changed lines.

    Creates a temporary SonarQube project, analyzes modified files,
    and reports issues found on changed lines only.
    """
    setup_logging(verbose)

    if post:
        _review_post_mode(
            report_file=report_file, pr_number=pr_number, env_file=env_file, verbose=verbose, dry_run=dry_run
        )
        return

    if baseline:
        _review_baseline_mode(env_file=env_file, verbose=verbose)
        return

    try:
        config = VibeHealConfig(env_file=env_file)
        code_host = _start_code_host(config)

        asyncio.run(
            _run_review(
                config=config,
                code_host=code_host,
                base_branch=base_branch,
                file_patterns=file_patterns,
                report_file=report_file,
                verbose=verbose,
                coverage=coverage,
            )
        )

    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except FileNotFoundError as e:
        error(str(e))
        sys.exit(1)
    except NoChangeRequestError as e:
        warn(str(e))
        console.print("[dim]Report saved; use --post later when a PR is available.[/dim]")
    except Exception as e:
        _exit_unexpected_error(e, verbose)


@app.command()
def config(
    env_file: str | None = typer.Option(
        None,
        "--env-file",
        help=ENV_FILE_HELP,
    ),
) -> None:
    """Show current configuration."""
    try:
        cfg = VibeHealConfig(env_file=env_file)
        console.print("[bold]Current Configuration:[/bold]\n")
        console.print(f"  SonarQube URL: {cfg.sonarqube_url}")
        console.print(f"  Project Key: {cfg.sonarqube_project_key}")
        console.print(f"  Auth Method: {'Token' if cfg.use_token_auth else 'Basic'}")
        if cfg.ai_tool:
            console.print(f"  AI Tool: {display_name(cfg.ai_tool)}")
        else:
            console.print("  AI Tool: Auto-detect")
        console.print("\n[bold]Context Enrichment:[/bold]")
        console.print(f"  Code Context Lines: {cfg.code_context_lines}")
        console.print(f"  Include Rule Description: {cfg.include_rule_description}")
    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)


@app.command()
def version() -> None:
    """Show version information."""
    console.print(f"vibe_heal version {_package_version('dotharness')}")


@app.command()
def debug_issues(
    file_path: str | None = typer.Argument(None, help="Optional file path to check"),
    env_file: str | None = typer.Option(
        None,
        "--env-file",
        help=ENV_FILE_HELP,
    ),
    limit: int = typer.Option(
        10,
        "--limit",
        "-n",
        help="Maximum number of issues to show",
    ),
) -> None:
    """Debug: show raw issues from SonarQube (with or without file filter)."""
    setup_logging(True)  # Always verbose for debug command

    try:
        config = VibeHealConfig(env_file=env_file)

        async def _debug() -> None:
            async with SonarQubeClient(config) as client:
                if file_path:
                    warn(f"Fetching issues for file: {file_path}")
                    console.print()
                    issues = await client.get_issues_for_file(file_path)
                else:
                    console.print("[yellow]Fetching ALL project issues (no file filter)[/yellow]\n")
                    # Fetch all project issues without file filter
                    issues = await client.get_issues(component=None, page_size=limit)

                bold(f"Found {len(issues)} issues\n")

                for idx, issue in enumerate(issues[:limit], 1):
                    cyan(f"Issue {idx}:")
                    console.print(f"  Key: {issue.key}")
                    console.print(f"  Rule: {issue.rule}")
                    console.print(f"  Component: {issue.component}")
                    console.print(f"  Line: {issue.line}")
                    console.print(f"  Status: {issue.status!r}")
                    console.print(f"  Issue Status: {issue.issue_status!r}")
                    console.print(f"  Severity: {issue.severity}")
                    console.print(f"  Message: {issue.message}")
                    console.print(f"  Is Fixable: {issue.is_fixable}")
                    console.print()

        asyncio.run(_debug())

    except (ConfigurationError, CodeHostConfigurationError) as e:
        _exit_configuration_error(e)
    except Exception as e:
        error(f"Error: {e}")
        console.print_exception()
        sys.exit(1)


@app.command()
def convert_report(
    input_file: str = typer.Argument(..., help="Path to the oxlint JSON report"),
    output_file: str | None = typer.Argument(
        None,
        help="Output path (default: <stem>.eslint.json in same directory)",
    ),
) -> None:
    """Convert an oxlint JSON report to ESLint format for SonarQube import."""
    input_path = Path(input_file)

    if not input_path.exists():
        error(f"Error: File not found: {input_file}")
        sys.exit(1)

    try:
        data = json.loads(input_path.read_text())
    except json.JSONDecodeError as e:
        error(f"Error: Invalid JSON in {input_file}: {e}")
        sys.exit(1)
    except OSError as e:
        error(f"Error: Cannot read {input_file}: {e}")
        sys.exit(1)

    validation_error = validate_oxlint_report(data, input_file)
    if validation_error is not None:
        error(validation_error)
        sys.exit(1)

    output_path = default_output_path(input_path, output_file)

    try:
        eslint_data = convert_oxlint_to_eslint(data)
    except KeyError as e:
        error(f"Error: Malformed diagnostic — missing field {e}")
        sys.exit(1)

    try:
        output_path.write_text(json.dumps(eslint_data, indent=2))
    except OSError as e:
        error(f"Error: Cannot write to {output_path}: {e}")
        sys.exit(1)

    n_diagnostics = sum(len(f["messages"]) for f in eslint_data)
    n_files = len(eslint_data)
    console.print(f"Converted {n_diagnostics} diagnostics across {n_files} files → {rich_escape(str(output_path))}")


if __name__ == "__main__":
    app()
