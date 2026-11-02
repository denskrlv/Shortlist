"""Answers to the questions application forms ask ("Why us?", "Do you need a visa?").

One call writes every answer from the toolbox claims plus `situation.md`, citing
claim IDs. Then the same fact check and repair as the CV and letter, with each
question's length limit checked in code. An answer that can't be backed is
dropped, and what it would need is listed so you can add it to situation.md.
Answers are saved next to the job's documents, in answers.json and answers.md.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Literal

import pydantic

from shortlist import prompts
from shortlist.applications import ANSWERS_MD, JD_FILE, read_jd, write_json
from shortlist.job.parse import JobSpec
from shortlist.llm import LLMBackend, structured
from shortlist.toolbox.claims import build_claims, situation_claims
from shortlist.toolbox.loader import Toolbox

from .context import JobContext
from .generate import _job_block
from .verify import Item, check, repair

ANSWERS_JSON = "answers.json"
Unit = Literal["words", "chars"]


class Question(pydantic.BaseModel):
    text: str
    limit: int = 150
    unit: Unit = "words"

    def length(self, text: str) -> int:
        return len(text.split()) if self.unit == "words" else len(text)

    @property
    def described_limit(self) -> str:
        return f"at most {self.limit} {'words' if self.unit == 'words' else 'characters'}"

    def overflow(self, text: str) -> str | None:
        """The length problem as an issue for repair, or None when it fits."""
        n = self.length(text)
        return f"too long: {n} {self.unit}, the limit is {self.limit}; shorten it" if n > self.limit else None


class Draft(pydantic.BaseModel):
    id: str
    text: str = pydantic.Field(description='The answer, or "" when nothing can be said honestly.')
    sources: list[str] = pydantic.Field(description="IDs of the claims this answer rests on.")
    missing: list[str] = pydantic.Field(default=[], description="Facts the question asks for that the claims don't give.")


class AnswersReply(pydantic.BaseModel):
    answers: list[Draft]


class Answer(pydantic.BaseModel):
    question: str
    limit: int
    unit: Unit
    text: str  # "" when dropped
    sources: list[str]
    cited: list[str]  # the cited claims' text, so the answer can be checked without the toolbox
    status: Literal["ok", "repaired", "dropped"]
    issues: list[str] = []
    missing: list[str] = []
    written_at: dt.datetime


def answer_context(job: JobSpec, jd_text: str, toolbox: Toolbox) -> JobContext:
    """A job context whose claims include situation.md, which the CV and letter never see."""
    return JobContext(job=job, jd_text=jd_text, toolbox=toolbox, claims=build_claims(toolbox) + situation_claims(toolbox))


def answers_prompt(ctx: JobContext, questions: list[Question]) -> str:
    lines = _job_block(ctx) + ["", "Job description (the only source for facts about the company):", ctx.jd_text[:6000], ""]
    lines.append("## The candidate's situation (work authorization, availability, motivation, salary)")
    lines += [f"- [{c.id}] {c.text}" for c in ctx.claims if c.kind == "situation"] or ["(none given)"]
    situation = ctx.toolbox.situation
    if situation and not situation.is_draft:
        lines += [f"Private note (guidance only, never write it): {n}" for n in situation.body.private_notes]
    lines.append("\n## The candidate's experience")
    source = None
    for claim in ctx.claims:
        if claim.kind == "situation":
            continue
        if claim.source != source:
            source = claim.source
            lines.append(f"### {source}")
        lines.append(f"- [{claim.id}] {claim.text}")
    lines += ["", "## Questions"]
    lines += [f"- q{i}: {q.text} ({q.described_limit})" for i, q in enumerate(questions, 1)]
    return "\n".join(lines)


def answer_questions(
    backend: LLMBackend,
    ctx: JobContext,
    questions: list[Question],
    *,
    model: str,
    verifier_model: str,
    effort: str = "",
) -> list[Answer]:
    reply, _ = structured(
        backend, system=prompts.load("answer"), prompt=answers_prompt(ctx, questions), output=AnswersReply, model=model, effort=effort
    )  # fmt: skip
    drafts = {d.id: d for d in reply.answers}
    by_id = {f"q{i}": q for i, q in enumerate(questions, 1)}

    def review(items: list[Item]) -> None:
        if not items:
            return
        check(backend, items, ctx, model=verifier_model)
        for item in items:
            if problem := by_id[item.id].overflow(item.text):
                item.issues.append(problem)

    items = [Item(i, "answer", d.text.strip(), list(d.sources)) for i in by_id if (d := drafts.get(i)) and d.text.strip()]
    review(items)
    failing = [i for i in items if i.issues]
    retried: dict[str, Item] = {}
    if failing:
        fixes = repair(backend, failing, ctx, model=model, effort=effort)
        retry = [Item(i.id, "answer", f.text.strip(), list(f.sources)) for i in failing if (f := fixes.get(i.id)) and f.text.strip()]
        review(retry)
        retried = {i.id: i for i in retry}

    written_at = dt.datetime.now().replace(microsecond=0)
    items_by_id = {i.id: i for i in items}
    answers = []
    for qid, question in by_id.items():
        draft, item = drafts.get(qid), items_by_id.get(qid)
        missing = draft.missing if draft else []
        text, sources, status, issues = "", [], "dropped", []
        if item is None:
            issues = ["no answer: the claims don't cover this question"]
        elif not item.issues:
            text, sources, status = item.text, item.sources, "ok"
        else:
            again = retried.get(qid)
            # A repaired answer that is backed but still too long is kept: trim it by hand rather than lose it.
            left = [x for x in again.issues if x != question.overflow(again.text)] if again else None
            if again is not None and not left:
                text, sources, status = again.text, again.sources, "repaired"
                issues = item.issues + again.issues
            else:
                issues = item.issues + ([f"after repair: {'; '.join(again.issues)}"] if again else ["repair dropped it"])
        cited = [ctx.claims_by_id[s].text for s in sources if s in ctx.claims_by_id]
        answers.append(
            Answer(
                question=question.text, limit=question.limit, unit=question.unit, text=text, sources=sources, cited=cited,
                status=status, issues=issues, missing=missing, written_at=written_at,
            )  # fmt: skip
        )
    return answers


# --- storage ---------------------------------------------------------------------


def load_answers(folder: Path) -> list[Answer]:
    path = folder / ANSWERS_JSON
    if not path.exists():
        return []
    return [Answer.model_validate(a) for a in json.loads(path.read_text(encoding="utf-8"))["answers"]]


def _key(question: str) -> str:
    return " ".join(question.lower().split())


def save_answers(folder: Path, new: list[Answer], *, title: str) -> list[Answer]:
    """Add answers to the job's folder; asking the same question again replaces its answer."""
    replaced = {_key(a.question) for a in new}
    answers = [a for a in load_answers(folder) if _key(a.question) not in replaced] + new
    write_json(folder / ANSWERS_JSON, {"answers": [a.model_dump(mode="json") for a in answers]})
    (folder / ANSWERS_MD).write_text(answers_markdown(answers, title=title), encoding="utf-8")
    return answers


def answers_markdown(answers: list[Answer], *, title: str) -> str:
    lines = [f"# Answers: {title}", ""]
    for a in answers:
        lines += [f"## {a.question}", ""]
        lines += [a.text if a.text else "_No answer: nothing in the toolbox backs one._", ""]
        lines.append(f"_{a.status}, {a.written_at:%Y-%m-%d %H:%M}, limit {a.limit} {a.unit}_")
        lines += [f"- `{s}` {t}" for s, t in zip(a.sources, a.cited)]
        lines += [f"- missing: {m}" for m in a.missing]
        lines += [f"- issue: {i}" for i in a.issues]
        lines.append("")
    return "\n".join(lines)


def answer_job(
    backend: LLMBackend,
    toolbox: Toolbox,
    folder: Path,
    questions: list[Question],
    *,
    model: str,
    verifier_model: str,
    effort: str = "",
) -> list[Answer]:
    """Answer questions for the job saved in `folder` (its jd.md and job.json) and save them there."""
    job_path = folder / "job.json"
    if not job_path.exists() or not (folder / JD_FILE).exists():
        raise FileNotFoundError(f"{folder} has no job.json and jd.md to answer from")
    job = JobSpec.model_validate_json(job_path.read_text(encoding="utf-8"))
    ctx = answer_context(job, read_jd(folder / JD_FILE), toolbox)
    answers = answer_questions(backend, ctx, questions, model=model, verifier_model=verifier_model, effort=effort)
    save_answers(folder, answers, title=f"{job.title} at {job.company}")
    return answers
