"""Keyword matching and the deterministic ATS metrics (PLAN.md §6 step 8).

Ideas adapted from Resume-Matcher's ATS checks; reported for information, they
never change the score.
"""

from __future__ import annotations

import re

import pydantic

from shortlist.job.parse import JobSpec

SECTIONS = ("Experience", "Projects", "Education", "Skills")
_SENIORITY_WORDS = {"junior", "medior", "mid", "senior", "staff", "principal", "lead", "intern", "i", "ii", "iii", "-", "/", "(m/f/d)"}


def _pattern(term: str) -> re.Pattern[str]:
    # Whole term, case-insensitive, an optional plural "s"; works for C++, C#, .NET and "scikit-learn".
    return re.compile(rf"(?<![\w+#]){re.escape(term)}s?(?![\w+#])", re.I)


def count_term(text: str, term: str) -> int:
    return len(_pattern(term).findall(text))


def job_terms(job: JobSpec) -> list[str]:
    """The job's keywords, stack and requirement keywords, deduplicated case-insensitively."""
    terms: dict[str, str] = {}
    candidates = [*job.keywords, *job.stack]
    for req in job.must_haves + job.nice_to_haves:
        candidates += req.keywords
    for term in candidates:
        term = term.strip()
        if term and len(term) > 1:
            terms.setdefault(term.lower(), term)
    return list(terms.values())


class AtsMetrics(pydantic.BaseModel):
    readable: bool  # text came out of the PDF and contains the candidate's name
    chars: int
    keyword_coverage: float
    keywords_found: list[str]
    keywords_missing: list[str]
    title_match: float  # share of the job title's words that appear in the CV
    sections_present: list[str]
    sections_missing: list[str]


def ats_metrics(job: JobSpec, cv_text: str, *, name: str) -> AtsMetrics:
    terms = job_terms(job)
    found = [t for t in terms if count_term(cv_text, t)]
    title_words = [w for w in re.findall(r"[\w+#.-]+", job.title.lower()) if w not in _SENIORITY_WORDS]
    title_hits = sum(bool(count_term(cv_text, w)) for w in title_words)
    present = [s for s in SECTIONS if re.search(rf"^\s*{s}\s*$", cv_text, re.I | re.M)]
    return AtsMetrics(
        readable=bool(cv_text.strip()) and name.lower() in cv_text.lower(),
        chars=len(cv_text),
        keyword_coverage=round(len(found) / len(terms), 2) if terms else 1.0,
        keywords_found=found,
        keywords_missing=[t for t in terms if t not in found],
        title_match=round(title_hits / len(title_words), 2) if title_words else 1.0,
        sections_present=present,
        sections_missing=[s for s in SECTIONS if s not in present],
    )
