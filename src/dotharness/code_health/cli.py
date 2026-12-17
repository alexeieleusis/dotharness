"""Typer app for the ``code_health`` console script.

``code_health`` has no AI backend and builds no prompts, so the ``target_language`` setting does not affect it.
Once it gains an AI backend it must read the top-level ``target_language`` key (default ``en``) and pass it to
``ai_backend.launch``.
"""

import asyncio
from pathlib import Path
from typing import Annotated

import typer

from dotharness.cli_common import fail
from dotharness.code_health import report, scoring
from dotharness.code_health.churn import load_commits
from dotharness.code_health.providers import REACT_HOOKS_PROVIDER, get_provider
from dotharness.code_health.units import REACT_COMPONENT_STRATEGY, get_strategy
from dotharness.git_utils import GitError
from dotharness.subprocess_runner import run

app = typer.Typer(
    name="code_health",
    help="Code health reports: refactor hotspots from structural smells and git churn.",
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode=None,
)
cli = app  # alias kept for dotharness.cli


@app.callback()
def main() -> None:
    """Code health reports: refactor hotspots from structural smells and git churn."""


async def _git_user_email(cwd: Path) -> str:
    result = await run(["git", "-C", str(cwd), "config", "user.email"], timeout=30.0)
    return result.stdout.strip() if result.returncode == 0 else ""


def _check_root(root: str, cwd: Path) -> None:
    """Fail unless ``root`` is an existing directory inside ``cwd``."""
    resolved = (cwd / root).resolve()
    if not resolved.is_dir():
        fail(f"root directory not found: {root}")
    if not resolved.is_relative_to(cwd.resolve()):
        fail(f"root must be inside the current directory: {root}")


@app.command()
def hotspots(
    root: Annotated[str, typer.Option(help="Directory to scan, relative to the current directory.")] = "src",
    since: Annotated[str, typer.Option(help="Git --since value for churn.")] = "12 months ago",
    top: Annotated[int, typer.Option(help="Number of units to list.")] = 25,
    min_commits: Annotated[int, typer.Option(help="Own commits that always qualify a unit.")] = 2,
    ownership: Annotated[float, typer.Option(help="Own-commit ratio that qualifies a unit.")] = 0.25,
    all_authors: Annotated[bool, typer.Option("--all", help="Rank everyone's units, not just yours.")] = False,
    author: Annotated[str | None, typer.Option(help="Author email (default: git config user.email).")] = None,
    json_path: Annotated[
        Path | None, typer.Option("--json", help="Write the ranked list as JSON to this path.")
    ] = None,
    unit_strategy: Annotated[str, typer.Option(help="Unit strategy name.")] = REACT_COMPONENT_STRATEGY,
    smells: Annotated[str, typer.Option(help="Comma-separated smell provider names.")] = REACT_HOOKS_PROVIDER,
) -> None:
    """Rank units by structural smells weighted by git churn."""
    cwd = Path.cwd()
    try:
        strategy = get_strategy(unit_strategy)
        providers = [get_provider(n.strip()) for n in smells.split(",") if n.strip()]
    except ValueError as exc:
        fail(str(exc))
    _check_root(root, cwd)
    try:
        email = author if author is not None else asyncio.run(_git_user_email(cwd))
        commits = asyncio.run(load_commits(root, since, cwd=cwd))
    except GitError as exc:
        fail(str(exc))
    if not all_authors and not email:
        fail("cannot determine author: git user.email is not set; use --author EMAIL or --all")

    typer.echo(report.header_line(root, since, None if all_authors else email))
    ranked = scoring.compute_hotspots(
        root,
        cwd=cwd,
        strategy=strategy,
        providers=providers,
        commits=commits,
        author=email,
        top=top,
        min_commits=min_commits,
        ownership=ownership,
        everyone=all_authors,
    )
    if json_path is not None:
        # Always write, even when empty, so consumers never read a stale file from an earlier run.
        try:
            json_path.write_text(report.to_json(ranked) + "\n", encoding="utf-8")
        except OSError as exc:
            fail(f"cannot write {json_path}: {exc}")
    if not ranked:
        typer.echo(report.NO_CANDIDATES)
    else:
        typer.echo("")
        for line in report.console_lines(ranked):
            typer.echo(line)
    if json_path is not None:
        typer.echo(f"\nFull results written to {json_path}")
