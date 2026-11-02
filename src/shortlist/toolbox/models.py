"""Toolbox file schemas (PLAN.md §5).

Each toolbox file is Markdown with YAML frontmatter. The frontmatter is
validated by the models below; the body is parsed into `Body` sections. Unknown
frontmatter keys are rejected so typos surface in `toolbox check` instead of
being silently ignored.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Generic, Literal, TypeVar

import pydantic

PRESENT = "present"
_YEAR_MONTH = re.compile(r"^\d{4}(-(0[1-9]|1[0-2]))?$")


def _normalize_date(value: object) -> object:
    """Accept YYYY, YYYY-MM, a YAML date, or "present"; store as YYYY[-MM] / "present"."""
    if isinstance(value, dt.date):
        return value.strftime("%Y-%m")
    if isinstance(value, int):
        value = str(value)
    if isinstance(value, str):
        value = value.strip()
        if value.lower() == PRESENT:
            return PRESENT
        if _YEAR_MONTH.match(value):
            return value
        raise ValueError(f"expected YYYY, YYYY-MM or 'present', got {value!r}")
    return value


YearMonth = Annotated[str, pydantic.BeforeValidator(_normalize_date)]
Status = Literal["draft", "reviewed"]


def _sort_key(date: str) -> str:
    return "9999-99" if date == PRESENT else date


class _Model(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")


class _Entity(_Model):
    # Files start as drafts when generated (GitHub import, `init` examples) and are
    # only used for generation once you mark them reviewed.
    status: Status = "reviewed"
    tags: list[str] = []


class _Dated(_Entity):
    start: YearMonth | None = None
    end: YearMonth | None = None

    @pydantic.model_validator(mode="after")
    def _end_after_start(self):
        if self.start and self.end and _sort_key(self.end) < _sort_key(self.start):
            raise ValueError(f"end ({self.end}) is before start ({self.start})")
        if self.start == PRESENT:
            raise ValueError("start cannot be 'present'")
        return self


class Profile(_Entity):
    type: Literal["profile"]
    name: str
    email: str
    phone: str | None = None
    location: str | None = None
    links: dict[str, str] = {}
    headlines: list[str] = []


class TechSkill(_Model):
    name: str
    level: Literal["expert", "proficient", "familiar"]
    years: float | None = None
    # Toolbox slugs that prove the skill, e.g. "projects/transit-tracker".
    evidence: list[str] = []


class SpokenLanguage(_Model):
    name: str
    level: str


class Certification(_Model):
    name: str
    issuer: str | None = None
    date: YearMonth | None = None
    url: str | None = None


class Skills(_Entity):
    type: Literal["skills"]
    technical: list[TechSkill] = []
    languages: list[SpokenLanguage] = []
    certifications: list[Certification] = []


class Dealbreakers(_Model):
    keywords: list[str] = []
    reject_onsite_only: bool = False
    excluded_locations: list[str] = []


class Preferences(_Entity):
    type: Literal["preferences"]
    target_roles: list[str] = []
    seniority: list[str] = []
    locations: list[str] = []
    remote: Literal["remote", "hybrid", "onsite-ok"] = "hybrid"
    salary_min: int | None = None
    salary_currency: str = "EUR"
    dealbreakers: Dealbreakers = Dealbreakers()


class Situation(_Entity):
    """Work authorization, availability and motivation: answers application questions, never goes on a CV."""

    type: Literal["situation"]


class Experience(_Dated):
    type: Literal["experience"]
    company: str
    title: str
    location: str | None = None
    employment_type: Literal["full-time", "part-time", "internship", "contract", "freelance"] = "full-time"
    start: YearMonth
    end: YearMonth = PRESENT


class Project(_Dated):
    type: Literal["project"]
    name: str
    # What you did on it; the verifier checks verbs like "led" against this.
    role: str
    repo: str | None = None
    stack: list[str] = []
    links: dict[str, str] = {}


class Education(_Dated):
    type: Literal["education"]
    institution: str
    degree: str
    field: str
    location: str | None = None
    start: YearMonth
    end: YearMonth = PRESENT
    grade: str | None = None
    thesis: str | None = None
    coursework: list[str] = []


EntityModel = Profile | Skills | Preferences | Situation | Experience | Project | Education
M = TypeVar("M", bound=_Entity)


@dataclass
class Body:
    """The Markdown body below the frontmatter, split by `## ` headings."""

    sections: dict[str, str] = field(default_factory=dict)  # lowercase heading → text (comments stripped)
    highlights: list[str] = field(default_factory=list)
    angles: dict[str, str] = field(default_factory=dict)
    private_notes: list[str] = field(default_factory=list)
    todos: list[str] = field(default_factory=list)  # lines still carrying a TODO marker


@dataclass
class ToolboxFile(Generic[M]):
    slug: str  # path relative to the toolbox root, without ".md", e.g. "projects/transit-tracker"
    path: Path
    data: M
    body: Body

    @property
    def is_draft(self) -> bool:
        return self.data.status == "draft"


Severity = Literal["error", "warning", "info"]


@dataclass(frozen=True)
class Issue:
    severity: Severity
    file: str  # slug or relative path
    message: str
