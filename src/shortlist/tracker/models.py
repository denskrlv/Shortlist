"""Tracker tables (PLAN.md §9a).

Paths are stored relative to the project root; times are naive local time (one
person, one machine).
"""

from __future__ import annotations

import datetime as dt

from pydantic import NaiveDatetime
from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel

STATUSES = ("generated", "applied", "screening", "interview", "offer", "accepted", "rejected", "ghosted", "withdrawn", "skipped")
RESPONDED = ("screening", "interview", "offer", "accepted")  # got past "applied": a response
WAITING = ("applied", "screening")  # where silence turns into "ghosted"


def now() -> dt.datetime:
    return dt.datetime.now().replace(microsecond=0)


class Job(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    company: str
    title: str
    location: str = ""
    source_url: str | None = None
    jd_sha256: str = Field(index=True, unique=True)  # the same description is the same job, whatever the day
    folder: str  # application folder of the latest run
    spec: dict = Field(default_factory=dict, sa_column=Column(JSON))  # parsed job.json
    created_at: NaiveDatetime = Field(default_factory=now)


class Run(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    kind: str  # gate | apply
    verdict: str  # apply: GO | STRETCH | NO-GO; gate: PASSED | GATED
    score: float | None = None
    stop_reason: str | None = None
    iterations: int = 0
    history: list = Field(default_factory=list, sa_column=Column(JSON))  # total per iteration
    criteria: dict = Field(default_factory=dict, sa_column=Column(JSON))  # best iteration: criterion → score
    must_have_coverage: float | None = None  # from the gate
    missing_must_haves: int | None = None  # judge's count for apply runs, the gate's for gate runs
    real_gaps: list = Field(default_factory=list, sa_column=Column(JSON))
    reasons: list = Field(default_factory=list, sa_column=Column(JSON))  # why the gate stopped
    settings: dict = Field(default_factory=dict, sa_column=Column(JSON))  # threshold, models, theme used
    folder: str
    cv_path: str | None = None
    letter_path: str | None = None
    created_at: NaiveDatetime = Field(default_factory=now)


class Application(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", unique=True)
    run_id: int | None = Field(default=None, foreign_key="run.id")  # the run whose documents are (or will be) sent
    status: str = "generated"
    applied_at: NaiveDatetime | None = None
    channel: str = ""  # company site, LinkedIn, referral, email…
    contact: str = ""
    salary: str = ""
    notes: str = ""
    updated_at: NaiveDatetime = Field(default_factory=now)


class StatusEvent(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    application_id: int = Field(foreign_key="application.id", index=True)
    from_status: str | None = None
    to_status: str
    at: NaiveDatetime = Field(default_factory=now)
    note: str = ""


class Document(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    application_id: int = Field(foreign_key="application.id", index=True)
    kind: str  # cv | letter | answers
    path: str
    sha256: str
    frozen_at: NaiveDatetime = Field(default_factory=now)
