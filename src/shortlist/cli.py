"""Command-line entry point: `shortlist <command>`."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from shortlist import doctor as doctor_checks
from shortlist.applications import application_dir, write_jd, write_json
from shortlist.config import Config, ConfigError, load_config
from shortlist.job.ingest import IngestError, JobText, ingest
from shortlist.job.parse import JobSpec, parse_job
from shortlist.llm import CachedBackend, ClaudeCLIBackend, LLMBackend, LLMError
from shortlist.pipeline.apply import run_apply
from shortlist.pipeline.context import JobContext
from shortlist.pipeline.gate import GateInput, GateResult, run_gate
from shortlist.pipeline.judge import Judgement, judge as run_judge
from shortlist.pipeline.scoring import CV_WEIGHTS, LETTER_WEIGHTS
from shortlist.ats.extract import extract_text, page_count
from shortlist.render.cv import RenderError
from shortlist.toolbox.check import check_toolbox
from shortlist.toolbox.claims import build_claims
from shortlist.toolbox.github import GhClient, GitHubError, RepoSummary, list_repos
from shortlist.toolbox.github_import import ImportResult, import_repos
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


def _backend(config: Config, *, cache: bool = True) -> LLMBackend:
    backend = ClaudeCLIBackend()
    return CachedBackend(backend, config.root / ".shortlist-cache" / "llm") if cache else backend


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


def parse_selection(text: str, repos: list[RepoSummary]) -> list[RepoSummary]:
    """Turn "1,3,5-6" or "eve-lm,Facet" (or a mix) into repos, in list order."""
    by_name = {r.name.lower(): r for r in repos}
    picked: set[int] = set()
    for part in filter(None, (p.strip() for p in text.split(","))):
        if part.lower() in by_name:
            picked.add(repos.index(by_name[part.lower()]))
            continue
        bounds = part.split("-")
        if len(bounds) <= 2 and all(b.strip().isdigit() for b in bounds):
            low, high = int(bounds[0]), int(bounds[-1])
            if 1 <= low <= high <= len(repos):
                picked.update(range(low - 1, high))
                continue
        raise typer.BadParameter(f"{part!r} is neither a repo name nor a number between 1 and {len(repos)}")
    return [repos[i] for i in sorted(picked)]


def _repo_table(repos: list[RepoSummary]) -> Table:
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    for column in ("#", "repo", "★", "pushed", "language", ""):
        table.add_column(column, no_wrap=True)
    table.add_column("description", overflow="ellipsis", no_wrap=True, max_width=60)
    for i, repo in enumerate(repos, 1):
        flags = " ".join(f for f, on in (("fork", repo.is_fork), ("private", repo.is_private)) if on)
        table.add_row(
            str(i), repo.name, str(repo.stars), repo.pushed_at[:10], repo.language or "", flags, repo.description
        )
    return table


@toolbox_app.command("import-github")
def toolbox_import_github(
    repos: Annotated[
        str | None, typer.Option(help="Comma-separated repo names or list numbers. Skips the picker.")
    ] = None,
    limit: Annotated[int, typer.Option(help="How many top-ranked repos the picker preselects.")] = 6,
    owner: Annotated[str | None, typer.Option(help="GitHub user or org (default: the logged-in gh user).")] = None,
    author: Annotated[str | None, typer.Option(help="Whose commits date the project (default: gh user).")] = None,
    model: Annotated[str | None, typer.Option(help="Model alias (default: models.importer).")] = None,
    overwrite: Annotated[bool, typer.Option(help="Redraft existing draft files. Reviewed files are never touched.")] = False,
    dry_run: Annotated[bool, typer.Option(help="Print the drafts instead of writing them.")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Accept the preselection without asking.")] = False,
    cache: Annotated[bool, typer.Option(help="Reuse cached LLM replies for unchanged repos.")] = True,
    path: ToolboxOption = None,
) -> None:
    """Draft projects/<repo>.md files from your GitHub repos, for you to review."""
    config = _config()
    toolbox_path = path or config.toolbox_path
    try:
        gh = GhClient()
        login = gh.login() if not (owner and author) else ""
        owner, author = owner or login, author or login
        with console.status(f"Listing {owner}'s repositories…"):
            candidates = list_repos(gh, owner)
    except GitHubError as e:
        console.print(f"[red]GitHub error:[/red] {e}")
        raise typer.Exit(code=2) from e
    if not candidates:
        console.print(f"No repositories found for {owner}.")
        raise typer.Exit(code=1)

    if repos:
        selected = parse_selection(repos, candidates)
    else:
        console.print(_repo_table(candidates))
        preselected = [i for i, r in enumerate(candidates, 1) if not r.is_fork][:limit]
        default = ",".join(map(str, preselected))
        answer = default if yes else typer.prompt("\nRepos to import (numbers or names, comma-separated)", default=default)
        selected = parse_selection(answer, candidates)
    if not selected:
        console.print("Nothing selected.")
        raise typer.Exit()

    def report(result: ImportResult) -> None:
        styles = {"created": "green", "updated": "green", "preview": "cyan", "skipped": "dim", "failed": "red"}
        shown = result.path.relative_to(toolbox_path) if result.path.is_relative_to(toolbox_path) else result.path
        style = styles[result.action]
        console.print(f"[{style}]{result.action:<8}[/{style}] {shown}  [dim]{result.detail}[/dim]")
        if result.action == "preview":
            console.print(result.markdown, markup=False, highlight=False)

    model = model or config.models.importer
    with console.status(f"Drafting {len(selected)} project(s) with {model} (about 20–60 s each, 3 at a time)…"):
        results = import_repos(
            gh,
            _backend(config, cache=cache),
            selected,
            toolbox_path=toolbox_path,
            author=author,
            model=model,
            overwrite=overwrite,
            dry_run=dry_run,
            on_done=report,
        )
    for result in results:
        if result.action == "skipped":
            report(result)

    if any(r.action in ("created", "updated") for r in results):
        console.print(
            "\nThe drafts are [bold]status: draft[/bold], so nothing from them is used yet. Check each highlight "
            "(lines marked [bold]TODO verify[/bold] are inferred), add metrics where marked, "
            "then set `status: reviewed` and run [bold]shortlist toolbox check[/bold]."
        )
    if any(r.action == "failed" for r in results):
        raise typer.Exit(code=1)


def _usable_toolbox(path: Path | None) -> Toolbox:
    toolbox = _load(path)
    errors = [i for i in toolbox.issues if i.severity == "error"]
    if errors or toolbox.profile is None:
        console.print("[red]The toolbox has errors.[/red] Run [bold]shortlist toolbox check[/bold] and fix them first.")
        raise typer.Exit(code=2)
    if not build_claims(toolbox):
        console.print(
            "[red]No usable claims:[/red] every toolbox file is still a draft. Review them and set `status: reviewed`."
        )
        raise typer.Exit(code=2)
    return toolbox


_STATUS_MARKS = {"covered": "[green]✓ covered[/green]", "partial": "[yellow]~ partial[/yellow]", "missing": "[red]✗ missing[/red]"}


def _print_gate(job: JobSpec, result: GateResult) -> None:
    where = ", ".join(x for x in (job.location, job.remote if job.remote != "unknown" else "") if x)
    console.print(f"\n[bold]{job.title}[/bold] at [bold]{job.company}[/bold]  [dim]{where} · {job.seniority}[/dim]")

    for finding in result.findings:
        style = "red" if finding.stop else "yellow"
        console.print(f"[{style}]{'✗' if finding.stop else '!'} {finding.rule}[/{style}]: {finding.message}")

    if result.coverage:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("", no_wrap=True)
        table.add_column("requirement", overflow="fold", ratio=3)
        table.add_column("status", no_wrap=True)
        table.add_column("why", overflow="fold", ratio=3)
        by_id = {a.requirement_id: a for a in result.coverage.assessments}
        for req in job.must_haves + job.nice_to_haves:
            a = by_id[req.id]
            table.add_row(req.id, req.text, _STATUS_MARKS[a.status], a.reason)
        console.print()
        console.print(table)
        for note in result.coverage.corrections:
            console.print(f"[dim]corrected: {note}[/dim]")
        console.print(f"\n{result.coverage.summary}")
        console.print(
            f"Must-have coverage [bold]{result.must_have_coverage:.0%}[/bold], "
            f"{result.missing_must_haves} missing of {len(job.must_haves)}."
        )

    if job.logistics:
        console.print(f"[dim]Logistics:[/dim] {'; '.join(job.logistics)}")
    if job.red_flags:
        console.print(f"[yellow]Red flags:[/yellow] {'; '.join(job.red_flags)}")
    if result.passed:
        console.print("\n[bold green]GO[/bold green]: worth tailoring a CV for.")
    else:
        console.print("\n[bold red]STOP[/bold red]: " + "; ".join(result.reasons))


@dataclass
class _Gated:
    config: Config
    toolbox: Toolbox
    backend: LLMBackend
    jd: JobText
    job: JobSpec
    folder: Path
    result: GateResult


def _shown(config: Config, path: Path) -> Path:
    return path.relative_to(config.root) if path.is_relative_to(config.root) else path


def _run_gate(source: str, path: Path | None, cache: bool) -> _Gated:
    """Ingest, parse and gate; prints the result and saves jd.md, job.json and gate.json."""
    config = _config()
    toolbox = _usable_toolbox(path)
    claims = build_claims(toolbox)
    backend = _backend(config, cache=cache)
    try:
        with console.status("Reading the job description…"):
            jd = ingest(source)
        with console.status(f"Parsing the job description with {config.models.parser}…"):
            job = parse_job(backend, jd.text, model=config.models.parser)
        folder = application_dir(config.applications_path, job.company, job.title, jd_text=jd.text)
        write_jd(folder, jd.text, jd.origin)
        write_json(folder / "job.json", job)
        with console.status(f"Checking fit against {len(claims)} claims with {config.models.gate}…"):
            preferences = toolbox.preferences.data if toolbox.preferences else None
            result = run_gate(
                backend,
                GateInput(job=job, jd_text=jd.text, claims=claims, preferences=preferences),
                config=config.gate,
                model=config.models.gate,
            )
    except IngestError as e:
        console.print(f"[red]Couldn't read the job description:[/red] {e}")
        raise typer.Exit(code=2) from e
    except LLMError as e:
        console.print(f"[red]LLM error:[/red] {e}")
        raise typer.Exit(code=2) from e
    write_json(folder / "gate.json", result)
    _print_gate(job, result)
    return _Gated(config, toolbox, backend, jd, job, folder, result)


SourceArgument = Annotated[str, typer.Argument(help="Job description: a file (.md, .txt, .pdf), a URL, or - for stdin.")]
CacheOption = Annotated[bool, typer.Option(help="Reuse cached LLM replies.")]


@app.command()
def gate(source: SourceArgument, path: ToolboxOption = None, cache: CacheOption = True) -> None:
    """Parse a job description and decide quickly whether it's worth applying (exit 1 = stop)."""
    gated = _run_gate(source, path, cache)
    console.print(f"[dim]Saved to {_shown(gated.config, gated.folder)}/[/dim]")
    if not gated.result.passed:
        raise typer.Exit(code=1)


@app.command()
def apply(
    source: SourceArgument,
    force: Annotated[bool, typer.Option(help="Continue even when the gate says STOP.")] = False,
    path: ToolboxOption = None,
    cache: CacheOption = True,
) -> None:
    """Gate a job, then write a tailored CV and cover letter (PDF) from verified claims."""
    gated = _run_gate(source, path, cache)
    if not gated.result.passed and not force:
        console.print("[dim]Stopped before writing anything. Use --force to generate anyway.[/dim]")
        raise typer.Exit(code=1)

    config = gated.config
    ctx = JobContext(
        job=gated.job,
        jd_text=gated.jd.text,
        toolbox=gated.toolbox,
        coverage=gated.result.coverage,
    )
    console.print()
    try:
        with console.status("Starting…") as status:
            out = run_apply(gated.backend, ctx, gated.folder, config, on_step=status.update)
    except LLMError as e:
        console.print(f"[red]LLM error:[/red] {e}")
        raise typer.Exit(code=2) from e
    except RenderError as e:
        console.print(f"[red]Render error:[/red] {e}")
        raise typer.Exit(code=2) from e

    report = out.report
    bullets = sum(len(e.bullets) for e in out.cv.entries)
    console.print(
        f"[bold]Verification:[/bold] {report.count('ok')} items backed, {report.count('repaired')} repaired, "
        f"{report.count('dropped')} dropped."
    )
    for item in report.items:
        if item.status == "dropped":
            console.print(f"[yellow]  dropped[/yellow] {item.original}  [dim]{'; '.join(item.issues)}[/dim]")
    for warning in report.warnings:
        console.print(f"[yellow]![/yellow] {warning}")
    trimmed = [t for t in out.trims if not t.startswith("still over")]
    console.print(
        f"[bold]CV:[/bold] {out.cv_pdf.pages} page(s), {bullets} bullets, {len(out.plan.projects)} projects"
        + (f", {len(trimmed)} item(s) trimmed to fit" if trimmed else "")
    )
    if len(trimmed) != len(out.trims):
        console.print(f"[red]![/red] The CV is still longer than {config.output.page_limit} page(s).")
    console.print(f"[bold]Letter:[/bold] {out.letter.words} words, {out.letter_pdf.pages} page(s)")
    _print_judgement(gated.job, out.judgement, config.loop.threshold)
    console.print(f"\n[green]✓[/green] {_shown(config, out.final_cv)}")
    console.print(f"[green]✓[/green] {_shown(config, out.final_letter)}")
    console.print(
        f"[dim]Every line and the claims behind it: {_shown(config, out.folder / 'iterations' / '01' / 'trace.md')}[/dim]"
    )


_MH_MARKS = {"shown": "[green]✓ shown[/green]", "weak": "[yellow]~ weak[/yellow]", "missing": "[red]✗ missing[/red]"}


def _print_judgement(job: JobSpec, judgement: Judgement, threshold: float) -> None:
    reply, score = judgement.reply, judgement.score
    console.print("\n[bold]Judge[/bold] [dim](independent screen of the PDF text)[/dim]")
    texts = {r.id: r.text for r in job.must_haves}
    for check in reply.must_haves:
        console.print(f"  {_MH_MARKS[check.status]:<28} {check.id} {texts.get(check.id, '')}")

    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("criterion", no_wrap=True)
    table.add_column("w", justify="right")
    table.add_column("score", justify="right")
    table.add_column("evidence", overflow="fold")
    for name, weight in CV_WEIGHTS.items():
        c = getattr(reply.cv, name)
        table.add_row(name.replace("_", " "), str(weight), f"{c.score:g}", c.evidence)
    if reply.letter is not None and score.letter is not None:
        for name, weight in LETTER_WEIGHTS.items():
            c = getattr(reply.letter, name)
            table.add_row(f"letter: {name.replace('_', ' ')}", str(weight), f"{c.score:g}", c.evidence)
    console.print(table)
    for note in score.notes + judgement.corrections:
        console.print(f"[yellow]![/yellow] {note}")

    parts = [f"CV {score.cv:.2f}"]
    if score.letter is not None:
        parts.append(f"letter {score.letter:.2f} (weight {score.letter_weight:g})")
    style = "green" if score.total >= threshold else "yellow" if score.total >= threshold - 1 else "red"
    spread = f", spread {judgement.spread:g} over {len(judgement.sample_totals)} samples" if len(judgement.sample_totals) > 1 else ""
    console.print(
        f"\n[bold]Score [{style}]{score.total:.2f}[/{style}][/bold] / 10  [dim]({', '.join(parts)}; threshold {threshold:g}{spread})[/dim]"
        f"   verdict: [bold]{reply.verdict}[/bold]"
    )
    if reply.strengths:
        console.print("[green]Strengths:[/green] " + "; ".join(reply.strengths))
    for w in judgement.fixable:
        console.print(f"[cyan]fixable[/cyan]  {w.issue} [dim]→ {w.fix}[/dim]")
    for w in judgement.real_gaps:
        console.print(f"[red]real gap[/red] {w.issue}")


@app.command("judge")
def judge_command(
    cv: Annotated[Path, typer.Argument(help="The CV as a PDF (any CV, e.g. your current one).", exists=True, dir_okay=False)],
    source: SourceArgument,
    letter: Annotated[
        Path | None, typer.Option(help="Cover letter PDF to score as well.", exists=True, dir_okay=False)
    ] = None,
    samples: Annotated[int | None, typer.Option(help="Judge N times and keep the median (default: judge.samples).")] = None,
    model: Annotated[str | None, typer.Option(help="Judge model (default: models.judge).")] = None,
    cache: CacheOption = True,
) -> None:
    """Score a CV (and optionally a cover letter) against a job, like a strict recruiter would."""
    config = _config()
    backend = _backend(config, cache=cache)
    cv_text = extract_text(cv)
    if not cv_text:
        console.print("[red]No text could be extracted from the CV.[/red] An ATS would see an empty page.")
        raise typer.Exit(code=2)
    pages = page_count(cv)
    letter_text = extract_text(letter) if letter else None
    judge_config = config.judge.model_copy(update={"samples": samples} if samples else {})
    try:
        with console.status("Reading the job description…"):
            jd = ingest(source)
        with console.status(f"Parsing the job description with {config.models.parser}…"):
            job = parse_job(backend, jd.text, model=config.models.parser)
        with console.status(f"Judging with {model or config.models.judge} ({judge_config.samples} sample(s))…"):
            judgement = run_judge(
                backend, job, jd.text, cv_text, letter_text, model=model or config.models.judge, config=judge_config
            )
    except IngestError as e:
        console.print(f"[red]Couldn't read the job description:[/red] {e}")
        raise typer.Exit(code=2) from e
    except LLMError as e:
        console.print(f"[red]LLM error:[/red] {e}")
        raise typer.Exit(code=2) from e
    console.print(f"[bold]{job.title}[/bold] at [bold]{job.company}[/bold]  [dim]CV: {pages} page(s), {len(cv_text)} chars[/dim]")
    _print_judgement(job, judgement, config.loop.threshold)
