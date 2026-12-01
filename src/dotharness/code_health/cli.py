"""Typer app for the ``code_health`` console script."""

import typer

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
