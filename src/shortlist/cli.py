"""Command-line entry point: `shortlist <command>`."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from shortlist import doctor as doctor_checks
from shortlist.config import Config, ConfigError, load_config
from shortlist.llm import ClaudeCLIBackend
from shortlist.toolbox.check import check_toolbox
from shortlist.toolbox.claims import build_claims
from shortlist.toolbox.loader import Toolbox, load_toolbox
from shortlist.toolbox.scaffold import init_project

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


toolbox_app = typer.Typer(help="Manage the toolbox: your CV knowledge base.", no_args_is_help=True)
app.add_typer(toolbox_app, name="toolbox")

ToolboxOption = Annotated[Path | None, typer.Option("--path", help="Toolbox folder (default: from shortlist.toml).")]


def _config() -> Config:
    try:
        return load_config()
    except ConfigError as e:
        console.print(f"[red]Config error:[/red] {e}")
        raise typer.Exit(code=2) from e


def _load(path: Path | None) -> Toolbox:
    return load_toolbox(path or _config().toolbox_path)


@app.command()
def init() -> None:
    """Create shortlist.toml and a starter toolbox (never overwrites existing files)."""
    config = _config()
    for path, created in init_project(config.root, config.toolbox_path):
        shown = path.relative_to(config.root) if path.is_relative_to(config.root) else path
        status = "[green]created[/green]" if created else "[dim]exists [/dim]"
        console.print(f"{status}  {shown}")
    console.print(
        "\nNext: replace the example files with your own (keep one file per job, project and degree), "
        "set `status: reviewed`, then run [bold]shortlist toolbox check[/bold]."
    )


@toolbox_app.command("check")
def toolbox_check(path: ToolboxOption = None) -> None:
    """Validate the toolbox and list drafts, missing metrics and broken references."""
    toolbox = _load(path)
    issues = check_toolbox(toolbox)
    styles = {"error": "red", "warning": "yellow", "info": "cyan"}
    if issues:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("")
        table.add_column("file", overflow="fold")
        table.add_column("issue", overflow="fold")
        for issue in issues:
            style = styles[issue.severity]
            table.add_row(f"[{style}]{issue.severity}[/{style}]", issue.file, issue.message)
        console.print(table)

    files = list(toolbox.files())
    drafts = sum(f.is_draft for f in files)
    claims = build_claims(toolbox)
    counts = {s: sum(i.severity == s for i in issues) for s in styles}
    console.print(
        f"\n{len(files)} files ({drafts} draft), {len(claims)} usable claims. "
        f"[red]{counts['error']} errors[/red], [yellow]{counts['warning']} warnings[/yellow], "
        f"[cyan]{counts['info']} info[/cyan]."
    )
    if counts["error"]:
        raise typer.Exit(code=1)


@toolbox_app.command("claims")
def toolbox_claims(
    path: ToolboxOption = None,
    include_drafts: Annotated[bool, typer.Option(help="Also list claims from draft files.")] = False,
    source: Annotated[str | None, typer.Option(help="Only claims from this file, e.g. projects/foo.")] = None,
) -> None:
    """List the claims (facts) the generator is allowed to use, with their IDs."""
    claims = build_claims(_load(path), include_drafts=include_drafts)
    if source:
        claims = [c for c in claims if c.source == source.removesuffix(".md")]
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("id", no_wrap=True)
    table.add_column("kind")
    table.add_column("text", overflow="fold")
    for claim in claims:
        table.add_row(claim.id, claim.kind, claim.text)
    console.print(table)
    console.print(f"\n{len(claims)} claims.")
