"""Select (PLAN.md §6 step 4): decide what goes on the CV before anything is written.

Experience and education are always included (an honest timeline); the selector
picks projects, orders claims by relevance, chooses skills, and maps JD keywords
to evidence. Everything it returns is checked against the toolbox in code.
"""

from __future__ import annotations

import pydantic

from shortlist import prompts
from shortlist.llm import LLMBackend, structured

from .context import JobContext

MAX_PROJECTS = 4


class SelectedEntry(pydantic.BaseModel):
    slug: str
    claim_ids: list[str] = pydantic.Field(description="Claims to use, most relevant first.")


class KeywordEvidence(pydantic.BaseModel):
    keyword: str
    claim_ids: list[str]


class SelectionReply(pydantic.BaseModel):
    emphasis: str = pydantic.Field(description="The angle to pitch, one sentence.")
    entries: list[SelectedEntry] = pydantic.Field(description="Experience, chosen projects and education.")
    projects: list[str] = pydantic.Field(description="Project slugs to include, most relevant first.")
    skills: list[str]
    keywords: list[KeywordEvidence]
    gaps: list[str] = pydantic.Field(description="JD keywords or requirements with no evidence.")


class SelectionPlan(pydantic.BaseModel):
    emphasis: str
    experience: list[SelectedEntry]
    projects: list[SelectedEntry]
    education: list[SelectedEntry]
    skills: list[str]
    keywords: list[KeywordEvidence]  # allowed: each has evidence
    gaps: list[str]
    corrections: list[str] = []

    def entries(self) -> list[SelectedEntry]:
        return self.experience + self.projects + self.education

    def entry(self, slug: str) -> SelectedEntry | None:
        return next((e for e in self.entries() if e.slug == slug), None)

    @property
    def allowed_keywords(self) -> list[str]:
        return [k.keyword for k in self.keywords]


def _prompt(ctx: JobContext, skills_max: int, page_limit: int) -> str:
    job = ctx.job
    lines = [f"Job: {job.title} at {job.company} ({job.seniority})", f"Page limit: {page_limit}", "", "Requirements:"]
    lines += [f"- {r.id} (must-have): {r.text}" for r in job.must_haves]
    lines += [f"- {r.id} (nice-to-have): {r.text}" for r in job.nice_to_haves]
    lines += ["", f"JD keywords: {', '.join(job.keywords)}"]
    if ctx.coverage:
        lines += ["", "Fit check (which claims cover which requirement):"]
        lines += [f"- {a.requirement_id}: {a.status} {a.claim_ids}" for a in ctx.coverage.assessments]
    lines += ["", "Toolbox (claims grouped by file):"]
    for group, files in (("experience", ctx.experience), ("project", ctx.projects), ("education", ctx.education)):
        for file in files:
            angles = "; ".join(f"{k}: {v}" for k, v in file.body.angles.items())
            lines.append(f"\n## {file.slug} ({group}){f' angles: {angles}' if angles else ''}")
            lines += [f"- [{c.id}] {c.text}" for c in ctx.claims_for(file.slug)]
    lines += ["", f"Skills you may list (limit {skills_max}): {', '.join(ctx.skill_vocabulary().values())}"]
    lines += ["", "Make the selection."]
    return "\n".join(lines)


def select(backend: LLMBackend, ctx: JobContext, *, model: str, skills_max: int, page_limit: int) -> SelectionPlan:
    prompt = _prompt(ctx, skills_max, page_limit)
    reply, _ = structured(backend, system=prompts.load("select"), prompt=prompt, output=SelectionReply, model=model)
    return validate_selection(reply, ctx, skills_max=skills_max)


def validate_selection(reply: SelectionReply, ctx: JobContext, *, skills_max: int) -> SelectionPlan:
    corrections: list[str] = []
    chosen = {e.slug.removesuffix(".md"): e for e in reply.entries}

    def entry_for(slug: str) -> SelectedEntry:
        own = {c.id for c in ctx.claims_for(slug)}
        picked = chosen.get(slug)
        ids = [cid for cid in (picked.claim_ids if picked else []) if cid in own]
        if picked and (bad := [cid for cid in picked.claim_ids if cid not in own]):
            corrections.append(f"{slug}: dropped claim IDs not in this file: {', '.join(bad)}")
        # Highlights the selector didn't rank still exist; they go last so trimming removes them first.
        ids += [c.id for c in ctx.claims_for(slug) if c.kind == "highlight" and c.id not in ids and not picked]
        return SelectedEntry(slug=slug, claim_ids=ids)

    project_slugs = {f.slug for f in ctx.projects}
    projects = []
    for slug in reply.projects:
        slug = slug.removesuffix(".md")
        if slug not in project_slugs:
            corrections.append(f"unknown or unreviewed project {slug!r} dropped")
        elif slug not in [p.slug for p in projects]:
            projects.append(entry_for(slug))
    if len(projects) > MAX_PROJECTS:
        corrections.append(f"kept the first {MAX_PROJECTS} of {len(projects)} projects")
        projects = projects[:MAX_PROJECTS]

    vocabulary = ctx.skill_vocabulary()
    skills: list[str] = []
    for name in reply.skills:
        known = vocabulary.get(name.strip().lower())
        if known is None:
            corrections.append(f"skill {name!r} is not in skills.md or any stack; dropped")
        elif known not in skills:
            skills.append(known)
    if len(skills) > skills_max:
        corrections.append(f"kept the first {skills_max} of {len(skills)} skills")
        skills = skills[:skills_max]

    keywords, gaps = [], list(reply.gaps)
    for k in reply.keywords:
        ids = [cid for cid in k.claim_ids if cid in ctx.claims_by_id]
        if ids:
            keywords.append(KeywordEvidence(keyword=k.keyword, claim_ids=ids))
        else:
            corrections.append(f"keyword {k.keyword!r} has no valid evidence; moved to gaps")
            gaps.append(k.keyword)

    return SelectionPlan(
        emphasis=reply.emphasis,
        experience=[entry_for(f.slug) for f in ctx.experience],
        projects=projects,
        education=[entry_for(f.slug) for f in ctx.education],
        skills=skills,
        keywords=keywords,
        gaps=gaps,
        corrections=corrections,
    )
