"""Command-line entry point: `shortlist <command>`."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from shortlist import doctor as doctor_checks
from shortlist.llm import ClaudeCLIBackend

app = typer.Typer(help="Tailored CVs and cover letters, screened by an independent judge.", no_args_is_help=True)
console = Console()


@app.callback()
def main() -> None:
    """Shortlist CLI."""


@app.command()
def doctor(
    model: Annotated[str, typer.Option(help="Model alias used for the LLM checks.")] = "sonnet",
    keep_pdf: Annotated[
        Path | None, typer.Option(help="Write the sample PDF to this folder instead of a temp dir.")
    ] = None,
) -> None:
    """Check that claude -p, judge isolation, and PDF rendering all work."""
    with console.status("Running checks (the LLM checks take a few seconds each)…"):
        results = doctor_checks.run_all(ClaudeCLIBackend(), model, keep_pdf)
    for check in results:
        mark = "[green]✓[/green]" if check.ok else "[red]✗[/red]"
        console.print(f"{mark} [bold]{check.name}[/bold]: {check.detail}")
    if not all(check.ok for check in results):
        raise typer.Exit(code=1)
