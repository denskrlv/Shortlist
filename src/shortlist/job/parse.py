"""Parse a job description into a `JobSpec` (PLAN.md §6 step 2).

The LLM extracts; code assigns requirement IDs (M1…, N1…) so later stages can
refer to requirements stably.
"""

from __future__ import annotations

from typing import Literal

import pydantic

from shortlist import prompts
from shortlist.llm import LLMBackend, structured

Remote = Literal["remote", "hybrid", "onsite", "unknown"]
Seniority = Literal["intern", "junior", "mid", "senior", "staff", "principal", "lead", "manager", "unknown"]


class Salary(pydantic.BaseModel):
    min: float | None = None
    max: float | None = None
    currency: str | None = pydantic.Field(None, description="ISO code, e.g. EUR, USD, GBP")
    period: Literal["year", "month", "hour", "unknown"] = "year"


class ParsedRequirement(pydantic.BaseModel):
    text: str = pydantic.Field(description="The requirement, close to the JD's own wording.")
    keywords: list[str] = pydantic.Field(description="Terms an ATS would match for it, as written in the JD.")


class ParsedJob(pydantic.BaseModel):
    """What the parser model returns."""

    title: str
    company: str = pydantic.Field(description='Hiring company, or "Unknown".')
    location: str = pydantic.Field(description='Office location(s) as stated, or "" if none.')
    remote: Remote
    seniority: Seniority
    employment_type: str = pydantic.Field(description='e.g. "full-time", "contract", or "" if not stated.')
    years_experience_min: int | None = None
    salary: Salary | None = None
    must_haves: list[ParsedRequirement]
    nice_to_haves: list[ParsedRequirement]
    responsibilities: list[str]
    keywords: list[str]
    stack: list[str]
    tone: str = pydantic.Field(description="Company voice and values in one or two sentences.")
    logistics: list[str] = pydantic.Field(description="Location, travel, visa or start-date conditions.")
    red_flags: list[str]
    language: str = pydantic.Field(description="ISO 639-1 code of the JD's language.")


class Requirement(ParsedRequirement):
    id: str


class JobSpec(ParsedJob):
    must_haves: list[Requirement]
    nice_to_haves: list[Requirement]

    @classmethod
    def from_parsed(cls, parsed: ParsedJob) -> JobSpec:
        data = parsed.model_dump()
        for key, prefix in (("must_haves", "M"), ("nice_to_haves", "N")):
            data[key] = [{"id": f"{prefix}{i}", **req} for i, req in enumerate(data[key], 1)]
        return cls.model_validate(data)

    @classmethod
    def manual(cls, title: str, company: str, location: str = "") -> JobSpec:
        """A bare spec for a job you name yourself (manual tracking, no LLM)."""
        empty = {key: [] for key in ("must_haves", "nice_to_haves", "responsibilities", "keywords", "stack", "logistics", "red_flags")}
        return cls.from_parsed(
            ParsedJob(
                title=title, company=company, location=location, remote="unknown", seniority="unknown",
                employment_type="", tone="", language="en", **empty,
            )  # fmt: skip
        )

    def requirement(self, req_id: str) -> Requirement | None:
        return next((r for r in self.must_haves + self.nice_to_haves if r.id == req_id), None)


def parse_job(backend: LLMBackend, text: str, *, model: str) -> JobSpec:
    parsed, _ = structured(
        backend,
        system=prompts.load("parse_job"),
        prompt=f"<job_description>\n{text}\n</job_description>\n\nExtract the job specification.",
        output=ParsedJob,
        model=model,
    )
    return JobSpec.from_parsed(parsed)
