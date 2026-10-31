"""One generation pass after the gate: select → generate → verify → render → fit → judge.

The iteration loop arrives in M6; this produces iteration 01, scores it, and
copies it to `final/`.
"""

from __future__ import annotations

import datetime as dt
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from shortlist.applications import write_json
from shortlist.config import Config
from shortlist.llm import LLMBackend
from shortlist.render.cv import RenderedPDF, render_cv
from shortlist.render.letter import render_letter

from .context import JobContext
from .fit import fit_to_pages
from .generate import CVContent, LetterContent, build_cv, generate, letter_data
from .judge import Judgement, judge
from .select import SelectionPlan, select
from .verify import VerifyReport, verify_and_repair


@dataclass
class ApplyOutput:
    folder: Path
    plan: SelectionPlan
    cv: CVContent
    letter: LetterContent
    report: VerifyReport
    trims: list[str]
    cv_pdf: RenderedPDF
    letter_pdf: RenderedPDF
    final_cv: Path
    final_letter: Path
    judgement: Judgement


def _file_part(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_") or "x"


def run_apply(
    backend: LLMBackend,
    ctx: JobContext,
    folder: Path,
    config: Config,
    *,
    today: dt.date | None = None,
    on_step: Callable[[str], None] = lambda _: None,
) -> ApplyOutput:
    models, output = config.models, config.output
    iteration = folder / "iterations" / "01"

    on_step(f"Selecting content with {models.selector}…")
    plan = select(backend, ctx, model=models.selector, skills_max=config.limits.skills_max_items)
    write_json(folder / "selection.json", plan)

    on_step(f"Writing the CV and cover letter with {models.generator}…")
    cv, letter = generate(backend, ctx, plan, model=models.generator)
    write_json(iteration / "draft.json", {"cv": cv.model_dump(), "letter": letter.model_dump()})

    on_step(f"Fact-checking every bullet and paragraph with {models.verifier}…")
    cv, letter, report = verify_and_repair(
        backend, ctx, cv, letter, verifier_model=models.verifier, repair_model=models.generator
    )
    write_json(iteration / "verify.json", report)

    on_step("Rendering and fitting the CV to the page…")
    rendered: list[RenderedPDF] = []

    def render(content: CVContent, current: SelectionPlan) -> int:
        rendered.append(render_cv(build_cv(ctx, current, content), iteration, theme=output.cv_theme, paper=output.paper))
        return rendered[-1].pages

    trims = fit_to_pages(cv, plan, render, page_limit=output.page_limit)
    write_json(iteration / "cv.json", cv)
    write_json(iteration / "letter.json", letter)
    letter_pdf = render_letter(
        letter_data(ctx, letter, today=today), iteration, template=output.letter_template, paper=output.paper
    )
    (iteration / "trace.md").write_text(trace_markdown(ctx, plan, cv, letter, report, trims), encoding="utf-8")

    on_step(f"Screening the PDFs with an independent judge ({models.judge})…")
    judgement = judge(
        backend, ctx.job, ctx.jd_text, rendered[-1].text, letter_pdf.text, model=models.judge, config=config.judge
    )
    write_json(iteration / "judge.json", judgement)

    final = folder / "final"
    final.mkdir(parents=True, exist_ok=True)
    name, company = _file_part(ctx.toolbox.profile.data.name), _file_part(ctx.job.company)
    final_cv = final / f"{name}_CV_{company}.pdf"
    final_letter = final / f"{name}_Cover_Letter_{company}.pdf"
    shutil.copyfile(rendered[-1].pdf, final_cv)
    shutil.copyfile(letter_pdf.pdf, final_letter)
    return ApplyOutput(
        folder, plan, cv, letter, report, trims, rendered[-1], letter_pdf, final_cv, final_letter, judgement
    )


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
