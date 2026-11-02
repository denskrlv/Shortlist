"""Command-line entry point: `shortlist <command>`."""

from __future__ import annotations

import datetime as dt
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.table import Table

from shortlist import doctor as doctor_checks
from shortlist.applications import application_dir, write_jd, write_json
from shortlist.config import Config, ConfigError, load_config
from shortlist.job.ingest import IngestError, JobText, ingest
from shortlist.job.parse import JobSpec, parse_job
from shortlist.llm import CachedBackend, ClaudeCLIBackend, LLMBackend, LLMError
from shortlist.pipeline.answer import ANSWERS_MD, Question, answer_job
from shortlist.pipeline.apply import Iteration, run_apply
from shortlist.pipeline.context import JobContext
from shortlist.pipeline.gate import GateResult
from shortlist.pipeline.run import gate_job
from shortlist.pipeline.judge import Judgement, judge as run_judge
from shortlist.pipeline.loop import STOP_EXPLAINED
from shortlist.pipeline.scoring import CV_WEIGHTS, LETTER_WEIGHTS
from shortlist.ats.extract import extract_text, page_count
from shortlist.render.cv import RenderError
from shortlist.report import RECOMMENDATION_EXPLAINED
from shortlist.toolbox.check import check_toolbox, unusable_reason
from shortlist.toolbox.claims import build_claims, situation_claims
from shortlist.toolbox.github import GhClient, GitHubError, RepoSummary, list_repos
from shortlist.toolbox.github_import import ImportResult, import_repos
from shortlist.toolbox.loader import Toolbox, load_toolbox
from shortlist.toolbox.scaffold import init_project
from shortlist.tracker import STATUSES, Tracker, TrackerError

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
    toolbox = _load(path)
    claims = build_claims(toolbox, include_drafts=include_drafts) + situation_claims(toolbox, include_drafts=include_drafts)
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
    if reason := unusable_reason(toolbox):
        problem, _, advice = reason.partition(". ")
        console.print(f"[red]{problem}.[/red] {advice}")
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
    backend = _backend(config, cache=cache)
    try:
        with console.status("Reading the job description…") as status:
            jd = ingest(source)
            gated = gate_job(backend, config, toolbox, jd, on_step=status.update)
    except IngestError as e:
        console.print(f"[red]Couldn't read the job description:[/red] {e}")
        raise typer.Exit(code=2) from e
    except LLMError as e:
        console.print(f"[red]LLM error:[/red] {e}")
        raise typer.Exit(code=2) from e
    _print_gate(gated.job, gated.result)
    return _Gated(config, toolbox, backend, jd, gated.job, gated.folder, gated.result)


SourceArgument = Annotated[str, typer.Argument(help="Job description: a file (.md, .txt, .pdf), a URL, or - for stdin.")]
CacheOption = Annotated[bool, typer.Option(help="Reuse cached LLM replies.")]


TrackOption = Annotated[bool, typer.Option(help="Record the run in the tracker (default: tracker.enabled).")]


def _tracker(config: Config) -> Tracker:
    return Tracker.from_config(config)


@app.command()
def gate(source: SourceArgument, path: ToolboxOption = None, cache: CacheOption = True, track: TrackOption = True) -> None:
    """Parse a job description and decide quickly whether it's worth applying (exit 1 = stop)."""
    gated = _run_gate(source, path, cache)
    if track and gated.config.tracker.enabled:
        run = _tracker(gated.config).record_gate(gated.job, gated.jd, gated.folder, gated.result)
        console.print(f"[dim]Tracked as job {run.job_id}.[/dim]")
    console.print(f"[dim]Saved to {_shown(gated.config, gated.folder)}/[/dim]")
    if not gated.result.passed:
        raise typer.Exit(code=1)


def _with_overrides(config: Config, **values) -> Config:
    """Apply CLI overrides like `loop.threshold=7` to a copy of the config."""
    sections: dict[str, dict] = {}
    for key, value in values.items():
        if value is not None:
            section, name = key.split("__")
            sections.setdefault(section, {})[name] = value
    return config.model_copy(update={s: getattr(config, s).model_copy(update=v) for s, v in sections.items()})


_RECOMMENDATION_STYLES = {"GO": "bold green", "STRETCH": "bold yellow", "NO-GO": "bold red"}


def _print_iteration(it: Iteration, threshold: float) -> None:
    j = it.judgement
    style = "green" if j.total >= threshold else "yellow" if j.total >= threshold - 1 else "red"
    report = it.report
    details = [f"{report.count('repaired')} repaired, {report.count('dropped')} dropped"]
    if it.rewrote_for_stuffing:
        details.append("rewritten for keyword stuffing")
    if not it.stuffing.ok:
        details.append(f"stuffing: {it.stuffing.level}")
    details.append(f"{len(j.fixable)} fixable, {len(j.real_gaps)} real gap(s)")
    console.print(
        f"Iteration {it.number}: [{style}]{j.total:.2f}[/{style}] ({j.reply.verdict})  [dim]{'; '.join(details)}[/dim]"
    )


@app.command()
def apply(
    source: SourceArgument,
    force: Annotated[bool, typer.Option(help="Continue even when the gate says STOP.")] = False,
    threshold: Annotated[float | None, typer.Option(help="Score to stop at (default: loop.threshold).")] = None,
    max_iter: Annotated[int | None, typer.Option(help="Most iterations to run (default: loop.max_iterations).")] = None,
    template: Annotated[str | None, typer.Option(help="RenderCV theme (default: output.cv_theme).")] = None,
    model_generator: Annotated[str | None, typer.Option(help="Generator model (default: models.generator).")] = None,
    model_judge: Annotated[str | None, typer.Option(help="Judge model (default: models.judge).")] = None,
    path: ToolboxOption = None,
    cache: CacheOption = True,
    track: TrackOption = True,
) -> None:
    """Gate a job, then write, judge and revise a tailored CV and cover letter until it's good or can't improve."""
    gated = _run_gate(source, path, cache)
    config = _with_overrides(
        gated.config,
        loop__threshold=threshold,
        loop__max_iterations=max_iter,
        output__cv_theme=template,
        models__generator=model_generator,
        models__judge=model_judge,
    )
    tracking = track and config.tracker.enabled
    if not gated.result.passed and not force:
        if tracking:
            _tracker(config).record_gate(gated.job, gated.jd, gated.folder, gated.result)
        console.print("[dim]Stopped before writing anything. Use --force to generate anyway.[/dim]")
        raise typer.Exit(code=1)

    ctx = JobContext(
        job=gated.job,
        jd_text=gated.jd.text,
        toolbox=gated.toolbox,
        coverage=gated.result.coverage,
    )
    console.print()
    try:
        with console.status("Starting…") as status:
            out = run_apply(
                gated.backend,
                ctx,
                gated.folder,
                config,
                on_step=status.update,
                on_iteration=lambda it: _print_iteration(it, config.loop.threshold),
            )
    except LLMError as e:
        console.print(f"[red]LLM error:[/red] {e}")
        raise typer.Exit(code=2) from e
    except RenderError as e:
        console.print(f"[red]Render error:[/red] {e}")
        raise typer.Exit(code=2) from e

    best = out.best
    console.print(f"\n[bold]Best: iteration {best.number}[/bold] [dim](stopped: {out.stop}, {STOP_EXPLAINED[out.stop]})[/dim]")
    report = best.report
    for item in report.items:
        if item.status == "dropped":
            console.print(f"[yellow]  dropped[/yellow] {item.original}  [dim]{'; '.join(item.issues)}[/dim]")
    for warning in report.warnings:
        console.print(f"[yellow]![/yellow] {warning}")
    bullets = sum(len(e.bullets) for e in best.cv.entries)
    trimmed = [t for t in best.trims if not t.startswith("still over")]
    console.print(
        f"[bold]CV:[/bold] {best.cv_pdf.pages} page(s), {bullets} bullets, {len(out.plan.projects)} projects"
        + (f", {len(trimmed)} item(s) trimmed to fit" if trimmed else "")
        + f".  [bold]Letter:[/bold] {best.letter.words} words."
    )
    if len(trimmed) != len(best.trims):
        console.print(f"[red]![/red] The CV is still longer than {config.output.page_limit} page(s).")
    _print_judgement(gated.job, best.judgement, config.loop.threshold)

    style = _RECOMMENDATION_STYLES[out.recommendation]
    console.print(f"\n[{style}]{out.recommendation}[/{style}]: {RECOMMENDATION_EXPLAINED[out.recommendation]}")
    console.print(f"[green]✓[/green] {_shown(config, out.final_cv)}")
    console.print(f"[green]✓[/green] {_shown(config, out.final_letter)}")
    console.print(f"[green]✓[/green] {_shown(config, out.report_path)}")
    if tracking:
        run = _tracker(config).record_apply(gated.job, gated.jd, gated.folder, gated.result, out, config)
        console.print(
            f"[dim]Tracked as job {run.job_id}. After you send it: [bold]shortlist track applied {run.job_id}[/bold][/dim]"
        )


@app.command()
def report(folder: Annotated[Path, typer.Argument(help="An application folder.", exists=True, file_okay=False)]) -> None:
    """Show the report of a past `apply` run."""
    path = folder / "report.md"
    if not path.exists():
        console.print(f"[red]No report.md in {folder}[/red] (only `apply` writes one).")
        raise typer.Exit(code=2)
    console.print(Markdown(path.read_text(encoding="utf-8")))


_ANSWER_STYLES = {"ok": "green", "repaired": "yellow", "dropped": "red"}


@app.command()
def answer(
    job_id: Annotated[int, typer.Argument(help="Job id (from `shortlist track list`).")],
    questions: Annotated[list[str], typer.Argument(help="The questions, each in quotes.")],
    max_words: Annotated[int | None, typer.Option(help="Longest answer in words (default 150).")] = None,
    max_chars: Annotated[int | None, typer.Option(help="Longest answer in characters, for forms that count them.")] = None,
    path: ToolboxOption = None,
    cache: CacheOption = True,
) -> None:
    """Answer application-form questions for a tracked job, from your toolbox and situation.md."""
    if max_words and max_chars:
        console.print("[red]Give either --max-words or --max-chars, not both.[/red]")
        raise typer.Exit(code=2)
    config = _config()
    toolbox = _usable_toolbox(path)
    if toolbox.situation is None or toolbox.situation.is_draft:
        console.print("[yellow]![/yellow] No reviewed situation.md: visa, notice period and motivation can't be answered.")
    try:
        tracker = _tracker(config)
        folder = tracker.path(tracker.detail(job_id).row.job.folder)
    except TrackerError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=2) from e
    limit = Question(text="", unit="chars", limit=max_chars) if max_chars else Question(text="", limit=max_words or 150)
    asked = [limit.model_copy(update={"text": q.strip()}) for q in questions if q.strip()]
    models = config.models
    try:
        with console.status(f"Answering {len(asked)} question(s) with {models.generator}, then fact-checking…"):
            answers = answer_job(
                _backend(config, cache=cache), toolbox, folder, asked,
                model=models.generator, verifier_model=models.verifier, effort=models.generator_effort,
            )  # fmt: skip
    except FileNotFoundError as e:
        console.print(f"[red]Can't answer for job {job_id}:[/red] {e}")
        raise typer.Exit(code=2) from e
    except LLMError as e:
        console.print(f"[red]LLM error:[/red] {e}")
        raise typer.Exit(code=2) from e
    for a in answers:
        style = _ANSWER_STYLES[a.status]
        count = Question(text="", limit=a.limit, unit=a.unit).length(a.text)
        console.print(f"\n[bold]{escape(a.question)}[/bold]  [{style}]{a.status}[/{style}] [dim]{count}/{a.limit} {a.unit}[/dim]")
        if a.text:
            console.print(a.text, markup=False, highlight=False)
        for source, text in zip(a.sources, a.cited):
            console.print(f"  [dim]{source} {escape(text)}[/dim]", highlight=False)
        for item in a.missing:
            console.print(f"  [yellow]missing:[/yellow] {escape(item)}")
        for issue in a.issues:
            console.print(f"  [dim]{escape(issue)}[/dim]")
    console.print(f"\n[green]✓[/green] {_shown(config, folder / ANSWERS_MD)}")
    if any(a.missing for a in answers):
        console.print("[dim]Add the missing facts to situation.md (as reviewed bullets) and ask again.[/dim]")


_MH_MARKS = {"shown":"[green]✓ shown[/green]", "weak": "[yellow]~ weak[/yellow]", "missing": "[red]✗ missing[/red]"}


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


# --- tracker ---------------------------------------------------------------------

track_app = typer.Typer(help="Track the jobs you applied to and what happened next.", no_args_is_help=True)
app.add_typer(track_app, name="track")

JobIdArgument = Annotated[int, typer.Argument(help="Job id (from `shortlist track list`).")]
NoteOption = Annotated[str, typer.Option(help="A note for the timeline.")]
DateOption = Annotated[str | None, typer.Option(help="When it happened, YYYY-MM-DD (default: now).")]
_STATUS_STYLES = {
    "generated": "cyan", "applied": "blue", "screening": "magenta", "interview": "magenta", "offer": "green",
    "accepted": "bold green", "rejected": "red", "ghosted": "dim", "withdrawn": "dim", "skipped": "dim",
}  # fmt: skip


def _date(value: str | None) -> dt.datetime | None:
    if value is None:
        return None
    try:
        return dt.datetime.combine(dt.date.fromisoformat(value), dt.time(12))
    except ValueError as e:
        console.print(f"[red]Not a date:[/red] {value} (use YYYY-MM-DD)")
        raise typer.Exit(code=2) from e


def _print_total(tracker: Tracker) -> None:
    stats = tracker.stats()
    responded = sum(stats[s] for s in ("screening", "interview", "offer", "accepted"))
    console.print(
        f"\n[bold]{stats['total_applied']} applied[/bold] of {stats['jobs']} jobs tracked"
        + (f"; {responded} in screening or further" if responded else "")
        + "."
    )


@track_app.command("list")
def track_list(
    status: Annotated[str | None, typer.Option(help=f"Only this status: {', '.join(STATUSES)}.")] = None,
    verdict: Annotated[str | None, typer.Option(help="Only this verdict: GO, STRETCH, NO-GO, GATED or PASSED.")] = None,
) -> None:
    """List tracked jobs, newest first, with the total you applied to."""
    tracker = _tracker(_config())
    rows = tracker.rows(status=status, verdict=verdict)
    if rows:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        for column, justify in (("id", "right"), ("company", "left"), ("role", "left"), ("verdict", "left"),
                                ("score", "right"), ("status", "left"), ("applied", "left"), ("idle", "right")):  # fmt: skip
            table.add_column(column, justify=justify, overflow="fold")
        for r in rows:
            app = r.application
            style = _STATUS_STYLES.get(r.status, "")
            status_text = f"[{style}]{r.status}[/{style}]" if style else r.status
            if r.ghosted_suggested:
                status_text += " [yellow](ghosted?)[/yellow]"
            table.add_row(
                str(r.job.id),
                r.job.company,
                r.job.title,
                r.run.verdict if r.run else "",
                f"{r.run.score:.2f}" if r.run and r.run.score is not None else "",
                status_text,
                f"{app.applied_at:%Y-%m-%d}" if app and app.applied_at else "",
                f"{r.days_since_update}d",
            )
        console.print(table)
    else:
        console.print("[dim]No jobs match.[/dim]" if status or verdict else "[dim]No jobs tracked yet. Run `shortlist apply` or `shortlist gate`.[/dim]")
    _print_total(tracker)


@track_app.command("show")
def track_show(job_id: JobIdArgument) -> None:
    """Show one job: runs, status timeline and the documents you sent."""
    config = _config()
    try:
        detail = _tracker(config).detail(job_id)
    except TrackerError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=2) from e
    job, app = detail.row.job, detail.row.application
    console.print(f"[bold]{job.title}[/bold] at [bold]{job.company}[/bold]  [dim]{job.location} · job {job.id}[/dim]")
    if job.source_url:
        console.print(f"[dim]{job.source_url}[/dim]")
    console.print(f"Folder: {job.folder}")
    for run in detail.runs:
        score = f" {run.score:.2f}" if run.score is not None else ""
        extra = f", {run.iterations} iteration(s), stopped {run.stop_reason}" if run.kind == "apply" else ""
        console.print(f"  {run.created_at:%Y-%m-%d %H:%M} {run.kind}: [bold]{run.verdict}[/bold]{score}{extra}")
        for reason in run.reasons:
            console.print(f"    [dim]{reason}[/dim]")
    if app:
        console.print(f"\nStatus: [bold]{app.status}[/bold]" + (f" via {app.channel}" if app.channel else ""))
        for event in detail.events:
            arrow = f"{event.from_status} → " if event.from_status else ""
            note = f"  [dim]{event.note}[/dim]" if event.note else ""
            console.print(f"  {event.at:%Y-%m-%d} {arrow}{event.to_status}{note}")
    for doc in detail.documents:
        console.print(f"[green]sent[/green] {doc.kind}: {doc.path}  [dim]sha256 {doc.sha256[:12]}…[/dim]")


@track_app.command("applied")
def track_applied(
    job_id: JobIdArgument,
    channel: Annotated[str, typer.Option(help="Where you applied: company site, LinkedIn, referral, email…")] = "",
    note: NoteOption = "",
    date: DateOption = None,
) -> None:
    """Record that you applied, and freeze the CV and letter you sent."""
    config = _config()
    try:
        _, documents = _tracker(config).mark_applied(job_id, channel=channel, note=note, at=_date(date))
    except TrackerError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=2) from e
    for doc in documents:
        console.print(f"[green]✓[/green] frozen {doc.kind}: {doc.path}")
    console.print(f"Job {job_id} marked as [bold]applied[/bold].")
    _print_total(_tracker(config))


@track_app.command("set")
def track_set(
    job_id: JobIdArgument,
    status: Annotated[str, typer.Argument(help=f"One of: {', '.join(STATUSES)}.")],
    note: NoteOption = "",
    date: DateOption = None,
) -> None:
    """Move a job to a new status (screening, interview, rejected, …)."""
    config = _config()
    try:
        app_row = _tracker(config).set_status(job_id, status, note=note, at=_date(date))
    except TrackerError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=2) from e
    console.print(f"Job {job_id} is now [bold]{app_row.status}[/bold].")


@track_app.command("add")
def track_add(
    jd: Annotated[str, typer.Option(help="The job description: a file, a URL, or - for stdin.")],
    cv: Annotated[Path, typer.Option(help="The CV PDF you sent.", exists=True, dir_okay=False)],
    letter: Annotated[Path | None, typer.Option(help="The cover letter PDF you sent.", exists=True, dir_okay=False)] = None,
    channel: Annotated[str, typer.Option(help="Where you applied.")] = "",
    company: Annotated[str | None, typer.Option(help="Company (with --title, skips parsing the description).")] = None,
    title: Annotated[str | None, typer.Option(help="Role (with --company, skips parsing the description).")] = None,
    note: NoteOption = "",
    date: DateOption = None,
    cache: CacheOption = True,
) -> None:
    """Track a job you applied to outside Shortlist, with the PDFs you used."""
    config = _config()
    try:
        with console.status("Reading the job description…"):
            text = ingest(jd)
        if company and title:
            job = JobSpec.manual(title, company)
        else:
            with console.status(f"Parsing the job description with {config.models.parser}…"):
                job = parse_job(_backend(config, cache=cache), text.text, model=config.models.parser)
    except IngestError as e:
        console.print(f"[red]Couldn't read the job description:[/red] {e}")
        raise typer.Exit(code=2) from e
    except LLMError as e:
        console.print(f"[red]LLM error:[/red] {e}")
        raise typer.Exit(code=2) from e
    folder = application_dir(config.applications_path, job.company, job.title, jd_text=text.text)
    write_jd(folder, text.text, text.origin)
    write_json(folder / "job.json", job)
    tracker = _tracker(config)
    try:
        row = tracker.add_manual(job, text, folder, cv, letter, channel=channel, note=note, at=_date(date))
    except TrackerError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=2) from e
    console.print(f"[green]✓[/green] {job.title} at {job.company} tracked as job {row.id}, status [bold]applied[/bold].")
    console.print(f"[dim]Saved to {_shown(config, folder)}/[/dim]")
    _print_total(tracker)


@track_app.command("delete")
def track_delete(
    job_id: JobIdArgument,
    files: Annotated[bool, typer.Option("--files", help="Also delete the job's folder in applications/, sent copies included.")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Remove a job from the tracker (runs, timeline and all); its files stay unless you pass --files."""
    config = _config()
    tracker = _tracker(config)
    try:
        job = tracker.detail(job_id).row.job
    except TrackerError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=2) from e
    what = f"job {job_id} ({job.title} at {job.company})" + (f" and {job.folder}/" if files else "")
    if not yes and not typer.confirm(f"Delete {what}? This can't be undone.", default=False):
        raise typer.Exit(code=1)
    removed = tracker.delete(job_id, files_in=config.applications_path if files else None)
    console.print(f"[green]✓[/green] Deleted job {job_id}.")
    for folder in removed:
        console.print(f"[dim]Removed {_shown(config, folder)}/[/dim]")
    if not files:
        console.print(f"[dim]Its files are still in {job.folder}/[/dim]")


@track_app.command("export")
def track_export(out: Annotated[Path | None, typer.Option(help="CSV file to write (default: stdout).")] = None) -> None:
    """Export every tracked job as CSV."""
    tracker = _tracker(_config())
    if out is None:
        tracker.export_csv(sys.stdout)
        return
    with out.open("w", newline="", encoding="utf-8") as f:
        count = tracker.export_csv(f)
    console.print(f"[green]✓[/green] {count} jobs → {out}")


@app.command()
def ui(
    port: Annotated[int | None, typer.Option(help="Port (default: tracker.ui_port).")] = None,
    open_browser: Annotated[bool, typer.Option("--open/--no-open", help="Open it in your browser.")] = True,
) -> None:
    """Open the local tracker: dashboard, jobs, sent documents and status changes (localhost only)."""
    import threading
    import webbrowser

    import uvicorn

    from shortlist.web.app import create_app

    config = _config()
    port = port or config.tracker.ui_port
    url = f"http://127.0.0.1:{port}"
    web = create_app(config, backend=lambda: _backend(config))
    console.print(f"Shortlist tracker at [bold]{url}[/bold]  [dim](Ctrl+C to stop)[/dim]")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(web, host="127.0.0.1", port=port, log_level="warning")


@app.command("eval")
def eval_command(
    suite: Annotated[Path, typer.Argument(help="Suite folder with expected.yaml and the job descriptions.", file_okay=False)] = Path("evals"),
    only: Annotated[list[str] | None, typer.Option(help="Run only these case ids (repeatable).")] = None,
    path: ToolboxOption = None,
    cache: CacheOption = True,
    track: TrackOption = True,
) -> None:
    """Run every case of an eval suite through gate → apply and check the expected outcomes (exit 1 if any miss)."""
    from shortlist.evals import CaseResult, load_suite, run_case, write_results

    config = _config()
    try:
        cases = load_suite(suite).cases
    except (FileNotFoundError, ValueError) as e:
        console.print(f"[red]Can't load the suite:[/red] {e}")
        raise typer.Exit(code=2) from e
    if only:
        unknown = set(only) - {c.id for c in cases}
        if unknown:
            console.print(f"[red]Unknown case id(s):[/red] {', '.join(sorted(unknown))}")
            raise typer.Exit(code=2)
        cases = [c for c in cases if c.id in only]
    toolbox = _usable_toolbox(path)
    backend = _backend(config, cache=cache)
    tracker = _tracker(config) if track and config.tracker.enabled else None
    started = dt.datetime.now()
    results = []
    for case in cases:
        try:
            with console.status(f"{case.id}: starting…") as status:
                result = run_case(backend, config, toolbox, case, suite, tracker=tracker, on_step=status.update)
        except (IngestError, LLMError, RenderError) as e:
            result = CaseResult(case, error=str(e))
        results.append(result)
        mark = "[green]✓[/green]" if result.ok else "[red]✗[/red]"
        console.print(f"{mark} [bold]{case.id}[/bold]")
        if result.error:
            console.print(f"    [red]error:[/red] {result.error}")
        for check in result.checks:
            style = "dim" if check.ok else "red"
            console.print(f"    [{style}]{'✓' if check.ok else '✗'} {check.name}: {check.detail}[/{style}]")
    folder = write_results(results, config, suite, started=started)
    passed = sum(r.ok for r in results)
    style = "green" if passed == len(results) else "red"
    console.print(f"\n[{style}]{passed} of {len(results)} cases met every expectation.[/{style}]")
    console.print(f"[dim]Summary: {_shown(config, folder / 'summary.md')}[/dim]")
    if passed != len(results):
        raise typer.Exit(code=1)
