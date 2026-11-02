"""The gate (PLAN.md §6 step 3): stop early when a job is clearly not a fit.

First deterministic dealbreakers from preferences.md (cheap, no LLM). If none
hits, an LLM classifies every requirement as covered / partial / missing from the
claim index. Cited claim IDs are checked in code: a status the claims can't back
is downgraded, so the model can't wave a requirement through.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

import pydantic

from shortlist import prompts
from shortlist.config import GateConfig
from shortlist.job.parse import JobSpec
from shortlist.llm import LLMBackend, structured
from shortlist.toolbox.claims import Claim
from shortlist.toolbox.models import Preferences

Status = Literal["covered", "partial", "missing"]
_HOURS_PER_YEAR = 2080


# --- dealbreakers ----------------------------------------------------------------


class Finding(pydantic.BaseModel):
    """One deterministic check result. `stop` findings end the run; others are shown as warnings."""

    rule: str
    message: str
    stop: bool


def _matches_any(location: str, places: list[str]) -> str | None:
    text = location.lower()
    return next((p for p in places if p.strip() and p.strip().lower() in text), None)


def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    """The keyword's words in order, with up to two other words between them.

    "security clearance" also matches "security personal clearance"; a single
    word still has to stand alone ("go" doesn't match "Google").
    """
    words = [re.escape(w) for w in keyword.split()]
    gap = r"\W+(?:\w+\W+){0,2}?"
    return re.compile(rf"(?<!\w){gap.join(words)}(?!\w)", re.IGNORECASE)


def _annual(amount: float, period: str) -> float:
    return {"month": amount * 12, "hour": amount * _HOURS_PER_YEAR}.get(period, amount)


def check_dealbreakers(job: JobSpec, jd_text: str, preferences: Preferences | None) -> list[Finding]:
    if preferences is None:
        return []
    findings: list[Finding] = []
    breakers = preferences.dealbreakers

    for keyword in breakers.keywords:
        if not keyword.strip():
            continue
        if found := _keyword_pattern(keyword).search(jd_text):
            seen = " ".join(found.group().split())
            quoted = f" ({seen!r})" if seen.lower() != keyword.strip().lower() else ""
            findings.append(Finding(rule="keyword", message=f"mentions dealbreaker keyword {keyword!r}{quoted}", stop=True))

    if job.remote == "onsite" and (breakers.reject_onsite_only or preferences.remote == "remote"):
        findings.append(Finding(rule="onsite", message="onsite only, and you don't accept onsite-only roles", stop=True))
    elif job.remote == "hybrid" and preferences.remote == "remote":
        findings.append(Finding(rule="remote", message="hybrid, but you prefer fully remote", stop=False))

    if job.remote in ("onsite", "hybrid") and job.location:
        excluded = _matches_any(job.location, breakers.excluded_locations)
        if excluded:
            findings.append(Finding(rule="location", message=f"located in excluded location {excluded!r}", stop=True))
        elif preferences.locations and not _matches_any(job.location, preferences.locations):
            findings.append(
                Finding(
                    rule="location",
                    message=f"{job.remote} in {job.location!r}, outside your locations ({', '.join(preferences.locations)})",
                    stop=job.remote == "onsite",
                )
            )

    salary = job.salary
    top = salary and (salary.max or salary.min)
    if top and preferences.salary_min:
        if (salary.currency or "").upper() == preferences.salary_currency.upper():
            yearly = _annual(top, salary.period)
            if yearly < preferences.salary_min:
                findings.append(
                    Finding(
                        rule="salary",
                        message=f"pays at most {yearly:,.0f} {salary.currency}/year, below your floor of {preferences.salary_min:,}",
                        stop=True,
                    )
                )
        else:
            findings.append(
                Finding(rule="salary", message=f"salary is in {salary.currency or 'an unknown currency'}; not compared", stop=False)
            )

    if preferences.seniority and job.seniority != "unknown" and job.seniority not in preferences.seniority:
        findings.append(
            Finding(rule="seniority", message=f"{job.seniority} level, you target {', '.join(preferences.seniority)}", stop=False)
        )
    return findings


# --- coverage --------------------------------------------------------------------


class Assessment(pydantic.BaseModel):
    requirement_id: str
    status: Status
    claim_ids: list[str]
    reason: str


class CoverageReply(pydantic.BaseModel):
    assessments: list[Assessment]
    summary: str


class Coverage(pydantic.BaseModel):
    assessments: list[Assessment]
    summary: str
    corrections: list[str] = []  # what code changed in the model's answer, for the report

    def for_ids(self, ids: list[str]) -> list[Assessment]:
        wanted = set(ids)
        return [a for a in self.assessments if a.requirement_id in wanted]


def _coverage_prompt(job: JobSpec, claims: list[Claim]) -> str:
    lines = [f"Job: {job.title} at {job.company} ({job.seniority})", "", "Requirements:"]
    lines += [f"- {r.id} (must-have): {r.text}" for r in job.must_haves]
    lines += [f"- {r.id} (nice-to-have): {r.text}" for r in job.nice_to_haves]
    lines += ["", "Candidate claims:"]
    lines += [f"- [{c.id}] ({c.kind}) {c.text}" for c in claims]
    lines += ["", "Assess every requirement."]
    return "\n".join(lines)


def assess_coverage(backend: LLMBackend, job: JobSpec, claims: list[Claim], *, model: str) -> Coverage:
    reply, _ = structured(
        backend, system=prompts.load("gate"), prompt=_coverage_prompt(job, claims), output=CoverageReply, model=model
    )
    return validate_coverage(reply, job, claims)


def validate_coverage(reply: CoverageReply, job: JobSpec, claims: list[Claim]) -> Coverage:
    """Drop unknown claim IDs; a requirement left without valid evidence, or skipped, counts as missing."""
    known = {c.id for c in claims}
    by_id = {a.requirement_id: a for a in reply.assessments}
    corrections: list[str] = []
    assessments = []
    for req in job.must_haves + job.nice_to_haves:
        a = by_id.get(req.id)
        if a is None:
            corrections.append(f"{req.id}: not assessed by the model, counted as missing")
            assessments.append(Assessment(requirement_id=req.id, status="missing", claim_ids=[], reason="not assessed"))
            continue
        valid = [cid for cid in a.claim_ids if cid in known]
        if dropped := sorted(set(a.claim_ids) - known):
            corrections.append(f"{req.id}: dropped unknown claim ID(s) {', '.join(dropped)}")
        status = a.status
        if status != "missing" and not valid:
            status = "missing"
            corrections.append(f"{req.id}: {a.status} without valid evidence, counted as missing")
        if status == "missing":
            valid = []
        assessments.append(Assessment(requirement_id=req.id, status=status, claim_ids=valid, reason=a.reason))
    return Coverage(assessments=assessments, summary=reply.summary, corrections=corrections)


# --- decision --------------------------------------------------------------------


class GateResult(pydantic.BaseModel):
    passed: bool
    reasons: list[str]  # why it stopped (empty when passed)
    findings: list[Finding]
    coverage: Coverage | None = None  # None when a dealbreaker stopped it before the LLM
    must_have_coverage: float | None = None
    missing_must_haves: int | None = None


@dataclass
class GateInput:
    job: JobSpec
    jd_text: str
    claims: list[Claim]
    preferences: Preferences | None


def must_have_score(coverage: Coverage, job: JobSpec) -> tuple[float, int]:
    """(coverage in 0..1 with partial = ½, number of missing must-haves)."""
    musts = coverage.for_ids([r.id for r in job.must_haves])
    if not musts:
        return 1.0, 0
    score = sum({"covered": 1.0, "partial": 0.5, "missing": 0.0}[a.status] for a in musts) / len(musts)
    return round(score, 3), sum(a.status == "missing" for a in musts)


def run_gate(backend: LLMBackend, gate_input: GateInput, *, config: GateConfig, model: str) -> GateResult:
    job = gate_input.job
    findings = check_dealbreakers(job, gate_input.jd_text, gate_input.preferences)
    stops = [f"Dealbreaker: {f.message}" for f in findings if f.stop]
    if stops:
        return GateResult(passed=False, reasons=stops, findings=findings)

    coverage = assess_coverage(backend, job, gate_input.claims, model=model)
    score, missing = must_have_score(coverage, job)
    reasons = []
    if missing > config.max_missing_must_haves:
        reasons.append(f"{missing} must-haves missing (allowed: {config.max_missing_must_haves})")
    if score < config.min_coverage:
        reasons.append(f"must-have coverage {score:.0%} is below {config.min_coverage:.0%}")
    return GateResult(
        passed=not reasons,
        reasons=reasons,
        findings=findings,
        coverage=coverage,
        must_have_coverage=score,
        missing_must_haves=missing,
    )
