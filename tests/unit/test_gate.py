import datetime as dt
import io
import json

import httpx
import pytest
from typer.testing import CliRunner

from shortlist import cli
from shortlist.applications import application_dir, write_jd
from shortlist.config import GateConfig
from shortlist.job.ingest import IngestError, ingest
from shortlist.job.parse import JobSpec, ParsedJob, parse_job
from shortlist.llm import FakeBackend
from shortlist.pipeline.gate import (
    CoverageReply,
    GateInput,
    check_dealbreakers,
    must_have_score,
    run_gate,
    validate_coverage,
)
from shortlist.toolbox.claims import Claim
from shortlist.toolbox.models import Preferences

JD = """Backend Engineer at Acme (Amsterdam, hybrid)

We build realtime transit software. You will design APIs and data pipelines.

Requirements
- 3+ years of Python
- Experience with PostgreSQL
- Kubernetes in production

Nice to have
- Go
- Kafka

Salary: EUR 60,000 – 75,000 per year.
""" * 2  # long enough to pass the minimum length

PARSED = {
    "title": "Backend Engineer",
    "company": "Acme",
    "location": "Amsterdam",
    "remote": "hybrid",
    "seniority": "mid",
    "employment_type": "full-time",
    "years_experience_min": 3,
    "salary": {"min": 60000, "max": 75000, "currency": "EUR", "period": "year"},
    "must_haves": [
        {"text": "3+ years of Python", "keywords": ["Python"]},
        {"text": "Experience with PostgreSQL", "keywords": ["PostgreSQL"]},
        {"text": "Kubernetes in production", "keywords": ["Kubernetes"]},
    ],
    "nice_to_haves": [{"text": "Go", "keywords": ["Go"]}, {"text": "Kafka", "keywords": ["Kafka"]}],
    "responsibilities": ["Design APIs"],
    "keywords": ["Python", "PostgreSQL", "Kubernetes"],
    "stack": ["Python", "PostgreSQL", "Kubernetes", "Go", "Kafka"],
    "tone": "Pragmatic.",
    "logistics": ["2 office days a week in Amsterdam"],
    "red_flags": [],
    "language": "en",
}

CLAIMS = [
    Claim("skills#aaaa1111", "skills", "skill", "Python: expert, 5 years"),
    Claim("projects/t#bbbb2222", "projects/t", "highlight", "Stored GTFS feeds in PostgreSQL."),
]


def job(**changes) -> JobSpec:
    return JobSpec.from_parsed(ParsedJob.model_validate({**PARSED, **changes}))


def prefs(**fields) -> Preferences:
    return Preferences.model_validate({"type": "preferences", **fields})


def coverage_reply(*statuses, claim_ids=None):
    ids = ["M1", "M2", "M3", "N1", "N2"]
    claim_ids = claim_ids or {}
    return {
        "assessments": [
            {"requirement_id": i, "status": s, "claim_ids": claim_ids.get(i, []), "reason": "r"}
            for i, s in zip(ids, statuses, strict=False)
        ],
        "summary": "Decent fit, no Kubernetes.",
    }


GOOD_IDS = {"M1": ["skills#aaaa1111"], "M2": ["projects/t#bbbb2222"]}


# --- ingest ----------------------------------------------------------------------


def test_ingest_file_and_stdin(tmp_path):
    path = tmp_path / "jd.md"
    path.write_text(JD + "\n\n\n\n")
    assert ingest(str(path)).text == JD.strip()
    assert ingest("-", stdin=io.StringIO(JD)).origin == "stdin"


def test_ingest_rejects_short_and_missing_inputs(tmp_path):
    with pytest.raises(IngestError, match="too short"):
        ingest("-", stdin=io.StringIO("Backend Engineer, apply now"))
    with pytest.raises(IngestError, match="not a file"):
        ingest(str(tmp_path / "nope.md"))


def client_for(status: int, html: str) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status, text=html)))


def test_ingest_url_extracts_main_text():
    paragraphs = "".join(f"<p>{line}</p>" for line in JD.splitlines() if line)
    html = f"<html><body><nav>Home | Jobs</nav><article><h1>Backend Engineer</h1>{paragraphs}</article></body></html>"
    result = ingest("https://jobs.example.com/1", client=client_for(200, html))
    assert result.url == "https://jobs.example.com/1"
    assert "3+ years of Python" in result.text


@pytest.mark.parametrize(
    ("status", "html", "message"),
    [
        (200, "<html><body><p>Sign in to see this job.</p></body></html>", "needs a login or JavaScript"),
        (403, "forbidden", "HTTP 403"),
    ],
)
def test_ingest_url_failures_suggest_pasting(status, html, message):
    with pytest.raises(IngestError, match=message) as error:
        ingest("https://www.linkedin.com/jobs/view/1", client=client_for(status, html))
    assert "pbpaste" in str(error.value)


def test_ingest_reads_workable_postings_from_the_api():
    posting = {
        "title": "Junior Quant",
        "location": {"city": "Amsterdam", "country": "Netherlands"},
        "workplace": "on_site",
        "description": "<p>We trade &amp; research.</p>" + "<p>Build models.</p>" * 20,
        "requirements": "<ul><li>Python</li><li>Statistics</li></ul>",
    }
    seen = []

    def reply(request):
        seen.append(str(request.url))
        if "/jobs/" in str(request.url):
            return httpx.Response(200, json=posting)
        return httpx.Response(200, json={"name": "Pinely"})

    client = httpx.Client(transport=httpx.MockTransport(reply))
    result = ingest("https://apply.workable.com/pinely/j/8189DEBA80/", client=client)
    assert seen == [
        "https://apply.workable.com/api/v2/accounts/pinely/jobs/8189DEBA80",
        "https://apply.workable.com/api/v1/accounts/pinely",
    ]
    assert result.text.startswith("# Junior Quant\n\nCompany: Pinely\nLocation: Amsterdam, Netherlands")
    assert "We trade & research." in result.text and "- Python\n- Statistics" in result.text
    assert result.url == "https://apply.workable.com/pinely/j/8189DEBA80/"


# --- parse -----------------------------------------------------------------------


def test_parse_assigns_requirement_ids():
    backend = FakeBackend([PARSED])
    spec = parse_job(backend, JD, model="sonnet")
    assert [r.id for r in spec.must_haves] == ["M1", "M2", "M3"]
    assert [r.id for r in spec.nice_to_haves] == ["N1", "N2"]
    assert spec.requirement("N2").text == "Kafka"
    assert "<job_description>" in backend.calls[0].prompt


# --- dealbreakers ----------------------------------------------------------------


def rules(findings):
    return {(f.rule, f.stop) for f in findings}


def test_no_preferences_means_no_findings():
    assert check_dealbreakers(job(), JD, None) == []


def test_keyword_dealbreaker_matches_whole_words():
    assert ("keyword", True) in rules(check_dealbreakers(job(), JD, prefs(dealbreakers={"keywords": ["kafka"]})))
    assert check_dealbreakers(job(), JD, prefs(dealbreakers={"keywords": ["afk"]})) == []


def test_keyword_dealbreaker_allows_words_in_between():
    jd = "Candidates must be eligible for a security personal clearance from an EU Member State."
    [finding] = check_dealbreakers(job(), jd, prefs(dealbreakers={"keywords": ["security clearance"]}))
    assert finding.stop and "('security personal clearance')" in finding.message
    assert check_dealbreakers(job(), "Security\nclearance required.", prefs(dealbreakers={"keywords": ["security clearance"]}))
    far = "Security matters to us. We value a clear desk and clearance of tickets."
    assert check_dealbreakers(job(), far, prefs(dealbreakers={"keywords": ["security clearance"]})) == []
    assert check_dealbreakers(job(), "clearance for security", prefs(dealbreakers={"keywords": ["security clearance"]})) == []


def test_onsite_and_location_rules():
    onsite = job(remote="onsite")
    assert ("onsite", True) in rules(check_dealbreakers(onsite, JD, prefs(dealbreakers={"reject_onsite_only": True})))
    assert ("location", True) in rules(check_dealbreakers(onsite, JD, prefs(locations=["Rotterdam"])))
    assert ("location", False) in rules(check_dealbreakers(job(), JD, prefs(locations=["Rotterdam"])))  # hybrid: warn
    assert check_dealbreakers(job(), JD, prefs(locations=["amsterdam"])) == []
    excluded = prefs(dealbreakers={"excluded_locations": ["Amsterdam"]})
    assert ("location", True) in rules(check_dealbreakers(job(), JD, excluded))
    assert check_dealbreakers(job(remote="remote"), JD, excluded) == []  # remote: location doesn't matter


def test_remote_preference():
    assert ("remote", False) in rules(check_dealbreakers(job(), JD, prefs(remote="remote")))
    assert ("onsite", True) in rules(check_dealbreakers(job(remote="onsite"), JD, prefs(remote="remote")))


def test_salary_rules():
    assert ("salary", True) in rules(check_dealbreakers(job(), JD, prefs(salary_min=80000)))
    assert check_dealbreakers(job(), JD, prefs(salary_min=70000)) == []
    monthly = job(salary={"max": 5000, "currency": "EUR", "period": "month"})
    assert check_dealbreakers(monthly, JD, prefs(salary_min=60000)) == []  # 60k/year
    usd = job(salary={"max": 50000, "currency": "USD"})
    assert ("salary", False) in rules(check_dealbreakers(usd, JD, prefs(salary_min=60000)))


def test_seniority_is_a_warning():
    assert ("seniority", False) in rules(check_dealbreakers(job(seniority="staff"), JD, prefs(seniority=["mid", "senior"])))


# --- coverage --------------------------------------------------------------------


def test_validate_coverage_drops_invented_evidence():
    reply = CoverageReply.model_validate(
        coverage_reply(
            "covered", "covered", "partial",
            claim_ids={"M1": ["skills#aaaa1111", "skills#made-up"], "M2": ["projects/x#ffffffff"], "M3": []},
        )
    )
    coverage = validate_coverage(reply, job(), CLAIMS)
    statuses = {a.requirement_id: (a.status, a.claim_ids) for a in coverage.assessments}
    assert statuses["M1"] == ("covered", ["skills#aaaa1111"])
    assert statuses["M2"] == ("missing", [])  # only an invented ID
    assert statuses["M3"] == ("missing", [])  # partial with no evidence
    assert statuses["N1"] == ("missing", [])  # skipped by the model
    assert len(coverage.corrections) == 6  # 2 dropped IDs, 2 downgrades, 2 skipped


def test_must_have_score():
    reply = CoverageReply.model_validate(coverage_reply("covered", "partial", "missing", claim_ids={**GOOD_IDS}))
    coverage = validate_coverage(reply, job(), CLAIMS)
    assert must_have_score(coverage, job()) == (0.5, 1)


# --- decision --------------------------------------------------------------------


def gate_with(reply, preferences=None, config=GateConfig()):
    backend = FakeBackend([reply])
    result = run_gate(backend, GateInput(job(), JD, CLAIMS, preferences), config=config, model="sonnet")
    return result, backend


def test_gate_passes_with_one_missing_must_have():
    reply = coverage_reply("covered", "covered", "missing", "missing", "missing", claim_ids=GOOD_IDS)
    result, backend = gate_with(reply, config=GateConfig(min_coverage=0.6))
    assert result.passed and result.missing_must_haves == 1
    assert result.must_have_coverage == pytest.approx(0.667)
    prompt = backend.calls[0].prompt
    assert "[skills#aaaa1111]" in prompt and "M3 (must-have): Kubernetes in production" in prompt


def test_gate_stops_on_too_many_missing():
    result, _ = gate_with(coverage_reply("covered", "missing", "missing", claim_ids=GOOD_IDS))
    assert not result.passed
    assert result.reasons[0] == "2 must-haves missing (allowed: 1)"
    assert "coverage 33% is below 75%" in result.reasons[1]


def test_gate_default_bar_stops_mostly_partial_coverage():
    # 2 covered + 1 partial of 3 must-haves is 83%; 1 covered + 2 partial is 67%, below the default 75%.
    ids = GOOD_IDS | {"M3": ["skills#aaaa1111"]}
    assert gate_with(coverage_reply("covered", "covered", "partial", claim_ids=ids))[0].passed
    result, _ = gate_with(coverage_reply("covered", "partial", "partial", claim_ids=ids))
    assert not result.passed and result.reasons == ["must-have coverage 67% is below 75%"]


def test_gate_dealbreaker_skips_the_llm():
    result, backend = gate_with(coverage_reply(), preferences=prefs(dealbreakers={"keywords": ["Kubernetes"]}))
    assert not result.passed and result.coverage is None
    assert backend.calls == []
    assert result.reasons == ["Dealbreaker: mentions dealbreaker keyword 'Kubernetes'"]


# --- CLI -------------------------------------------------------------------------

TOOLBOX = {
    "profile.md": "---\ntype: profile\nname: Ada\nemail: ada@example.com\n---\n",
    "skills.md": "---\ntype: skills\ntechnical:\n  - name: Python\n    level: expert\n    years: 5\n---\n",
    "preferences.md": "---\ntype: preferences\nlocations: [Amsterdam]\nsalary_min: 50000\n---\n",
}


def responder(request):
    if "extract a structured specification" in request.system:
        return PARSED
    python_claim = next(line.split("]")[0][3:] for line in request.prompt.splitlines() if "Python: expert" in line)
    return coverage_reply("covered", "missing", "missing", claim_ids={"M1": [python_claim]})


@pytest.fixture
def project(tmp_path, monkeypatch):
    for name, content in TOOLBOX.items():
        (tmp_path / "toolbox" / name).parent.mkdir(exist_ok=True)
        (tmp_path / "toolbox" / name).write_text(content)
    (tmp_path / "jd.md").write_text(JD)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_backend", lambda config, cache=True: FakeBackend(responder))
    return tmp_path


def test_cli_gate_stops_and_saves_files(project):
    result = CliRunner().invoke(cli.app, ["gate", "jd.md"])
    assert result.exit_code == 1, result.output
    assert "STOP" in result.output and "2 must-haves missing" in result.output
    folder = application_dir(project / "applications", "Acme", "Backend Engineer", today=dt.date.today())
    assert (folder / "jd.md").read_text().startswith("<!-- source: jd.md -->")
    assert json.loads((folder / "job.json").read_text())["must_haves"][0]["id"] == "M1"
    gate = json.loads((folder / "gate.json").read_text())
    assert gate["passed"] is False and gate["missing_must_haves"] == 2


def test_cli_gate_requires_reviewed_claims(project):
    (project / "toolbox" / "skills.md").write_text(TOOLBOX["skills.md"].replace("type: skills", "type: skills\nstatus: draft"))
    result = CliRunner().invoke(cli.app, ["gate", "jd.md"])
    assert result.exit_code == 2 and "No usable claims" in result.output


def test_application_dir_name(tmp_path):
    folder = application_dir(tmp_path, "Acme B.V.", "Senior Backend Engineer (Python/Go)", today=dt.date(2026, 11, 2))
    assert folder.name == "2026-11-02-acme-b-v-senior-backend-engineer-python-go"


def test_application_dir_reuses_same_jd_and_separates_different_ones(tmp_path):
    first = application_dir(tmp_path, "Unknown", "ML Engineer", jd_text=JD)
    write_jd(first, JD, "a.md")
    assert application_dir(tmp_path, "Unknown", "ML Engineer", jd_text=JD + "\n") == first
    second = application_dir(tmp_path, "Unknown", "ML Engineer", jd_text="another job")
    assert second.name == first.name + "-2"
