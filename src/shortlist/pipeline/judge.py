"""The judge (PLAN.md §7): an independent recruiter screen of the rendered documents.

Independence: a separate `claude -p` process with its own prompt that sees only
the job description, its parsed must-haves (derived from the JD alone), and the
text extracted from the PDFs, which is what an ATS reads. It never sees the
toolbox, private notes, the generator's reasoning, iteration numbers or earlier
scores. The total is computed in code (`scoring.py`).
"""

from __future__ import annotations

import datetime as dt
import statistics
from typing import Literal

import pydantic

from shortlist import prompts
from shortlist.config import JudgeConfig
from shortlist.job.parse import JobSpec
from shortlist.llm import LLMBackend, structured

from .scoring import STUFFING_PENALTY, Score, combine

STUFFING_LEVELS = list(STUFFING_PENALTY)

Score10 = pydantic.Field(ge=0, le=10)


class Criterion(pydantic.BaseModel):
    evidence: str = pydantic.Field(description="Quote or concrete observation from the document behind the score.")
    score: float = Score10


class CVScores(pydantic.BaseModel):
    must_have_coverage: Criterion
    relevance: Criterion
    impact: Criterion
    keywords: Criterion
    seniority: Criterion
    clarity: Criterion
    overall: Criterion


class LetterScores(pydantic.BaseModel):
    specificity: Criterion
    evidence: Criterion
    tone: Criterion
    concision: Criterion
    no_cliches: Criterion


class MustHaveCheck(pydantic.BaseModel):
    id: str
    quote: str = pydantic.Field(description='Where the CV shows it, quoted; "" if nowhere.')
    status: Literal["shown", "weak", "missing"]


class Weakness(pydantic.BaseModel):
    issue: str
    kind: Literal["fixable", "real_gap"] = pydantic.Field(
        description="fixable: better wording, ordering or emphasis of what's already there could solve it. "
        "real_gap: the candidate lacks it; no rewording can fix it."
    )
    fix: str = pydantic.Field(description='Concrete change for fixable issues; "" for real gaps.')


class JudgeReply(pydantic.BaseModel):
    must_haves: list[MustHaveCheck]
    cv: CVScores
    letter: LetterScores | None = pydantic.Field(description="null when no cover letter is given.")
    stuffing_evidence: str = pydantic.Field(description='Keyword lists or repetition without evidence, quoted; "" if none.')
    stuffing: Literal["none", "mild", "moderate", "heavy"]
    strengths: list[str]
    weaknesses: list[Weakness]
    verdict: Literal["advance", "reject"]


class Judgement(pydantic.BaseModel):
    reply: JudgeReply
    score: Score
    sample_totals: list[float]
    corrections: list[str] = []

    @property
    def total(self) -> float:
        return self.score.total

    @property
    def spread(self) -> float:
        return round(max(self.sample_totals) - min(self.sample_totals), 2)

    @property
    def fixable(self) -> list[Weakness]:
        return [w for w in self.reply.weaknesses if w.kind == "fixable"]

    @property
    def real_gaps(self) -> list[Weakness]:
        return [w for w in self.reply.weaknesses if w.kind == "real_gap"]


def judge_prompt(
    job: JobSpec, jd_text: str, cv_text: str, letter_text: str | None, *, sample: int = 1, today: dt.date | None = None
) -> str:
    # The judge is told to ignore injected environment context, so it gets today's date here (for "present" and recency).
    lines = [f"Today's date: {(today or dt.date.today()).isoformat()}", "", "<job_description>", jd_text.strip(), "</job_description>", "", "Must-haves to check (from the job description):"]
    lines += [f"- {r.id}: {r.text}" for r in job.must_haves] or ["- (none listed; judge from the job description)"]
    lines += ["", "<cv>", cv_text.strip(), "</cv>", ""]
    if letter_text:
        lines += ["<cover_letter>", letter_text.strip(), "</cover_letter>", ""]
    else:
        lines += ["No cover letter was given: set `letter` to null.", ""]
    lines.append("Screen this application.")
    if sample > 1:
        lines.append(f"(Independent screening #{sample}.)")  # varies the request so samples aren't cache hits
    return "\n".join(lines)


def _score(
    reply: JudgeReply, job: JobSpec, *, has_letter: bool, letter_weight: float, detected_stuffing: str = "none"
) -> tuple[Score, list[str]]:
    corrections = []
    statuses = {m.id: m.status for m in reply.must_haves}
    for req in job.must_haves:
        if req.id not in statuses:
            corrections.append(f"{req.id}: not checked by the judge, counted as missing")
    missing = sum(statuses.get(r.id, "missing") == "missing" for r in job.must_haves)
    letter = reply.letter if has_letter else None
    if has_letter and reply.letter is None:
        corrections.append("the judge didn't score the cover letter; the total uses the CV only")
    stuffing = reply.stuffing
    if STUFFING_LEVELS.index(detected_stuffing) > STUFFING_LEVELS.index(stuffing):
        corrections.append(f"keyword stuffing raised from {stuffing} to {detected_stuffing} by the deterministic detector")
        stuffing = detected_stuffing
    score = combine(
        {name: c.score for name, c in reply.cv},
        {name: c.score for name, c in letter} if letter else None,
        letter_weight=letter_weight,
        missing_must_haves=missing,
        stuffing=stuffing,
    )
    return score, corrections


def judge(
    backend: LLMBackend,
    job: JobSpec,
    jd_text: str,
    cv_text: str,
    letter_text: str | None = None,
    *,
    model: str,
    config: JudgeConfig,
    detected_stuffing: str = "none",
) -> Judgement:
    """Screen once, or `config.samples` times and keep the sample with the median total.

    `detected_stuffing` (from the deterministic detector) only raises the penalty in
    code; the judge itself never sees it.
    """
    results = []
    for sample in range(1, max(1, config.samples) + 1):
        reply, _ = structured(
            backend,
            system=prompts.load("judge"),
            prompt=judge_prompt(job, jd_text, cv_text, letter_text, sample=sample),
            output=JudgeReply,
            model=model,
        )
        score, corrections = _score(
            reply, job, has_letter=bool(letter_text), letter_weight=config.letter_weight, detected_stuffing=detected_stuffing
        )
        results.append((score.total, reply, score, corrections))
    totals = [r[0] for r in results]
    median = statistics.median_low(totals)
    _, reply, score, corrections = next(r for r in results if r[0] == median)
    return Judgement(reply=reply, score=score, sample_totals=totals, corrections=corrections)
