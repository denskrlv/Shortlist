"""`report.md` for one application (PLAN.md §9): the verdict, the history and what to check by hand."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shortlist.config import Config
from shortlist.pipeline.context import JobContext
from shortlist.pipeline.loop import STOP_EXPLAINED
from shortlist.pipeline.scoring import CV_WEIGHTS

if TYPE_CHECKING:
    from shortlist.pipeline.apply import ApplyOutput

RECOMMENDATION_EXPLAINED = {
    "GO": "worth sending as it is (after your own read-through).",
    "STRETCH": "close to the bar with no must-have missing; apply if you want this one, knowing it's a stretch.",
    "NO-GO": "below the bar, and the remaining problems aren't ones rewording can fix.",
}


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def report_markdown(ctx: JobContext, out: ApplyOutput, config: Config) -> str:
    job, best = ctx.job, out.best
    reply, score = best.judgement.reply, best.judgement.score
    threshold = config.loop.threshold
    lines = [
        f"# {job.title} at {job.company}",
        "",
        f"**{out.recommendation}**: {RECOMMENDATION_EXPLAINED[out.recommendation]}",
        "",
        f"- Score **{best.total:.2f}** / 10 (threshold {threshold:g}), judge verdict: {reply.verdict}.",
        f"- Best of {len(out.iterations)} iteration(s): iteration {best.number}. "
        f"Stopped ({out.stop}) because {STOP_EXPLAINED[out.stop]}.",
        f"- Files: `final/{out.final_cv.name}`, `final/{out.final_letter.name}`.",
        "",
    ]

    lines += ["## Score history", ""]
    criteria = list(CV_WEIGHTS)
    header = ["it.", "total", "CV", "letter", *[c.replace("_", " ") for c in criteria], "stuffing", "verdict"]
    lines += ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for it in out.iterations:
        j = it.judgement
        mark = " ★" if it is best else ""
        letter = f"{j.score.letter:.1f}" if j.score.letter is not None else "–"
        row = [f"{it.number:02d}{mark}", f"{j.total:.2f}", f"{j.score.cv:.2f}", letter]
        row += [f"{getattr(j.reply.cv, c).score:g}" for c in criteria]
        row += [j.reply.stuffing if it.stuffing.ok else f"{j.reply.stuffing} / code: {it.stuffing.level}", j.reply.verdict]
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    notes = score.notes + best.judgement.corrections
    if notes:
        lines += [f"- {n}" for n in notes] + [""]

    lines += ["## Must-haves", "", "| | requirement | gate | judge | where the CV shows it |", "|---|---|---|---|---|"]
    gate = {a.requirement_id: a.status for a in ctx.coverage.assessments} if ctx.coverage else {}
    judged = {m.id: m for m in reply.must_haves}
    for req in job.must_haves:
        check = judged.get(req.id)
        lines.append(
            f"| {req.id} | {_cell(req.text)} | {gate.get(req.id, '–')} | {check.status if check else 'missing'} | "
            f"{_cell(check.quote) if check else ''} |"
        )
    lines.append("")

    gaps = best.judgement.real_gaps
    lines += ["## What no rewording can fix", ""]
    lines += [f"- {w.issue}" for w in gaps] or ["- Nothing the judge called a real gap."]
    if out.plan.gaps:
        lines.append(f"- Job keywords with no evidence in your toolbox (left out on purpose): {', '.join(out.plan.gaps)}")
    lines.append("")
    open_fixes = best.judgement.fixable
    if open_fixes and out.stop != "PASS":
        lines += ["## Fixable, but not fixed in time", ""]
        lines += [f"- {w.issue}: {w.fix}" for w in open_fixes] + [""]
    if reply.strengths:
        lines += ["## Strengths", "", *[f"- {s}" for s in reply.strengths], ""]

    revised = [it for it in out.iterations if it.fixes]
    if revised:
        lines += ["## Feedback given to the generator", "", "Concrete fixes only; the generator never sees scores.", ""]
        for it in revised:
            lines += [f"Iteration {it.number:02d}:", *[f"- {f}" for f in it.fixes], ""]

    report = best.report
    lines += [
        "## Verification (best iteration)",
        "",
        f"{report.count('ok')} items backed as written, {report.count('repaired')} repaired, {report.count('dropped')} dropped.",
        "",
    ]
    repaired = [i for i in report.items if i.status == "repaired"]
    if repaired:
        lines += ["Reworded by the verifier; check these against your toolbox:", ""]
        for item in repaired:
            lines += [f"- ~~{item.original}~~", f"  → {item.final}", *[f"  - {issue}" for issue in item.issues]]
        lines.append("")
    dropped = [i for i in report.items if i.status == "dropped"]
    if dropped:
        lines += ["Dropped as unsupported:", "", *[f"- {i.original} ({'; '.join(i.issues)})" for i in dropped], ""]
    for warning in report.warnings:
        lines.append(f"- ⚠ {warning}")

    stuffing, ats = best.stuffing, best.ats
    lines += ["## Anti-gaming and ATS checks", ""]
    if stuffing.ok:
        lines.append("- Keyword stuffing (code check): none.")
    else:
        lines.append(f"- Keyword stuffing (code check): {stuffing.level}.")
        lines += [f"  - {f}" for f in stuffing.fixes(config.limits.keyword_max_repeats)]
    if best.rewrote_for_stuffing:
        lines.append("- The draft was rewritten once to remove keyword stuffing.")
    top = ", ".join(f"{t} ×{n}" for t, n in sorted(stuffing.counts.items(), key=lambda kv: -kv[1])[:8])
    lines.append(f"- Job terms per 100 words of prose: {stuffing.density:g}" + (f" ({top})" if top else ""))
    lines.append(f"- Skills listed: {stuffing.skills_count} (limit {config.limits.skills_max_items})")
    lines.append(f"- PDF text readable by an ATS: {'yes' if ats.readable else 'NO'} ({ats.chars} characters)")
    lines.append(f"- Job keywords found in the CV: {ats.keyword_coverage:.0%}")
    if ats.keywords_missing:
        lines.append(f"  - missing: {', '.join(ats.keywords_missing)}")
    lines.append(f"- Job title words in the CV: {ats.title_match:.0%}")
    lines.append(f"- Sections found: {', '.join(ats.sections_present) or 'none'}")
    lines += ["", f"Every line on the page and the claims behind it: `iterations/{best.number:02d}/trace.md`", ""]
    return "\n".join(lines)
