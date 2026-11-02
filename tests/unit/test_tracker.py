import datetime as dt
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from shortlist import cli
from shortlist.config import Config
from shortlist.job.ingest import JobText
from shortlist.job.parse import JobSpec, ParsedJob
from shortlist.llm import FakeBackend
from shortlist.pipeline.gate import GateResult
from shortlist.pipeline.judge import Judgement, JudgeReply
from shortlist.pipeline.scoring import CV_WEIGHTS, Score
from shortlist.tracker import Tracker, TrackerError

JOB_DATA = {
    "title": "Backend Engineer",
    "company": "Initech",
    "location": "Amsterdam",
    "remote": "hybrid",
    "seniority": "mid",
    "employment_type": "full-time",
    "must_haves": [{"text": "Python", "keywords": ["Python"]}],
    "nice_to_haves": [],
    "responsibilities": [],
    "keywords": [],
    "stack": [],
    "tone": "",
    "logistics": [],
    "red_flags": [],
    "language": "en",
}
JOB = JobSpec.from_parsed(ParsedJob.model_validate(JOB_DATA))
JD = JobText(text="Initech is hiring a Backend Engineer. " * 10, origin="jd.md", url="https://initech.example/jobs/1")
GATE = GateResult(passed=True, reasons=[], findings=[], must_have_coverage=1.0, missing_must_haves=0)


def judgement(total: float) -> Judgement:
    reply = JudgeReply.model_validate(
        {
            "must_haves": [{"id": "M1", "quote": "Python", "status": "shown"}],
            "cv": {name: {"evidence": "e", "score": total} for name in CV_WEIGHTS},
            "letter": None,
            "stuffing_evidence": "",
            "stuffing": "none",
            "strengths": [],
            "weaknesses": [{"issue": "No Kafka", "kind": "real_gap", "fix": ""}],
            "verdict": "advance",
        }
    )
    score = Score(cv=total, letter=None, letter_weight=0, penalty=0, cap=None, missing_must_haves=0, total=total)
    return Judgement(reply=reply, score=score, sample_totals=[total])


def apply_output(folder: Path, total: float = 7.8, cv_bytes: bytes = b"%PDF cv v1"):
    """What `run_apply` returns, as far as the tracker reads it."""
    final = folder / "final"
    final.mkdir(parents=True, exist_ok=True)
    (final / "CV.pdf").write_bytes(cv_bytes)
    (final / "Letter.pdf").write_bytes(b"%PDF letter")
    best = SimpleNamespace(judgement=judgement(total), total=total)
    return SimpleNamespace(
        best=best, iterations=[best], recommendation="GO", stop="PASS", final_cv=final / "CV.pdf", final_letter=final / "Letter.pdf"
    )


@pytest.fixture
def tracker(tmp_path) -> Tracker:
    return Tracker(tmp_path / "shortlist.db", tmp_path)


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(root=tmp_path)


def test_apply_run_creates_job_run_and_generated_application(tracker, config, tmp_path):
    folder = tmp_path / "applications" / "a"
    run = tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), config)
    assert (run.verdict, run.score, run.stop_reason, run.history) == ("GO", 7.8, "PASS", [7.8])
    assert run.real_gaps == ["No Kafka"] and run.criteria["impact"] == 7.8
    assert run.cv_path == "applications/a/final/CV.pdf"  # relative to the project
    [row] = tracker.rows()
    assert row.status == "generated" and row.job.source_url == JD.url and row.job.spec["company"] == "Initech"
    assert tracker.stats()["total_applied"] == 0  # generated isn't applied


def test_same_description_is_the_same_job(tracker, config, tmp_path):
    tracker.record_gate(JOB, JD, tmp_path / "applications" / "a", GATE)
    folder = tmp_path / "applications" / "b"
    tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), config)
    [row] = tracker.rows()
    assert row.job.folder == "applications/b" and row.run.kind == "apply"
    assert len(tracker.detail(row.job.id).runs) == 2


def test_gated_jobs_are_kept_without_an_application(tracker, tmp_path):
    stopped = GateResult(passed=False, reasons=["onsite only"], findings=[], must_have_coverage=None)
    tracker.record_gate(JOB, JD, tmp_path / "applications" / "a", stopped)
    [row] = tracker.rows(verdict="GATED")
    assert row.application is None and row.run.reasons == ["onsite only"] and row.status == "–"


def test_applied_freezes_the_pdfs_and_reruns_cant_change_them(tracker, config, tmp_path):
    folder = tmp_path / "applications" / "a"
    tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), config)
    job_id = tracker.rows()[0].job.id
    app, docs = tracker.mark_applied(job_id, channel="LinkedIn", note="via recruiter", at=dt.datetime(2026, 11, 2, 12))
    assert app.status == "applied" and app.channel == "LinkedIn"
    assert [d.kind for d in docs] == ["cv", "letter"]
    sent = folder / "sent" / "CV.pdf"
    assert sent.read_bytes() == b"%PDF cv v1" and not os.access(sent, os.W_OK)
    frozen_hash = docs[0].sha256

    # A later regeneration replaces final/, but neither sent/ nor the application's run.
    tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder, 8.1, b"%PDF cv v2"), config)
    detail = tracker.detail(job_id)
    assert sent.read_bytes() == b"%PDF cv v1" and detail.documents[0].sha256 == frozen_hash
    assert detail.row.application.run_id == detail.runs[0].id
    assert [e.to_status for e in detail.events] == ["generated", "applied"]
    assert tracker.stats()["total_applied"] == 1

    with pytest.raises(TrackerError, match="already marked as applied"):
        tracker.mark_applied(job_id)


def test_status_changes_and_counts(tracker, config, tmp_path):
    folder = tmp_path / "applications" / "a"
    tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), config)
    job_id = tracker.rows()[0].job.id
    tracker.mark_applied(job_id)
    tracker.set_status(job_id, "rejected", note="form email")
    stats = tracker.stats()
    assert stats["total_applied"] == 1 and stats["rejected"] == 1  # a rejection still counts as applied
    assert tracker.detail(job_id).events[-1].from_status == "applied"
    with pytest.raises(TrackerError, match="Unknown status"):
        tracker.set_status(job_id, "hired")
    with pytest.raises(TrackerError, match="No job"):
        tracker.set_status(999, "rejected")


def test_ghosted_is_suggested_after_a_quiet_period(tracker, config, tmp_path):
    folder = tmp_path / "applications" / "a"
    tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), config)
    job_id = tracker.rows()[0].job.id
    tracker.mark_applied(job_id, at=dt.datetime.now() - dt.timedelta(days=31))
    [row] = tracker.rows()
    assert row.days_since_update >= 30 and row.ghosted_suggested


def test_manual_application(tracker, tmp_path):
    cv = tmp_path / "my_cv.pdf"
    cv.write_bytes(b"%PDF mine")
    row = tracker.add_manual(JOB, JD, tmp_path / "applications" / "m", cv, channel="email")
    detail = tracker.detail(row.id)
    assert detail.row.status == "applied" and detail.runs == []
    assert detail.documents[0].path == "applications/m/sent/my_cv.pdf"
    assert tracker.stats()["total_applied"] == 1


def test_mark_applied_needs_documents(tracker, tmp_path):
    tracker.record_gate(JOB, JD, tmp_path / "applications" / "a", GATE)
    with pytest.raises(TrackerError, match="no generated documents"):
        tracker.mark_applied(tracker.rows()[0].job.id)


def test_export_csv(tracker, config, tmp_path):
    folder = tmp_path / "applications" / "a"
    tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), config)
    out = io.StringIO()
    assert tracker.export_csv(out) == 1
    header, line = out.getvalue().splitlines()
    assert header.startswith("id,company,title") and "Initech" in line and "GO" in line and "No Kafka" in line


# --- CLI -------------------------------------------------------------------------


def test_delete_forgets_the_job_and_optionally_its_folder(tracker, config, tmp_path):
    applications = tmp_path / "applications"
    a, b = applications / "a", applications / "b"
    tracker.record_apply(JOB, JD, a, GATE, apply_output(a), config)
    other = JobText(text="Globex is hiring a Data Engineer. " * 10, origin="jd.md")
    tracker.record_gate(JOB, other, b, GATE)
    b.mkdir()
    tracker.mark_applied(1, channel="LinkedIn")
    assert (a / "sent" / "CV.pdf").exists()

    assert tracker.delete(1) == []  # records only: the files stay
    assert [r.job.id for r in tracker.rows()] == [2] and a.exists()
    assert tracker.stats()["total_applied"] == 0 and tracker.dashboard().total_applied == 0
    with pytest.raises(TrackerError, match="No job with id 1"):
        tracker.delete(1)

    tracker.record_apply(JOB, JD, a, GATE, apply_output(a), config)  # the same description comes back as a new job
    tracker.mark_applied(3)
    assert tracker.delete(3, files_in=applications) == [a.resolve()]
    assert not a.exists() and b.exists()  # read-only sent/ copies included


def test_delete_keeps_a_folder_another_job_uses(tracker, config, tmp_path):
    applications = tmp_path / "applications"
    shared = applications / "a"
    tracker.record_gate(JOB, JD, shared, GATE)
    tracker.record_gate(JOB, JobText(text="Globex is hiring a Data Engineer. " * 10, origin="jd.md"), shared, GATE)
    shared.mkdir(parents=True)
    assert tracker.delete(1, files_in=applications) == [] and shared.exists()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    tracker.record_gate(JOB, JD, outside, GATE)
    assert tracker.delete(3, files_in=applications) == [] and outside.exists()


def test_cli_track_flow(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = Config(root=tmp_path)
    tracker = Tracker.from_config(config)
    folder = tmp_path / "applications" / "a"
    tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), config)

    runner = CliRunner()
    result = runner.invoke(cli.app, ["track", "list"])
    assert result.exit_code == 0, result.output
    assert "Initech" in result.output and "generated" in result.output and "0 applied of 1 jobs" in result.output

    result = runner.invoke(cli.app, ["track", "applied", "1", "--channel", "company site", "--date", "2026-11-02"])
    assert result.exit_code == 0, result.output
    assert "frozen cv: applications/a/sent/CV.pdf" in result.output and "1 applied of 1 jobs" in result.output

    result = runner.invoke(cli.app, ["track", "set", "1", "interview", "--note", "call on Friday"])
    assert result.exit_code == 0 and "now interview" in result.output
    result = runner.invoke(cli.app, ["track", "show", "1"])
    assert "applied → interview" in result.output and "call on Friday" in result.output
    assert runner.invoke(cli.app, ["track", "set", "1", "hired"]).exit_code == 2

    result = runner.invoke(cli.app, ["track", "export", "--out", "jobs.csv"])
    assert result.exit_code == 0 and "interview" in (tmp_path / "jobs.csv").read_text()

    assert runner.invoke(cli.app, ["track", "delete", "1"], input="n\n").exit_code == 1
    result = runner.invoke(cli.app, ["track", "delete", "1", "--files"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "Deleted job 1" in result.output and "Removed applications/a/" in result.output and not folder.exists()
    assert runner.invoke(cli.app, ["track", "delete", "1", "--yes"]).exit_code == 2


def test_cli_track_add(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "jd.md").write_text(JD.text)
    (tmp_path / "cv.pdf").write_bytes(b"%PDF mine")
    monkeypatch.setattr(cli, "_backend", lambda config, cache=True: FakeBackend([JOB_DATA]))
    result = CliRunner().invoke(cli.app, ["track", "add", "--jd", "jd.md", "--cv", "cv.pdf", "--date", "2026-10-20"])
    assert result.exit_code == 0, result.output
    assert "tracked as job 1, status applied" in result.output
    [row] = Tracker.from_config(Config(root=tmp_path)).rows()
    assert row.application.applied_at == dt.datetime(2026, 10, 20, 12)


def test_dashboard_metrics(tracker, config, tmp_path):
    for name, total in (("a", 8.0), ("b", 6.0), ("c", 7.0)):
        folder = tmp_path / "applications" / name
        jd = JobText(text=f"{name} " * 200, origin="x")
        tracker.record_apply(JOB, jd, folder, GATE, apply_output(folder, total), config)
    a, b, _ = (r.job.id for r in reversed(tracker.rows()))
    today = dt.date(2026, 11, 4)  # a Wednesday
    tracker.mark_applied(a, at=dt.datetime(2026, 11, 2, 9))
    tracker.mark_applied(b, at=dt.datetime(2026, 10, 20, 9))
    tracker.set_status(a, "interview")
    tracker.set_status(a, "rejected")  # still counts as a response and an interview
    stats = tracker.dashboard(weeks=4, today=today)
    assert (stats.jobs, stats.total_applied, stats.responded, stats.interviewed) == (3, 2, 1, 1)
    assert stats.response_rate == 0.5 and stats.by_status["generated"] == 1
    assert stats.weekly == [
        (dt.date(2026, 10, 12), 0), (dt.date(2026, 10, 19), 1), (dt.date(2026, 10, 26), 0), (dt.date(2026, 11, 2), 1)
    ]  # fmt: skip
    assert (stats.avg_score_applied, stats.avg_score_responded) == (7.0, 8.0)


def test_editing_details_keeps_the_ghosted_clock(tracker, config, tmp_path):
    folder = tmp_path / "applications" / "a"
    tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), config)
    tracker.mark_applied(1, at=dt.datetime.now() - dt.timedelta(days=31))
    tracker.update_application(1, contact="Sam (recruiter)", notes="  follow up  ")
    [row] = tracker.rows()
    assert row.application.contact == "Sam (recruiter)" and row.application.notes == "follow up"
    assert row.ghosted_suggested
    with pytest.raises(TrackerError):
        tracker.update_application(1, status="offer")
