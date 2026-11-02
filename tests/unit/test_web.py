import pytest
from fastapi.testclient import TestClient
from test_tracker import GATE, JD, JOB, JOB_DATA, apply_output

from shortlist.config import Config
from shortlist.llm import FakeBackend
from shortlist.tracker import Tracker
from shortlist.web.app import create_app

LONG_JD = "Globex is hiring a Data Engineer to build pipelines in Python and SQL. " * 6


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(root=tmp_path)


@pytest.fixture
def tracker(config) -> Tracker:
    return Tracker.from_config(config)


@pytest.fixture
def client(config, tracker, tmp_path) -> TestClient:
    folder = tmp_path / "applications" / "a"
    tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), config)
    (folder / "jd.md").write_text("<!-- source: x -->\n\nInitech <b>needs</b> Python.")
    (folder / "report.md").write_text("# Report\n\n**GO** <script>alert(1)</script>\n\n| a | b |\n|---|---|\n| 1 | 2 |\n")
    (tmp_path / "secret.txt").write_text("not for the browser")
    return TestClient(create_app(config), base_url="http://127.0.0.1")


def test_dashboard_and_total_applied(client):
    page = client.get("/")
    assert page.status_code == 200
    assert 'class="card stat hero"' in page.text and '<div class="value">0</div>' in page.text
    client.post("/jobs/1/status", data={"status": "applied", "channel": "LinkedIn"})
    assert '<div class="value">1</div>' in client.get("/").text
    assert "Recently applied" in client.get("/").text and "Initech" in client.get("/").text


def test_jobs_table_filters_and_search(client):
    page = client.get("/jobs")
    assert "Initech" in page.text and ">GO<" in page.text and "7.80" in page.text
    assert "Initech" not in client.get("/jobs", params={"status": "rejected"}).text
    assert "Initech" not in client.get("/jobs", params={"q": "globex"}).text
    assert "Initech" in client.get("/jobs", params={"q": "initech", "sort": "score"}).text


def test_job_detail_shows_documents_scores_and_safe_text(client):
    page = client.get("/jobs/1")
    assert page.status_code == 200
    assert 'data="/files/applications/a/final/CV.pdf#navpanes=0' in page.text and "Documents (not sent yet)" in page.text
    assert "No Kafka" in page.text and "must have coverage" in page.text
    assert "<table>" in page.text  # the report is rendered as Markdown…
    assert "<script>alert" not in page.text and "&lt;script&gt;" in page.text  # …with HTML escaped
    assert "Initech &lt;b&gt;needs&lt;/b&gt; Python." in page.text
    assert client.get("/jobs/99").status_code == 404


def test_mark_applied_freezes_and_shows_sent_documents(client, tmp_path):
    response = client.post("/jobs/1/status", data={"status": "applied", "channel": "site", "date": "2026-11-02"}, follow_redirects=False)
    assert response.status_code == 303 and "frozen" in response.headers["location"]
    assert (tmp_path / "applications" / "a" / "sent" / "CV.pdf").exists()
    page = client.get("/jobs/1")
    assert "Sent documents" in page.text and 'data="/files/applications/a/sent/CV.pdf#navpanes=0' in page.text
    assert "Applied 2026-11-02 via site" in page.text
    again = client.post("/jobs/1/status", data={"status": "applied"})
    assert "already marked as applied" in again.text


def test_status_buttons_and_details(client):
    client.post("/jobs/1/status", data={"status": "applied"})
    page = client.post("/jobs/1/status", data={"status": "interview", "note": "Friday 10:00"})
    assert "Status: interview." in page.text and "Friday 10:00" in page.text
    assert "Unknown status" in client.post("/jobs/1/status", data={"status": "hired"}).text
    assert "Not a date" in client.post("/jobs/1/status", data={"status": "offer", "date": "soon"}).text
    page = client.post("/jobs/1/details", data={"contact": "Sam", "salary": "€70k", "notes": "Nice team"})
    assert "Saved." in page.text and 'value="Sam"' in page.text and "Nice team</textarea>" in page.text


def test_delete_job(client, tracker, tmp_path):
    folder = tmp_path / "applications" / "a"
    client.post("/jobs/1/status", data={"status": "applied"})
    assert "Delete job 1" in client.get("/jobs/1").text and "frozen sent/ copies" in client.get("/jobs/1").text
    page = client.post("/jobs/1/delete")
    assert "Deleted job 1; its files are still in applications/." in page.text and folder.exists()
    assert "Initech" not in client.get("/jobs").text and client.get("/jobs/1").status_code == 404
    assert "No job with id 1" in client.post("/jobs/1/delete").text

    run = tracker.record_apply(JOB, JD, folder, GATE, apply_output(folder), Config(root=tmp_path))
    page = client.post(f"/jobs/{run.job_id}/delete", data={"files": "true"})
    assert f"Deleted job {run.job_id} and 1 folder(s)." in page.text and not folder.exists()


def test_files_are_served_only_from_applications(client):
    pdf = client.get("/files/applications/a/final/CV.pdf")
    assert pdf.status_code == 200 and pdf.headers["content-disposition"].startswith("inline")
    assert client.get("/files/applications/a/final/CV.pdf", params={"download": 1}).headers["content-disposition"].startswith("attachment")
    assert client.get("/files/secret.txt").status_code == 404
    assert client.get("/files/applications/../secret.txt").status_code == 404
    assert client.get("/files/shortlist.db").status_code == 404


def test_export_csv(client):
    response = client.get("/export.csv")
    assert response.headers["content-type"].startswith("text/csv")
    assert response.text.startswith("id,company") and "Initech" in response.text


def test_add_without_parsing(client, tracker):
    files = {"cv": ("my_cv.pdf", b"%PDF mine", "application/pdf")}
    data = {"jd": LONG_JD, "company": "Globex", "title": "Data Engineer", "channel": "email", "date": "2026-10-28"}
    response = client.post("/add", data=data, files=files, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/jobs/2")
    row = tracker.detail(2).row
    assert (row.job.company, row.status, row.application.channel) == ("Globex", "applied", "email")
    assert tracker.detail(2).documents[0].path.endswith("sent/my_cv.pdf")


def test_add_checks_its_input(client):
    pdf = {"cv": ("cv.pdf", b"%PDF", "application/pdf")}
    assert "too short" in client.post("/add", data={"jd": "short", "company": "G", "title": "T"}, files=pdf).text
    assert "must be a PDF" in client.post("/add", data={"jd": LONG_JD, "company": "G", "title": "T"}, files={"cv": ("cv.docx", b"x")}).text
    assert "Enter the company and the role" in client.post("/add", data={"jd": LONG_JD}, files=pdf).text
    bad_url = {"jd": LONG_JD, "company": "G", "title": "T", "url": "javascript:alert(1)"}
    assert "must start with http" in client.post("/add", data=bad_url, files=pdf).text


def test_add_parses_the_description_when_company_is_missing(config, tracker):
    backend = FakeBackend([JOB_DATA | {"company": "Globex"}])
    client = TestClient(create_app(config, backend=lambda: backend), base_url="http://127.0.0.1")
    response = client.post("/add", data={"jd": LONG_JD}, files={"cv": ("cv.pdf", b"%PDF", "application/pdf")})
    assert response.status_code == 200 and "Added and marked as applied." in response.text
    assert tracker.rows()[0].job.company == "Globex" and len(backend.calls) == 1


def test_foreign_hosts_and_cross_site_posts_are_refused(config, client):
    assert TestClient(create_app(config), base_url="http://evil.example").get("/").status_code == 400
    assert client.post("/jobs/1/status", data={"status": "skipped"}, headers={"origin": "https://evil.example"}).status_code == 403
    assert client.post("/jobs/1/status", data={"status": "skipped"}, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    ok = client.post("/jobs/1/status", data={"status": "skipped"}, headers={"origin": "http://127.0.0.1:8765"})
    assert ok.status_code == 200 and "Status: skipped." in ok.text


# --- New application ---------------------------------------------------------------


@pytest.fixture
def runner_client(config, tmp_path):
    from test_apply import FILES
    from test_evals import responder

    for name, text in FILES.items():
        (tmp_path / "toolbox" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "toolbox" / name).write_text(text)
    backend = FakeBackend(responder)
    return TestClient(create_app(config, backend=lambda: backend), base_url="http://127.0.0.1")


def test_new_application_checks_its_input(client, runner_client):
    assert "disabled" in client.get("/new").text  # no Claude, no generating
    assert "needs Claude" in client.post("/new", data={"jd": LONG_JD}).text
    assert "not both" in runner_client.post("/new", data={"url": "https://x.example/1", "jd": LONG_JD}).text
    assert "must start with http" in runner_client.post("/new", data={"url": "javascript:alert(1)"}).text
    assert "too short" in runner_client.post("/new", data={"jd": "Engineer wanted"}).text
    assert runner_client.get("/runs/9").status_code == 404


def test_new_application_checks_fit_first_then_writes_on_request(runner_client, tracker):
    from test_apply import JD

    response = runner_client.post("/new", data={"jd": JD * 5}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/runs/1"
    runner = runner_client.app.state.runner
    runner.wait()
    page = runner_client.get("/runs/1")
    assert "Strong fit" in page.text and "PASSED" in page.text and "100%" in page.text and "Write CV &amp; letter" in page.text
    assert tracker.rows()[0].run.verdict == "PASSED" and not any(s.startswith("Iteration") for s in runner.get(1).steps)
    assert "Write CV &amp; letter" in runner_client.get("/jobs/1").text  # also offered on the job page

    assert runner_client.post("/runs/1/write", follow_redirects=False).headers["location"] == "/runs/1"
    runner.wait()
    done = runner_client.get("/runs/1", follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"].startswith("/jobs/1?msg=GO")
    page = runner_client.get(done.headers["location"])
    assert "scored 7.80" in page.text and "Documents (not sent yet)" in page.text and "Write CV &amp; letter" not in page.text
    assert any(s.startswith("Iteration 1 scored") for s in runner.get(1).steps)
    assert tracker.rows()[0].run.verdict == "GO"
    assert "waiting for a decision" in runner_client.post("/runs/1/write").text


def test_new_application_can_write_straight_after_a_passing_check(runner_client):
    from test_apply import JD

    runner_client.post("/new", data={"jd": JD * 5, "auto": "true"})
    runner_client.app.state.runner.wait()
    assert runner_client.get("/runs/1", follow_redirects=False).headers["location"].startswith("/jobs/1?msg=GO")


def test_new_application_stopped_by_the_gate_can_be_written_anyway(runner_client, tracker):
    from test_apply import JD

    runner_client.post("/new", data={"jd": "STAFF " + JD * 5, "auto": "true"})  # auto never overrides a stop
    runner = runner_client.app.state.runner
    runner.wait()
    page = runner_client.get("/runs/1")
    assert "STOPPED" in page.text and "Weak fit" in page.text and "Write it anyway" in page.text
    assert tracker.rows()[0].run.verdict == "GATED"
    assert "Write CV &amp; letter" not in runner_client.get("/jobs/1").text
    runner_client.post("/runs/1/write")
    runner.wait()
    assert runner.get(1).state == "done"


def test_new_application_reports_failures(runner_client, tmp_path):
    (tmp_path / "toolbox" / "profile.md").unlink()
    runner_client.post("/new", data={"jd": LONG_JD})
    runner_client.app.state.runner.wait()
    page = runner_client.get("/runs/1")
    assert "FAILED" in page.text and "The toolbox has errors" in page.text
