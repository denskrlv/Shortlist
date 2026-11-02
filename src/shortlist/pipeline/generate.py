"""Generate (PLAN.md §6 step 5): CV and cover-letter content from selected claims only.

The LLM writes bullets and paragraphs, each citing the claim IDs it rests on.
Names, employers, titles, dates, degrees and contact details never pass through
the LLM: `build_cv` copies them from the toolbox.
"""

from __future__ import annotations

import datetime as dt
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import pydantic

from shortlist import prompts
from shortlist.llm import LLMBackend, structured
from shortlist.toolbox.models import Education, Experience, Project

from .context import JobContext
from .select import SelectionPlan

LETTER_MAX_WORDS = 350


class Bullet(pydantic.BaseModel):
    text: str
    sources: list[str] = pydantic.Field(description="IDs of the claims this text rests on.")


class EntryContent(pydantic.BaseModel):
    slug: str
    bullets: list[Bullet]


class SkillGroup(pydantic.BaseModel):
    label: str
    items: list[str]


class CVContent(pydantic.BaseModel):
    headline: str
    summary: Bullet | None = None
    entries: list[EntryContent]
    skills: list[SkillGroup]

    def entry(self, slug: str) -> EntryContent | None:
        return next((e for e in self.entries if e.slug == slug), None)


class LetterContent(pydantic.BaseModel):
    greeting: str
    paragraphs: list[Bullet]
    closing: str

    @property
    def words(self) -> int:
        return sum(len(p.text.split()) for p in self.paragraphs)


# --- prompts ---------------------------------------------------------------------


def _job_block(ctx: JobContext) -> list[str]:
    job = ctx.job
    lines = [f"Job: {job.title} at {job.company} ({job.seniority}, {job.location or 'location not stated'})"]
    lines += [f"Must-haves: {'; '.join(r.text for r in job.must_haves)}"]
    if job.nice_to_haves:
        lines += [f"Nice-to-haves: {'; '.join(r.text for r in job.nice_to_haves)}"]
    lines += [f"Responsibilities: {'; '.join(job.responsibilities)}", f"Tone: {job.tone}"]
    return lines


def _evidence_block(ctx: JobContext, plan: SelectionPlan) -> list[str]:
    lines = [f"Emphasis: {plan.emphasis}"]
    if plan.keywords:
        lines.append(f"Keywords you may use (each has evidence): {', '.join(plan.allowed_keywords)}")
    if plan.gaps:
        lines.append(f"Gaps (never claim these): {', '.join(plan.gaps)}")
    for section, entries in (("Experience", plan.experience), ("Projects", plan.projects), ("Education", plan.education)):
        for entry in entries:
            file = ctx.file(entry.slug)
            facts = [c for c in ctx.claims_for(entry.slug) if c.kind != "highlight"]
            lines.append(f"\n## {entry.slug} ({section})")
            lines += [f"Fact: {c.text} [{c.id}]" for c in facts]
            lines += [f"- [{cid}] {ctx.claims_by_id[cid].text}" for cid in entry.claim_ids if ctx.claims_by_id[cid].kind == "highlight"]
            if file and file.body.private_notes:
                lines += [f"Private note (guidance only, never write it): {n}" for n in file.body.private_notes]
    skills = [c for c in ctx.claims if c.kind in ("skill", "language", "certification")]
    if skills:
        lines.append("\n## Skills and languages")
        lines += [f"- [{c.id}] {c.text}" for c in skills]
    return lines


def _revision_block(previous: pydantic.BaseModel | None, fixes: list[str] | None) -> list[str]:
    lines = []
    if previous is not None:
        lines += ["", "Your previous draft (revise it: keep what works, change what the fixes below ask for):", previous.model_dump_json()]
    if fixes:
        lines += ["", "Fix these problems from the last review:"] + [f"- {f}" for f in fixes]
    return lines


def cv_prompt(
    ctx: JobContext, plan: SelectionPlan, fixes: list[str] | None = None, previous: CVContent | None = None, *, page_limit: int = 1
) -> str:
    profile = ctx.toolbox.profile.data
    lines = _job_block(ctx) + [""]
    if profile.headlines:
        lines.append(f"Headlines the candidate uses: {' | '.join(profile.headlines)}")
    lines += _evidence_block(ctx, plan)
    lines += ["", f"Skills to list (group them; use only these names): {', '.join(plan.skills)}"]
    lines += _revision_block(previous, fixes)
    lines += ["", f"Write the CV content to fit {page_limit} page(s)."]
    return "\n".join(lines)


def letter_prompt(
    ctx: JobContext, plan: SelectionPlan, fixes: list[str] | None = None, previous: LetterContent | None = None
) -> str:
    lines = _job_block(ctx) + ["", "Job description (for company facts only):", ctx.jd_text[:6000], ""]
    lines += _evidence_block(ctx, plan)
    lines += _revision_block(previous, fixes)
    lines += ["", f"Write the cover letter body, at most {LETTER_MAX_WORDS} words."]
    return "\n".join(lines)


def generate(
    backend: LLMBackend,
    ctx: JobContext,
    plan: SelectionPlan,
    *,
    model: str,
    effort: str = "",
    fixes: list[str] | None = None,
    previous: tuple[CVContent, LetterContent] | None = None,
    page_limit: int = 1,
) -> tuple[CVContent, LetterContent]:
    """Write the CV and the letter in parallel (two independent claude -p calls).

    With `previous`, each call revises its earlier draft (the one that was judged)
    against `fixes`, instead of starting over.
    """
    prev_cv, prev_letter = previous or (None, None)

    def cv() -> CVContent:
        prompt = cv_prompt(ctx, plan, fixes, prev_cv, page_limit=page_limit)
        return structured(backend, system=prompts.load("generate_cv"), prompt=prompt, output=CVContent, model=model, effort=effort)[0]

    def letter() -> LetterContent:
        prompt = letter_prompt(ctx, plan, fixes, prev_letter)
        return structured(backend, system=prompts.load("generate_letter"), prompt=prompt, output=LetterContent, model=model, effort=effort)[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        cv_future, letter_future = pool.submit(cv), pool.submit(letter)
        return cv_future.result(), letter_future.result()


# --- assembly (code only) --------------------------------------------------------

_NETWORKS = {"github.com": "GitHub", "linkedin.com": "LinkedIn", "gitlab.com": "GitLab", "scholar.google.com": "Google Scholar"}


def _connections(links: dict[str, str]) -> dict:
    """Profile links → RenderCV social networks (by host) plus one website."""
    social, website = [], None
    for url in links.values():
        parsed = urlparse(url if "://" in url else f"https://{url}")
        host = parsed.netloc.lower().removeprefix("www.")
        path = parsed.path.strip("/")
        network = _NETWORKS.get(host)
        if network == "LinkedIn" and path.startswith("in/"):
            social.append({"network": network, "username": path.removeprefix("in/").strip("/")})
        elif network in ("GitHub", "GitLab") and path and "/" not in path:
            social.append({"network": network, "username": path})
        elif website is None:
            website = parsed.geturl()
    return {"social_networks": social, **({"website": website} if website else {})}


def _dates(start: str | None, end: str | None) -> dict:
    if not start:
        return {}
    if start == end:
        return {"date": start}
    return {"start_date": start, "end_date": end or "present"}


def build_cv(ctx: JobContext, plan: SelectionPlan, content: CVContent) -> dict:
    """RenderCV `cv` dict: facts from the toolbox, wording from `content`."""
    profile = ctx.toolbox.profile.data
    cv: dict = {"name": profile.name, "email": profile.email}
    if content.headline:
        cv["headline"] = content.headline
    if profile.location:
        cv["location"] = profile.location
    if profile.phone:
        cv["phone"] = profile.phone
    cv.update(_connections(profile.links))

    def bullets(slug: str) -> list[str]:
        entry = content.entry(slug)
        return [b.text for b in entry.bullets] if entry else []

    sections: dict[str, list] = {}
    if content.summary:
        sections["summary"] = [content.summary.text]
    experience = []
    for selected in plan.experience:
        data: Experience = ctx.file(selected.slug).data
        item = {"company": data.company, "position": data.title, **_dates(data.start, data.end)}
        if data.location:
            item["location"] = data.location
        experience.append({**item, "highlights": bullets(selected.slug)})
    projects = []
    for selected in plan.projects:
        data: Project = ctx.file(selected.slug).data
        name = f"[{data.name}]({data.repo})" if data.repo else data.name
        projects.append({"name": name, **_dates(data.start, data.end), "highlights": bullets(selected.slug)})
    education = []
    for selected in plan.education:
        data: Education = ctx.file(selected.slug).data
        extra = [f"Grade: {data.grade}"] if data.grade else []
        extra += [f"Thesis: {data.thesis}"] if data.thesis else []
        item = {"institution": data.institution, "area": data.field, "degree": data.degree, **_dates(data.start, data.end)}
        if data.location:
            item["location"] = data.location
        education.append({**item, "highlights": extra + bullets(selected.slug)})
    skills = [{"label": g.label, "details": ", ".join(g.items)} for g in content.skills if g.items]

    # With work experience it leads; without it, education does.
    order = [("experience", experience), ("projects", projects), ("education", education)]
    if not experience:
        order = [("education", education), ("projects", projects)]
    for name, items in order + [("skills", skills)]:
        if items:
            sections[name] = items
    cv["sections"] = sections
    return cv


def letter_data(ctx: JobContext, letter: LetterContent, *, today: dt.date | None = None) -> dict:
    profile = ctx.toolbox.profile.data
    contact = [x for x in (profile.location, profile.email, profile.phone) if x] + list(profile.links.values())
    recipient = ["Hiring Team", ctx.job.company] + ([ctx.job.location] if ctx.job.location else [])
    return {
        "name": profile.name,
        "contact": contact,
        "date": (today or dt.date.today()).strftime("%-d %B %Y"),
        "recipient": [r for r in recipient if r and r != "Unknown"],
        "subject": f"Application for {ctx.job.title}",
        "greeting": letter.greeting,
        "paragraphs": [p.text for p in letter.paragraphs],
        "closing": letter.closing,
    }
