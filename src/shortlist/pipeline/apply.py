"""Everything after the gate: select once, then iterate (PLAN.md §8).

Each iteration: generate (revising the previous draft against fixes) → verify →
stuffing check (one rewrite if it fails) → render → fit → judge. The loop stops on
PASS, HOPELESS, NO_FIXABLE, PLATEAU or the iteration limit, and the best iteration (not the
last) is copied to `final/`.
"""

from __future__ import annotations

import datetime as dt
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from shortlist.applications import write_json
from shortlist.ats.keywords import AtsMetrics, ats_metrics
from shortlist.ats.stuffing import StuffingReport, detect
from shortlist.config import Config
from shortlist.llm import LLMBackend
from shortlist.render.cv import RenderedPDF, render_cv
from shortlist.render.letter import render_letter
from shortlist.report import report_markdown

from .context import JobContext
from .fit import fit_to_pages
from .generate import CVContent, LetterContent, build_cv, generate, letter_data
from .judge import Judgement, judge
from .loop import Recommendation, StopReason, best_index, feedback, recommend, stop_reason
from .select import SelectionPlan, select
from .verify import VerifyReport, verify_and_repair


@dataclass
class Iteration:
    number: int
    folder: Path
    fixes: list[str]  # what this iteration was asked to fix
    cv: CVContent
    letter: LetterContent
    report: VerifyReport
    stuffing: StuffingReport
    rewrote_for_stuffing: bool
    ats: AtsMetrics
    trims: list[str]
    cv_pdf: RenderedPDF
    letter_pdf: RenderedPDF
    judgement: Judgement

    @property
    def total(self) -> float:
        return self.judgement.total


@dataclass
class ApplyOutput:
    folder: Path
    plan: SelectionPlan
    iterations: list[Iteration]
    best: Iteration
    stop: StopReason
    recommendation: Recommendation
    final_cv: Path
    final_letter: Path
    report_path: Path


def _file_part(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_") or "x"


def run_iteration(
    backend: LLMBackend,
    ctx: JobContext,
    plan: SelectionPlan,
    folder: Path,
    config: Config,
    *,
    number: int,
    fixes: list[str],
    previous: Iteration | None = None,
    today: dt.date | None = None,
    on_step: Callable[[str], None] = lambda _: None,
) -> Iteration:
    models, output, limits = config.models, config.output, config.limits
    prefix = f"[{number}] "
    if fixes:
        write_json(folder / "fixes.json", {"fixes": fixes})

    def draft(fixes: list[str], name: str) -> tuple[CVContent, LetterContent, VerifyReport, StuffingReport]:
        cv, letter = generate(
            backend, ctx, plan, model=models.generator, effort=models.generator_effort, fixes=fixes,
            previous=(previous.cv, previous.letter) if previous else None, page_limit=output.page_limit,
        )  # fmt: skip
        write_json(folder / name, {"cv": cv.model_dump(), "letter": letter.model_dump()})
        on_step(f"{prefix}Fact-checking every bullet and paragraph with {models.verifier}…")
        cv, letter, report = verify_and_repair(
            backend, ctx, cv, letter, verifier_model=models.verifier, repair_model=models.generator, repair_effort=models.generator_effort
        )
        stuffing = detect(cv, ctx.job, gaps=plan.gaps, max_repeats=limits.keyword_max_repeats, skills_max=limits.skills_max_items)
        return cv, letter, report, stuffing

    verb = "Revising" if previous else "Writing"
    on_step(f"{prefix}{verb} the CV and cover letter with {models.generator}…")
    cv, letter, report, stuffing = draft(fixes, "draft.json")
    rewrote = False
    if not stuffing.ok:
        on_step(f"{prefix}Rewriting to remove keyword stuffing…")
        second = draft(fixes + stuffing.fixes(limits.keyword_max_repeats), "redraft.json")
        rewrote = True
        if second[3].violations <= stuffing.violations:
            cv, letter, report, stuffing = second
    write_json(folder / "verify.json", report)

    on_step(f"{prefix}Rendering and fitting the CV to the page…")
    rendered: list[RenderedPDF] = []

    def render(content: CVContent, current: SelectionPlan) -> int:
        rendered.append(render_cv(build_cv(ctx, current, content), folder, theme=output.cv_theme, paper=output.paper))
        return rendered[-1].pages

    trims = fit_to_pages(cv, plan, render, page_limit=output.page_limit)
    # Trimming only removes text, so re-checking can only find fewer problems; this is what the judge sees.
    stuffing = detect(cv, ctx.job, gaps=plan.gaps, max_repeats=limits.keyword_max_repeats, skills_max=limits.skills_max_items)
    ats = ats_metrics(ctx.job, rendered[-1].text, name=ctx.toolbox.profile.data.name)
    write_json(folder / "cv.json", cv)
    write_json(folder / "letter.json", letter)
    write_json(folder / "ats.json", {"stuffing": stuffing.model_dump(), "rewrote_for_stuffing": rewrote, "metrics": ats.model_dump()})
    letter_pdf = render_letter(letter_data(ctx, letter, today=today), folder, template=output.letter_template, paper=output.paper)
    (folder / "trace.md").write_text(trace_markdown(ctx, plan, cv, letter, report, trims), encoding="utf-8")

    on_step(f"{prefix}Screening the PDFs with an independent judge ({models.judge})…")
    judgement = judge(
        backend,
        ctx.job,
        ctx.jd_text,
        rendered[-1].text,
        letter_pdf.text,
        model=models.judge,
        config=config.judge,
        detected_stuffing=stuffing.level,
    )
    write_json(folder / "judge.json", judgement)
    return Iteration(number, folder, fixes, cv, letter, report, stuffing, rewrote, ats, trims, rendered[-1], letter_pdf, judgement)


def run_apply(
    backend: LLMBackend,
    ctx: JobContext,
    folder: Path,
    config: Config,
    *,
    today: dt.date | None = None,
    on_step: Callable[[str], None] = lambda _: None,
    on_iteration: Callable[[Iteration], None] = lambda _: None,
) -> ApplyOutput:
    on_step(f"Selecting content with {config.models.selector}…")
    plan = select(
        backend, ctx, model=config.models.selector, skills_max=config.limits.skills_max_items, page_limit=config.output.page_limit
    )
    write_json(folder / "selection.json", plan)
    if (folder / "iterations").exists():
        shutil.rmtree(folder / "iterations")  # a re-run starts a fresh history

    iterations: list[Iteration] = []
    fixes: list[str] = []
    while True:
        number = len(iterations) + 1
        iteration = run_iteration(
            backend,
            ctx,
            plan,
            folder / "iterations" / f"{number:02d}",
            config,
            number=number,
            fixes=fixes,
            previous=iterations[-1] if iterations else None,
            today=today,
            on_step=on_step,
        )
        iterations.append(iteration)
        on_iteration(iteration)
        stop = stop_reason([i.judgement for i in iterations], config.loop)
        if stop:
            break
        # Only reached when this iteration is the best so far (otherwise PLATEAU stops), so revising it is hill-climbing.
        fixes = feedback(iteration.judgement, iteration.report, iteration.stuffing, max_repeats=config.limits.keyword_max_repeats)

    best = iterations[best_index([i.judgement for i in iterations], config.loop)]
    recommendation = recommend(best.judgement, config.loop)

    final = folder / "final"
    if final.exists():
        shutil.rmtree(final)
    final.mkdir(parents=True)
    name, company = _file_part(ctx.toolbox.profile.data.name), _file_part(ctx.job.company)
    final_cv = final / f"{name}_CV_{company}.pdf"
    final_letter = final / f"{name}_Cover_Letter_{company}.pdf"
    shutil.copyfile(best.cv_pdf.pdf, final_cv)
    shutil.copyfile(best.letter_pdf.pdf, final_letter)

    out = ApplyOutput(folder, plan, iterations, best, stop, recommendation, final_cv, final_letter, folder / "report.md")
    write_json(
        folder / "result.json",
        {
            "recommendation": recommendation,
            "stop": stop,
            "best_iteration": best.number,
            "score": best.total,
            "history": [i.total for i in iterations],
            "final_cv": final_cv.name,
            "final_letter": final_letter.name,
        },
    )
    out.report_path.write_text(report_markdown(ctx, out, config), encoding="utf-8")
    return out


def trace_markdown(
    ctx: JobContext, plan: SelectionPlan, cv: CVContent, letter: LetterContent, report: VerifyReport, trims: list[str]
) -> str:
    """Every line on the page next to the claims it rests on, for a human to check."""

    def cited(sources: list[str]) -> list[str]:
        return [f"  - `{s}` {ctx.claims_by_id[s].text}" for s in sources if s in ctx.claims_by_id]

    lines = [f"# Trace: {ctx.job.title} at {ctx.job.company}", "", f"Headline: {cv.headline}", ""]
    if cv.summary:
        lines += ["## Summary", f"- {cv.summary.text}", *cited(cv.summary.sources), ""]
    for entry in cv.entries:
        lines.append(f"## {entry.slug}")
        for bullet in entry.bullets:
            lines += [f"- {bullet.text}", *cited(bullet.sources)]
        lines.append("")
    lines += ["## Skills", *[f"- {g.label}: {', '.join(g.items)}" for g in cv.skills], ""]
    lines += ["## Cover letter", ""]
    for paragraph in letter.paragraphs:
        lines += [f"- {paragraph.text}", *cited(paragraph.sources)]
    lines.append("")

    changed = [i for i in report.items if i.status != "ok"]
    if changed:
        lines += ["## Changed by verification", ""]
        for item in changed:
            lines.append(f"- **{item.status}** `{item.id}`: {item.original}")
            if item.final:
                lines.append(f"  - now: {item.final}")
            lines += [f"  - {issue}" for issue in item.issues]
        lines.append("")
    if report.skills_removed:
        lines += [f"Skills removed (unknown): {', '.join(report.skills_removed)}", ""]
    if trims:
        lines += ["## Trimmed to fit the page", *[f"- {t}" for t in trims], ""]
    if plan.gaps:
        lines += ["## Gaps (not claimed)", *[f"- {g}" for g in plan.gaps], ""]
    return "\n".join(lines)
