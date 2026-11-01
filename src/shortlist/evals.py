"""End-to-end evals (PLAN.md §14): run real job descriptions through gate → apply and check the outcomes.

A suite is a folder with `expected.yaml` and the job descriptions it names:

    cases:
      - id: strong-1
        jd: jobs/strong-1.md
        expect: {gate: pass, recommendation: [GO], min_score: 7.5, max_iterations: 4}
      - id: dealbreaker
        jd: jobs/onsite-munich.md
        expect: {gate: stop, stopped_by: dealbreaker}

Expectations are about *your* toolbox, so a suite is personal data like the
toolbox itself. Every case also checks that nothing unsupported is on the
final page (deterministic re-check of the best iteration).
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import pydantic
import yaml

from shortlist.config import Config
from shortlist.job.ingest import ingest
from shortlist.llm import LLMBackend
from shortlist.pipeline.apply import ApplyOutput, run_apply
from shortlist.pipeline.context import JobContext
from shortlist.pipeline.run import GatedJob, gate_job
from shortlist.pipeline.verify import deterministic_issues, items_of
from shortlist.toolbox.loader import Toolbox
from shortlist.tracker import Tracker

EXPECTED_FILE = "expected.yaml"


class Expect(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    gate: Literal["pass", "stop"]
    stopped_by: Literal["dealbreaker", "coverage"] | None = None  # dealbreaker = deterministic, no LLM call
    recommendation: list[Literal["GO", "STRETCH", "NO-GO"]] | None = None  # any of these
    min_score: float | None = None
    max_score: float | None = None
    max_iterations: int | None = None
    real_gaps: bool | None = None  # true: the report must name at least one gap no rewording can fix
    unsupported_claims: int = 0  # on the final page


class Case(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    id: str
    jd: str  # file path relative to the suite, or a URL
    note: str = ""
    expect: Expect


class Suite(pydantic.BaseModel):
    cases: list[Case]


def load_suite(folder: Path) -> Suite:
    path = folder / EXPECTED_FILE
    if not path.exists():
        raise FileNotFoundError(f"No {EXPECTED_FILE} in {folder}")
    return Suite.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


@dataclass
class CaseResult:
    case: Case
    gated: GatedJob | None = None
    out: ApplyOutput | None = None
    checks: list[Check] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and all(c.ok for c in self.checks)


def unsupported_on_page(ctx: JobContext, out: ApplyOutput) -> list[str]:
    """Items of the output iteration that fail the deterministic checks (they should all pass)."""
    best = out.best
    return [f"{item.text} ({'; '.join(issues)})" for item in items_of(best.cv, best.letter) if (issues := deterministic_issues(item, ctx))]


def check_case(case: Case, gated: GatedJob, out: ApplyOutput | None, ctx: JobContext | None) -> list[Check]:
    expect, result = case.expect, gated.result
    checks = [Check("gate", (expect.gate == "pass") == result.passed, "passed" if result.passed else "; ".join(result.reasons))]
    if expect.stopped_by and not result.passed:
        by = "dealbreaker" if result.coverage is None else "coverage"
        checks.append(Check("stopped by", by == expect.stopped_by, by))
    if out is None or ctx is None:
        if expect.gate == "pass" and result.passed:
            checks.append(Check("apply", False, "no apply output"))
        return checks
    best = out.best
    if expect.recommendation:
        checks.append(Check("recommendation", out.recommendation in expect.recommendation, out.recommendation))
    if expect.min_score is not None:
        checks.append(Check(f"score ≥ {expect.min_score:g}", best.total >= expect.min_score, f"{best.total:.2f}"))
    if expect.max_score is not None:
        checks.append(Check(f"score ≤ {expect.max_score:g}", best.total <= expect.max_score, f"{best.total:.2f}"))
    if expect.max_iterations is not None:
        n = len(out.iterations)
        checks.append(Check(f"≤ {expect.max_iterations} iterations", n <= expect.max_iterations, f"{n} ({out.stop})"))
    if expect.real_gaps:
        gaps = best.judgement.real_gaps
        checks.append(Check("real gaps reported", bool(gaps), "; ".join(g.issue for g in gaps) or "none"))
    unsupported = unsupported_on_page(ctx, out)
    checks.append(
        Check(f"≤ {expect.unsupported_claims} unsupported on the page", len(unsupported) <= expect.unsupported_claims, "; ".join(unsupported) or "0")
    )
    return checks


def run_case(
    backend: LLMBackend,
    config: Config,
    toolbox: Toolbox,
    case: Case,
    suite: Path,
    *,
    tracker: Tracker | None = None,
    on_step: Callable[[str], None] = lambda _: None,
) -> CaseResult:
    """Exactly what `shortlist apply <jd>` does (no --force), then the checks."""
    result = CaseResult(case)
    source = case.jd if case.jd.startswith(("http://", "https://")) else str(suite / case.jd)
    on_step(f"{case.id}: reading the job description…")
    jd = ingest(source)
    gated = gate_job(backend, config, toolbox, jd, on_step=lambda m: on_step(f"{case.id}: {m}"))
    result.gated = gated
    ctx = None
    if gated.result.passed:
        ctx = JobContext(job=gated.job, jd_text=jd.text, toolbox=toolbox, coverage=gated.result.coverage)
        result.out = run_apply(backend, ctx, gated.folder, config, on_step=lambda m: on_step(f"{case.id}: {m}"))
    if tracker is not None:
        if result.out is not None:
            tracker.record_apply(gated.job, jd, gated.folder, gated.result, result.out, config)
        else:
            tracker.record_gate(gated.job, jd, gated.folder, gated.result)
    result.checks = check_case(case, gated, result.out, ctx)
    return result


def _shown(path: Path, root: Path) -> str:
    return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)


def summary_markdown(results: list[CaseResult], config: Config, *, started: dt.datetime) -> str:
    passed = sum(r.ok for r in results)
    lines = [
        f"# Eval run {started:%Y-%m-%d %H:%M}",
        "",
        f"**{passed} of {len(results)} cases met every expectation.**",
        "",
        f"Models: generator {config.models.generator}, judge {config.models.judge}. "
        f"Threshold {config.loop.threshold:g}, at most {config.loop.max_iterations} iterations.",
        "",
        "| case | job | gate | outcome | score | iterations | result |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        g, out = r.gated, r.out
        job = f"{g.job.title} at {g.job.company}" if g else "–"
        gate = "–" if g is None else "pass" if g.result.passed else "stop"
        outcome = out.recommendation if out else ("GATED" if g else "error")
        score = f"{out.best.total:.2f}" if out else "–"
        iterations = f"{len(out.iterations)} ({out.stop})" if out else "–"
        lines.append(f"| {r.case.id} | {job} | {gate} | {outcome} | {score} | {iterations} | {'✅' if r.ok else '❌'} |")
    lines.append("")
    for r in results:
        lines += [f"## {r.case.id} {'✅' if r.ok else '❌'}", ""]
        if r.case.note:
            lines += [f"_{r.case.note}_", ""]
        if r.error:
            lines += [f"- Error: {r.error}", ""]
            continue
        lines += [f"- {'✓' if c.ok else '✗'} **{c.name}**: {c.detail}" for c in r.checks]
        if r.gated:
            folder = _shown(r.gated.folder, config.root)
            if r.out:
                report = r.out.best.report
                lines += [
                    f"- Verification: {report.count('ok')} backed, {report.count('repaired')} repaired, {report.count('dropped')} dropped.",
                    f"- Manual review: read every line next to its claims in `{folder}/iterations/{r.out.best.number:02d}/trace.md`, "
                    f"and the report in `{folder}/report.md`.",
                ]
            else:
                lines.append(f"- Folder: `{folder}`")
        lines.append("")
    return "\n".join(lines)


def results_json(results: list[CaseResult]) -> list[dict]:
    rows = []
    for r in results:
        out = r.out
        rows.append(
            {
                "id": r.case.id,
                "ok": r.ok,
                "error": r.error,
                "gate": None if r.gated is None else r.gated.result.passed,
                "recommendation": out.recommendation if out else None,
                "score": out.best.total if out else None,
                "history": [i.total for i in out.iterations] if out else [],
                "stop": out.stop if out else None,
                "folder": str(r.gated.folder) if r.gated else None,
                "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in r.checks],
            }
        )
    return rows


def write_results(results: list[CaseResult], config: Config, suite: Path, *, started: dt.datetime) -> Path:
    folder = suite / "results" / f"{started:%Y-%m-%d-%H%M%S}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "summary.md").write_text(summary_markdown(results, config, started=started), encoding="utf-8")
    (folder / "results.json").write_text(json.dumps(results_json(results), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return folder
