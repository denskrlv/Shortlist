"""Deterministic keyword-stuffing detector (PLAN.md §6 step 8).

Runs on the verified CV content before judging. It counts the job's terms in the
prose (headline, summary, bullets; the skills list is capped separately), looks
for bullets that read as keyword lists, and for gap terms that slipped in. A
failure sends the draft back once as a hard fix; whatever remains raises the
stuffing penalty in scoring, whatever the judge thought.
"""

from __future__ import annotations

from typing import Literal

import pydantic

from shortlist.job.parse import JobSpec
from shortlist.pipeline.generate import CVContent

from .keywords import count_term, job_terms

Level = Literal["none", "mild", "moderate", "heavy"]
LEVELS: tuple[Level, ...] = ("none", "mild", "moderate", "heavy")
# A bullet with at least this many job terms making up at least this share of its words reads as a list.
LIST_MIN_TERMS, LIST_MIN_SHARE = 5, 0.5


class StuffingReport(pydantic.BaseModel):
    counts: dict[str, int]  # job term → mentions in the prose
    over_repeated: dict[str, int]
    keyword_lists: list[str]  # bullets that read as keyword lists
    gap_terms: list[str]  # terms the selector found no evidence for, yet on the page
    skills_count: int
    skills_over: int  # items beyond limits.skills_max_items
    density: float  # job-term mentions per 100 words of prose

    @property
    def violations(self) -> int:
        return len(self.over_repeated) + len(self.keyword_lists) + len(self.gap_terms) + (self.skills_over > 0)

    @property
    def ok(self) -> bool:
        return self.violations == 0

    @property
    def level(self) -> Level:
        return LEVELS[min(self.violations, 3)]

    def fixes(self, max_repeats: int) -> list[str]:
        fixes = [f'Mention "{t}" at most {max_repeats} times in the headline, summary and bullets (now {n}).' for t, n in self.over_repeated.items()]
        fixes += [f'Rewrite this bullet as an achievement, not a list of technologies: "{b}"' for b in self.keyword_lists]
        fixes += [f'Remove "{t}": there is no evidence for it.' for t in self.gap_terms]
        if self.skills_over:
            fixes.append(f"List {self.skills_over} fewer skills.")
        return fixes


def prose(cv: CVContent) -> list[str]:
    parts = [cv.headline]
    if cv.summary:
        parts.append(cv.summary.text)
    return parts + [b.text for e in cv.entries for b in e.bullets]


def detect(cv: CVContent, job: JobSpec, *, gaps: list[str], max_repeats: int, skills_max: int) -> StuffingReport:
    texts = prose(cv)
    text = "\n".join(texts)
    terms = job_terms(job)
    counts = {t: n for t in terms if (n := count_term(text, t))}
    over = {t: n for t, n in counts.items() if n > max_repeats}

    lists = []
    for bullet in texts[1:]:
        hits = sum(count_term(bullet, t) for t in terms)
        words = len(bullet.split())
        if hits >= LIST_MIN_TERMS and words and hits / words >= LIST_MIN_SHARE:
            lists.append(bullet)

    skills = [item for g in cv.skills for item in g.items]
    page = text + "\n" + "\n".join(skills)
    words = len(text.split())
    return StuffingReport(
        counts=counts,
        over_repeated=over,
        keyword_lists=lists,
        gap_terms=[g for g in gaps if len(g.split()) <= 3 and count_term(page, g)],
        skills_count=len(skills),
        skills_over=max(0, len(skills) - skills_max),
        density=round(100 * sum(counts.values()) / words, 1) if words else 0.0,
    )
