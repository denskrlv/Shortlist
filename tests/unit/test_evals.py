import json

import pytest
from test_apply import FILES, JD, JOB, LATENCY, judge_reply, pipeline_responder
from typer.testing import CliRunner

from shortlist import cli
from shortlist.config import Config
from shortlist.evals import Case, check_case, load_suite, run_case
from shortlist.job.parse import JobSpec, ParsedJob
from shortlist.llm import FakeBackend
from shortlist.pipeline.gate import Finding, GateResult
from shortlist.pipeline.run import GatedJob
from shortlist.toolbox.loader import load_toolbox
from shortlist.tracker import Tracker

SUITE = """
cases:
  - id: strong
    jd: jobs/strong.md
    expect: {gate: pass, recommendation: [GO], min_score: 7.5, max_iterations: 4}
  - id: unqualified
    jd: jobs/unqualified.md
    note: Nothing matches.
    expect: {gate: stop, stopped_by: coverage}
"""
COVERED = {"M1": [LATENCY], "M2": [LATENCY], "N1": []}


def responder(request):
    if "extract a structured specification" in request.system:
        return JOB | ({"title": "Staff Engineer"} if "STAFF" in request.prompt else {})
    if "assessments" in str(request.schema):
        if "Staff Engineer" in request.prompt:
            return {"assessments": [], "summary": "Nothing matches."}
        return {
            "assessments": [
                {"requirement_id": r, "status": "covered" if ids else "missing", "claim_ids": ids, "reason": "r"} for r, ids in COVERED.items()
            ],
            "summary": "Good.",
        }
    if "senior technical recruiter" in request.system:
        return judge_reply(7.8, "advance")
    return pipeline_responder(request)


@pytest.fixture
def project(tmp_path, monkeypatch):
    for name, text in FILES.items():
        (tmp_path / "toolbox" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "toolbox" / name).write_text(text)
    suite = tmp_path / "evals"
    (suite / "jobs").mkdir(parents=True)
    (suite / "expected.yaml").write_text(SUITE)
    (suite / "jobs" / "strong.md").write_text(JD * 5)
    (suite / "jobs" / "unqualified.md").write_text("STAFF " + JD * 5)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_backend", lambda config, cache=True: FakeBackend(responder))
    return tmp_path


def gated(passed: bool, *, coverage=None, reasons=()) -> GatedJob:
    job = JobSpec.from_parsed(ParsedJob.model_validate(JOB))
    findings = [Finding(rule="location", message="onsite in Munich", stop=True)] if coverage is None and not passed else []
    return GatedJob(job, None, GateResult(passed=passed, reasons=list(reasons), findings=findings, coverage=coverage))


def case(**expect) -> Case:
    return Case(id="c", jd="x.md", expect=expect)


def test_suite_format_is_strict(tmp_path):
    (tmp_path / "expected.yaml").write_text("cases:\n  - {id: a, jd: a.md, expect: {gate: pass, min_scor: 7}}\n")
    with pytest.raises(ValueError, match="min_scor"):
        load_suite(tmp_path)
    with pytest.raises(FileNotFoundError):
        load_suite(tmp_path / "nope")


def test_gate_checks():
    assert [c.ok for c in check_case(case(gate="stop", stopped_by="dealbreaker"), gated(False, reasons=["Dealbreaker: onsite"]), None, None)] == [True, True]
    wrong = check_case(case(gate="stop", stopped_by="coverage"), gated(False), None, None)
    assert [(c.name, c.ok, c.detail) for c in wrong][1] == ("stopped by", False, "dealbreaker")
    missed = check_case(case(gate="stop"), gated(True), None, None)
    assert not missed[0].ok


def test_run_case_applies_and_checks(project):
    config = Config(root=project)
    toolbox = load_toolbox(project / "toolbox")
    suite = load_suite(project / "evals")
    tracker = Tracker.from_config(config)
    result = run_case(FakeBackend(responder), config, toolbox, suite.cases[0], project / "evals", tracker=tracker)
    assert result.ok, result.checks
    assert [c.name for c in result.checks] == ["gate", "recommendation", "score ≥ 7.5", "≤ 4 iterations", "≤ 0 unsupported on the page"]
    assert result.out.recommendation == "GO" and tracker.rows()[0].run.verdict == "GO"


def test_cli_eval_writes_a_summary_and_sets_the_exit_code(project):
    result = CliRunner().invoke(cli.app, ["eval", "evals"])
    assert result.exit_code == 0, result.output
    assert "2 of 2 cases met every expectation" in result.output
    [folder] = (project / "evals" / "results").iterdir()
    summary = (folder / "summary.md").read_text()
    assert "| strong | Backend Engineer at Initech | pass | GO | 7.80 | 1 (PASS) | ✅ |" in summary
    assert "| unqualified | Staff Engineer at Initech | stop | GATED |" in summary and "_Nothing matches._" in summary
    assert "trace.md" in summary
    rows = json.loads((folder / "results.json").read_text())
    assert [r["ok"] for r in rows] == [True, True]
    assert len(Tracker.from_config(Config(root=project)).rows()) == 2  # every run is tracked

    (project / "evals" / "expected.yaml").write_text(SUITE.replace("stopped_by: coverage", "stopped_by: dealbreaker"))
    result = CliRunner().invoke(cli.app, ["eval", "evals", "--only", "unqualified", "--no-track"])
    assert result.exit_code == 1 and "✗ stopped by: coverage" in result.output
    assert CliRunner().invoke(cli.app, ["eval", "evals", "--only", "nope"]).exit_code == 2
