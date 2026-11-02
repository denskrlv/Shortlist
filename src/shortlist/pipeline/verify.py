"""Verify (PLAN.md §6 step 7): the no-fabrication gate before anything is rendered.

Deterministic checks first (cited IDs exist and belong to the entry, numbers
trace to the cited claims, leadership verbs are backed, skills are known), then
an independent LLM fact check per item. Failing items get one repair attempt and
are dropped if they still fail. Nothing unsupported reaches the PDF.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

import pydantic

from shortlist import prompts
from shortlist.llm import LLMBackend, structured

from .context import JobContext
from .generate import Bullet, CVContent, EntryContent, LETTER_MAX_WORDS, LetterContent, SkillGroup

ItemKind = Literal["headline", "summary", "bullet", "paragraph", "answer"]
# Items that may also state facts about the company or role, from the job description.
_ABOUT_THE_JOB = ("paragraph", "headline", "answer")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_LEAD = re.compile(r"\b(led|lead|leading|managed|manage|managing|mentored|supervised|headed|directed|spearheaded|oversaw)\b", re.I)
_LEAD_ROLE = re.compile(r"\b(lead|manager|head|director|principal|owner|founder|supervisor)\b", re.I)


@dataclass
class Item:
    id: str
    kind: ItemKind
    text: str
    sources: list[str]
    slug: str | None = None
    issues: list[str] = field(default_factory=list)


class ItemResult(pydantic.BaseModel):
    id: str
    kind: ItemKind
    original: str
    final: str | None  # None when dropped
    sources: list[str]
    status: Literal["ok", "repaired", "dropped"]
    issues: list[str] = []


class VerifyReport(pydantic.BaseModel):
    items: list[ItemResult]
    skills_removed: list[str] = []
    warnings: list[str] = []

    def count(self, status: str) -> int:
        return sum(i.status == status for i in self.items)


# --- items -----------------------------------------------------------------------


def items_of(cv: CVContent, letter: LetterContent) -> list[Item]:
    items = [Item("cv:headline", "headline", cv.headline, [])]
    if cv.summary:
        items.append(Item("cv:summary", "summary", cv.summary.text, list(cv.summary.sources)))
    for entry in cv.entries:
        for i, b in enumerate(entry.bullets):
            items.append(Item(f"cv:{entry.slug}:{i}", "bullet", b.text, list(b.sources), slug=entry.slug))
    for i, p in enumerate(letter.paragraphs):
        items.append(Item(f"letter:{i}", "paragraph", p.text, list(p.sources)))
    return items


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _lead_family(word: str) -> str:
    word = word.lower()
    if word in ("led", "lead", "leading"):
        return "lead"
    return word.removesuffix("ing").removesuffix("ed").removesuffix("e")


def _role_text(ctx: JobContext, slug: str | None) -> str:
    file = ctx.file(slug) if slug else None
    if file is None:
        return ""
    return " ".join(str(getattr(file.data, key, "") or "") for key in ("title", "role"))


def deterministic_issues(item: Item, ctx: JobContext) -> list[str]:
    issues = []
    unknown = [s for s in item.sources if s not in ctx.claims_by_id]
    if unknown:
        issues.append(f"cites unknown claim IDs {', '.join(unknown)}")
    cited = [ctx.claims_by_id[s] for s in item.sources if s in ctx.claims_by_id]

    if item.kind == "bullet":
        if not cited:
            issues.append("cites no valid claim")
        elif not any(c.source == item.slug for c in cited):
            issues.append(f"cites no claim from {item.slug}")
    if item.kind == "summary" and not cited:
        issues.append("cites no valid claim")

    allowed = set().union(*(_numbers(c.text) for c in cited)) if cited else set()
    if item.slug:  # the entry's own facts (role, dates) may be restated, e.g. "a 3-person team"
        allowed |= set().union(set(), *(_numbers(c.text) for c in ctx.claims_for(item.slug) if c.kind != "highlight"))
    if item.kind in _ABOUT_THE_JOB:
        allowed |= _numbers(ctx.jd_text)
    if extra := sorted(_numbers(item.text) - allowed):
        issues.append(f"number(s) {', '.join(extra)} not in the cited claims")

    claimed = {_lead_family(m.group(0)) for c in cited for m in _LEAD.finditer(c.text)}
    for verb in sorted({m.group(0).lower() for m in _LEAD.finditer(item.text)}):
        backed = _lead_family(verb) in claimed or _LEAD_ROLE.search(_role_text(ctx, item.slug))
        if not backed:
            issues.append(f"'{verb}' isn't backed by the claims or the role")
    return issues


# --- LLM fact check --------------------------------------------------------------


class Verdict(pydantic.BaseModel):
    id: str
    status: Literal["supported", "overstated", "unsupported"]
    reason: str


class VerifierReply(pydantic.BaseModel):
    verdicts: list[Verdict]


def _verify_prompt(items: list[Item], ctx: JobContext) -> str:
    profile = ctx.toolbox.profile.data
    lines = [f"Candidate's own headlines: {' | '.join(profile.headlines) or '(none)'}"]
    lines += ["Candidate's roles and projects:"]
    lines += [f"- {c.text}" for c in ctx.claims if c.kind in ("role", "project", "degree")]
    if any(i.kind in _ABOUT_THE_JOB for i in items):
        lines += ["", "Job description (source for statements about the company or role):", ctx.jd_text[:6000]]
    lines += ["", "Items to check:"]
    for item in items:
        lines.append(f"\n### {item.id} ({item.kind}{f', from {item.slug}' if item.slug else ''})")
        if role := _role_text(ctx, item.slug):
            lines.append(f"Candidate's role there: {role}")
        lines.append(f"Text: {item.text}")
        cited = [ctx.claims_by_id[s] for s in item.sources if s in ctx.claims_by_id]
        lines += [f"Cited claim: {c.text}" for c in cited] or ["Cited claims: none"]
    lines += ["", "Return one verdict per item ID."]
    return "\n".join(lines)


def llm_check(backend: LLMBackend, items: list[Item], ctx: JobContext, *, model: str) -> dict[str, Verdict]:
    if not items:
        return {}
    reply, _ = structured(backend, system=prompts.load("verify"), prompt=_verify_prompt(items, ctx), output=VerifierReply, model=model)
    return {v.id: v for v in reply.verdicts}


def check(backend: LLMBackend, items: list[Item], ctx: JobContext, *, model: str) -> None:
    """Fill `item.issues` from both the deterministic rules and the LLM verifier."""
    for item in items:
        item.issues = deterministic_issues(item, ctx)
    verdicts = llm_check(backend, items, ctx, model=model)
    for item in items:
        verdict = verdicts.get(item.id)
        if verdict is None:
            item.issues.append("the verifier returned no verdict")
        elif verdict.status != "supported":
            item.issues.append(f"{verdict.status}: {verdict.reason}")


# --- repair ----------------------------------------------------------------------


class Repaired(pydantic.BaseModel):
    id: str
    text: str = pydantic.Field(description='Rewritten text, or "" to drop the item.')
    sources: list[str]


class RepairReply(pydantic.BaseModel):
    items: list[Repaired]


def _repair_prompt(items: list[Item], ctx: JobContext) -> str:
    lines = ["Rewrite each item so that every statement is fully supported, or drop it.", ""]
    for item in items:
        lines.append(f"### {item.id} ({item.kind}{f', from {item.slug}' if item.slug else ''})")
        lines.append(f"Text: {item.text}")
        lines += [f"Problem: {issue}" for issue in item.issues]
        pool = ctx.claims_for(item.slug) if item.slug else ctx.claims
        lines += [f"- [{c.id}] {c.text}" for c in pool] or ["(no claims available)"]
        lines.append("")
    if any(i.kind in _ABOUT_THE_JOB for i in items):
        lines += ["Job description (for company facts):", ctx.jd_text[:6000]]
    return "\n".join(lines)


def repair(backend: LLMBackend, items: list[Item], ctx: JobContext, *, model: str, effort: str = "") -> dict[str, Repaired]:
    prompt = _repair_prompt(items, ctx)
    reply, _ = structured(backend, system=prompts.load("repair"), prompt=prompt, output=RepairReply, model=model, effort=effort)
    return {r.id: r for r in reply.items}


# --- the whole step --------------------------------------------------------------


def verify_and_repair(
    backend: LLMBackend,
    ctx: JobContext,
    cv: CVContent,
    letter: LetterContent,
    *,
    verifier_model: str,
    repair_model: str,
    repair_effort: str = "",
) -> tuple[CVContent, LetterContent, VerifyReport]:
    vocabulary = ctx.skill_vocabulary()
    skills, removed = [], []
    for group in cv.skills:
        known = [vocabulary[i.strip().lower()] for i in group.items if i.strip().lower() in vocabulary]
        removed += [i for i in group.items if i.strip().lower() not in vocabulary]
        if known:
            skills.append(SkillGroup(label=group.label, items=known))

    items = items_of(cv, letter)
    check(backend, items, ctx, model=verifier_model)
    failing = [i for i in items if i.issues]
    results: dict[str, ItemResult] = {
        i.id: ItemResult(id=i.id, kind=i.kind, original=i.text, final=i.text, sources=i.sources, status="ok")
        for i in items
        if not i.issues
    }

    if failing:
        fixes = repair(backend, failing, ctx, model=repair_model, effort=repair_effort)
        retry = []
        for item in failing:
            fix = fixes.get(item.id)
            if fix and fix.text.strip():
                retry.append(Item(item.id, item.kind, fix.text.strip(), list(fix.sources), item.slug))
        check(backend, retry, ctx, model=verifier_model)
        retried = {i.id: i for i in retry}
        for item in failing:
            again = retried.get(item.id)
            if again is not None and not again.issues:
                results[item.id] = ItemResult(
                    id=item.id, kind=item.kind, original=item.text, final=again.text, sources=again.sources,
                    status="repaired", issues=item.issues,
                )
            else:
                issues = item.issues + ([f"after repair: {'; '.join(again.issues)}"] if again else ["repair dropped it"])
                results[item.id] = ItemResult(
                    id=item.id, kind=item.kind, original=item.text, final=None, sources=item.sources,
                    status="dropped", issues=issues,
                )

    ordered = [results[i.id] for i in items]
    cv, letter = _apply(cv, letter, results, skills, ctx)
    warnings = []
    if letter.words > LETTER_MAX_WORDS:
        warnings.append(f"cover letter has {letter.words} words (limit {LETTER_MAX_WORDS})")
    if len(letter.paragraphs) < 2:
        warnings.append("cover letter has fewer than 2 paragraphs left after verification")
    return cv, letter, VerifyReport(items=ordered, skills_removed=removed, warnings=warnings)


def _apply(
    cv: CVContent, letter: LetterContent, results: dict[str, ItemResult], skills: list[SkillGroup], ctx: JobContext
) -> tuple[CVContent, LetterContent]:
    def kept(item_id: str) -> Bullet | None:
        r = results[item_id]
        return Bullet(text=r.final, sources=r.sources) if r.final is not None else None

    headline = kept("cv:headline")
    profile_headlines = ctx.toolbox.profile.data.headlines
    entries = []
    for entry in cv.entries:
        bullets = [b for i in range(len(entry.bullets)) if (b := kept(f"cv:{entry.slug}:{i}"))]
        entries.append(EntryContent(slug=entry.slug, bullets=bullets))
    new_cv = CVContent(
        headline=headline.text if headline else (profile_headlines[0] if profile_headlines else ""),
        summary=kept("cv:summary") if cv.summary else None,
        entries=entries,
        skills=skills,
    )
    paragraphs = [p for i in range(len(letter.paragraphs)) if (p := kept(f"letter:{i}"))]
    return new_cv, LetterContent(greeting=letter.greeting, paragraphs=paragraphs, closing=letter.closing)
