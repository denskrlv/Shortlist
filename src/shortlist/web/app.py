"""The local tracker UI (PLAN.md §9a): `shortlist ui` → http://127.0.0.1:8765.

Server-rendered pages and plain HTML forms (post, then redirect), no JavaScript
and no external assets. New application runs `apply` in a background thread: a
fit check first, then (on your click, or automatically when it passes) the writing.
Its progress page refreshes itself until the run lands on the job page. Application
questions are answered on the job page, synchronously (about a minute). Bound to localhost; requests with a foreign Host or a
cross-site Origin are refused, and files are served only from `applications/`.
"""

from __future__ import annotations

import datetime as dt
import io
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode, urlparse

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from starlette.middleware.trustedhost import TrustedHostMiddleware

from shortlist.applications import application_dir, read_jd, write_jd, write_json
from shortlist.config import Config
from shortlist.job.ingest import IngestError, JobText, MIN_CHARS
from shortlist.job.parse import JobSpec, parse_job
from shortlist.llm import LLMBackend, LLMError
from shortlist.pipeline.answer import Question, answer_job, load_answers
from shortlist.pipeline.scoring import CV_WEIGHTS, LETTER_WEIGHTS
from shortlist.toolbox.check import unusable_reason
from shortlist.toolbox.loader import load_toolbox
from shortlist.tracker import STATUSES, Tracker, TrackerError

from .runs import ApplyRunner

HERE = Path(__file__).parent
LOCAL_HOSTS = ["127.0.0.1", "localhost"]
# Next steps offered as one-click buttons; every status stays reachable from the full form.
NEXT_STEPS = {
    "generated": ["skipped"],
    "applied": ["screening", "interview", "rejected", "ghosted", "withdrawn"],
    "screening": ["interview", "rejected", "ghosted", "withdrawn"],
    "interview": ["offer", "rejected", "withdrawn"],
    "offer": ["accepted", "withdrawn"],
    "ghosted": ["screening", "interview", "rejected"],
}
SORTS = {
    "updated": lambda r: r.days_since_update,
    "company": lambda r: r.job.company.lower(),
    "score": lambda r: -(r.run.score if r.run and r.run.score is not None else -1),
    "status": lambda r: STATUSES.index(r.status) if r.status in STATUSES else len(STATUSES),
    "applied": lambda r: -(r.application.applied_at.timestamp() if r.application and r.application.applied_at else 0),
    "created": lambda r: -r.job.id,
}

_markdown = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


def _date(value: str) -> dt.datetime | None:
    value = value.strip()
    if not value:
        return None
    try:
        return dt.datetime.combine(dt.date.fromisoformat(value), dt.time(12))
    except ValueError as e:
        raise TrackerError(f"Not a date: {value} (use YYYY-MM-DD).") from e


def _back(path: str, **params: str) -> RedirectResponse:
    query = urlencode({k: v for k, v in params.items() if v})
    return RedirectResponse(f"{path}?{query}" if query else path, status_code=303)


FormList = Annotated[list[str], Form()]  # a field repeated once per block; FastAPI copies the [] default
QUESTION_SLOTS = 3  # empty question blocks per form; the UI has no JavaScript to add more
DEFAULT_LIMITS = {"words": 150, "chars": 1000}


def _questions(texts: list[str], limits: list[str], units: list[str]) -> list[Question]:
    """The filled-in question blocks of a form; a blank limit takes the unit's default."""
    questions = []
    for text, limit, unit in zip(texts, limits, units, strict=False):
        if not text.strip():
            continue
        if unit not in DEFAULT_LIMITS:
            raise ValueError(f"Unknown unit {unit!r}.")
        if limit.strip() and not (limit.strip().isdigit() and int(limit) > 0):
            raise ValueError(f"The limit for \"{text.strip()}\" must be a positive whole number.")
        questions.append(Question(text=text.strip(), limit=int(limit) if limit.strip() else DEFAULT_LIMITS[unit], unit=unit))
    return questions


def score_class(score: float | None, threshold: float) -> str:
    if score is None:
        return ""
    return "good" if score >= threshold else "close" if score >= threshold - 1 else "low"


def create_app(
    config: Config,
    *,
    backend: Callable[[], LLMBackend] | None = None,
    allowed_hosts: list[str] | None = None,
) -> FastAPI:
    """`backend` makes the LLM client for New application and for parsing in Add (neither works without it)."""
    tracker = Tracker.from_config(config)
    runner = ApplyRunner(config, backend) if backend is not None else None
    applications = config.applications_path.resolve()
    hosts = allowed_hosts or LOCAL_HOSTS
    app = FastAPI(title="Shortlist", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)  # DNS rebinding

    @app.middleware("http")
    async def same_origin_posts(request: Request, call_next):
        # Another site open in your browser must not be able to post forms here.
        if request.method == "POST":
            origin = request.headers.get("origin")
            if request.headers.get("sec-fetch-site") == "cross-site" or (origin and urlparse(origin).hostname not in hosts):
                return Response("Cross-site request refused.", status_code=403)
        return await call_next(request)

    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["markdown"] = _markdown.render
    templates.env.globals.update(question_slots=QUESTION_SLOTS, default_limits=DEFAULT_LIMITS, statuses=STATUSES, threshold=config.loop.threshold, ghosted_days=config.tracker.ghosted_after_days)
    templates.env.globals["score_class"] = lambda score: score_class(score, config.loop.threshold)
    templates.env.globals["active_runs"] = runner.active if runner else list
    app.state.runner = runner

    def page(request: Request, name: str, **context) -> HTMLResponse:
        context |= {"msg": request.query_params.get("msg", ""), "error": request.query_params.get("error", "")}
        return templates.TemplateResponse(request, name, context)

    def file_url(stored: str | None) -> str | None:
        if not stored:
            return None
        path = tracker.path(stored).resolve()
        return f"/files/{tracker.rel(path)}" if path.is_file() and path.is_relative_to(applications) else None

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        stats = tracker.dashboard()
        peak = max((n for _, n in stats.weekly), default=0)
        recent = sorted((r for r in tracker.rows() if r.application and r.application.applied_at), key=SORTS["applied"])[:5]
        quiet = [r for r in tracker.rows() if r.ghosted_suggested]
        return page(request, "dashboard.html", stats=stats, peak=peak, recent=recent, quiet=quiet)

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs(request: Request, status: str = "", verdict: str = "", q: str = "", sort: str = "created"):
        rows = tracker.rows(status=status or None, verdict=verdict or None)
        if q:
            needle = q.lower()
            rows = [r for r in rows if needle in f"{r.job.company} {r.job.title} {r.job.location}".lower()]
        rows.sort(key=SORTS.get(sort, SORTS["created"]))
        verdicts = sorted({r.run.verdict for r in tracker.rows() if r.run})
        return page(
            request, "jobs.html", rows=rows, status=status, verdict=verdict, q=q, sort=sort, verdicts=verdicts,
            total_applied=tracker.dashboard().total_applied,
        )  # fmt: skip

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_detail(request: Request, job_id: int):
        try:
            detail = tracker.detail(job_id)
        except TrackerError as e:
            raise HTTPException(404, str(e)) from e
        folder = tracker.path(detail.row.job.folder)
        jd_path, report_path = folder / "jd.md", folder / "report.md"
        apply_runs = [r for r in detail.runs if r.kind == "apply"]
        latest = apply_runs[-1] if apply_runs else None
        app_row = detail.row.application
        sent_run = next((r for r in detail.runs if app_row and r.id == app_row.run_id), latest)
        documents = [(d.kind, file_url(d.path), d) for d in detail.documents if d.kind != "answers"]
        sent_answers = next((d for d in detail.documents if d.kind == "answers"), None)
        if not documents and sent_run:
            documents = [(k, file_url(p), None) for k, p in (("cv", sent_run.cv_path), ("letter", sent_run.letter_path))]
        return page(
            request,
            "job.html",
            d=detail,
            row=detail.row,
            jd=read_jd(jd_path) if jd_path.exists() else None,
            report=report_path.read_text(encoding="utf-8") if report_path.exists() else None,
            latest=latest,
            apply_runs=apply_runs,
            criteria=[(name, w) for name, w in CV_WEIGHTS.items()],
            letter_criteria=[(name, w) for name, w in LETTER_WEIGHTS.items()],
            documents=[(k, url, doc) for k, url, doc in documents if url],
            next_steps=NEXT_STEPS.get(detail.row.status, []),
            can_write=runner is not None and not apply_runs,
            answers=load_answers(folder),
            sent_answers=(sent_answers, file_url(sent_answers.path)) if sent_answers else None,
            can_answer=backend is not None,
            today=dt.date.today().isoformat(),
        )

    @app.post("/jobs/{job_id}/status")
    def change_status(
        job_id: int,
        status: Annotated[str, Form()],
        note: Annotated[str, Form()] = "",
        date: Annotated[str, Form()] = "",
        channel: Annotated[str, Form()] = "",
    ):
        try:
            if status == "applied":
                _, docs = tracker.mark_applied(job_id, channel=channel, note=note, at=_date(date))
                msg = f"Marked as applied; {len(docs)} document(s) frozen in sent/."
            else:
                tracker.set_status(job_id, status, note=note, at=_date(date))
                msg = f"Status: {status}."
        except TrackerError as e:
            return _back(f"/jobs/{job_id}", error=str(e))
        return _back(f"/jobs/{job_id}", msg=msg)

    @app.post("/jobs/{job_id}/details")
    def edit_details(
        job_id: int,
        channel: Annotated[str, Form()] = "",
        contact: Annotated[str, Form()] = "",
        salary: Annotated[str, Form()] = "",
        notes: Annotated[str, Form()] = "",
    ):
        try:
            tracker.update_application(job_id, channel=channel, contact=contact, salary=salary, notes=notes)
        except TrackerError as e:
            return _back(f"/jobs/{job_id}", error=str(e))
        return _back(f"/jobs/{job_id}", msg="Saved.")

    @app.post("/jobs/{job_id}/answers")
    def answer(
        job_id: int,
        question: FormList = [],
        limit: FormList = [],
        unit: FormList = [],
    ):
        # Synchronous: one write, one fact check (and a repair if needed) take about a minute.
        if backend is None:
            return _back(f"/jobs/{job_id}", error="Answering needs Claude; start the UI with `shortlist ui`.")
        try:
            asked = _questions(question, limit, unit)
        except ValueError as e:
            return _back(f"/jobs/{job_id}", error=str(e))
        if not asked:
            return _back(f"/jobs/{job_id}", error="Write at least one question.")
        toolbox = load_toolbox(config.toolbox_path)
        if reason := unusable_reason(toolbox):
            return _back(f"/jobs/{job_id}", error=reason)
        try:
            folder = tracker.path(tracker.detail(job_id).row.job.folder)
            answers = answer_job(
                backend(), toolbox, folder, asked,
                model=config.models.generator, verifier_model=config.models.verifier, effort=config.models.generator_effort,
            )  # fmt: skip
        except TrackerError as e:
            raise HTTPException(404, str(e)) from e
        except (FileNotFoundError, LLMError) as e:
            return _back(f"/jobs/{job_id}", error=f"Couldn't answer: {e}")
        dropped = sum(a.status == "dropped" for a in answers)
        msg = f"Answered {len(answers) - dropped} of {len(answers)} question(s)."
        if dropped or any(a.missing for a in answers):
            msg += " Some need facts the toolbox doesn't have; add them to situation.md and ask again."
        return _back(f"/jobs/{job_id}", msg=msg)

    @app.post("/jobs/{job_id}/delete")
    def delete_job(job_id: int, files: Annotated[bool, Form()] = False):
        if runner and any(r.job_id == job_id for r in runner.active()):
            return _back(f"/jobs/{job_id}", error="A run for this job is still going; delete it once it's finished.")
        try:
            removed = tracker.delete(job_id, files_in=applications if files else None)
        except TrackerError as e:
            return _back("/jobs", error=str(e))
        return _back("/jobs", msg=f"Deleted job {job_id}" + (f" and {len(removed)} folder(s)." if files else "; its files are still in applications/."))

    @app.get("/new", response_class=HTMLResponse)
    def new_form(request: Request):
        return page(request, "new.html", can_run=runner is not None)

    @app.post("/new")
    def new(
        url: Annotated[str, Form()] = "",
        jd: Annotated[str, Form()] = "",
        auto: Annotated[bool, Form()] = False,
        question: FormList = [],
        limit: FormList = [],
        unit: FormList = [],
    ):
        url, text = url.strip(), jd.strip()
        if runner is None:
            return _back("/new", error="Generating needs Claude; start the UI with `shortlist ui`.")
        if url and text:
            return _back("/new", error="Give either a URL or the pasted description, not both.")
        if url and not url.startswith(("http://", "https://")):
            return _back("/new", error="The posting URL must start with http:// or https://.")
        if not url and len(text) < MIN_CHARS:
            return _back("/new", error=f"Paste the whole job description ({len(text)} characters is too short), or give its URL.")
        try:
            questions = _questions(question, limit, unit)
        except ValueError as e:
            return _back("/new", error=str(e))
        run = runner.start(url=url, text=text, auto=auto, questions=questions)
        return _back(f"/runs/{run.id}")

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, run_id: int):
        run = runner.get(run_id) if runner else None
        if run is None:
            raise HTTPException(404, "No such run (runs are forgotten when the UI restarts; finished ones are in Jobs).")
        if run.state == "done" and run.job_id is not None:
            answered = " Your answers are under Application questions." if run.questions else ""
            return _back(f"/jobs/{run.job_id}", msg=f"{run.recommendation}: scored {run.score:.2f}. Read the report, then check the PDFs.{answered}")
        shown = tracker.rel(run.folder) if run.folder else None
        requirements = {r.id: r for r in run.job.must_haves + run.job.nice_to_haves} if run.job else {}
        return page(
            request, "run.html", run=run, ahead=runner.ahead_of(run), folder=shown, requirements=requirements,
            min_coverage=config.gate.min_coverage,
        )  # fmt: skip

    @app.post("/runs/{run_id}/write")
    def write_run(run_id: int):
        run = runner.get(run_id) if runner else None
        if run is None:
            raise HTTPException(404, "No such run.")
        if not runner.write(run):
            where = f"/jobs/{run.job_id}" if run.state == "done" and run.job_id else f"/runs/{run_id}"
            return _back(where, error="This run isn't waiting for a decision.")
        return _back(f"/runs/{run_id}")

    @app.get("/add", response_class=HTMLResponse)
    def add_form(request: Request):
        return page(request, "add.html", today=dt.date.today().isoformat(), can_parse=backend is not None)

    @app.post("/add")
    async def add(
        jd: Annotated[str, Form()],
        cv: UploadFile,
        letter: UploadFile | None = None,
        company: Annotated[str, Form()] = "",
        title: Annotated[str, Form()] = "",
        location: Annotated[str, Form()] = "",
        url: Annotated[str, Form()] = "",
        channel: Annotated[str, Form()] = "",
        date: Annotated[str, Form()] = "",
        note: Annotated[str, Form()] = "",
    ):
        text = jd.strip()
        try:
            if url.strip() and not url.strip().startswith(("http://", "https://")):
                raise TrackerError("The posting URL must start with http:// or https://.")
            if len(text) < MIN_CHARS:
                raise IngestError(f"The job description is too short ({len(text)} characters); paste all of it.")
            uploads = {"cv": cv} | ({"letter": letter} if letter is not None and letter.filename else {})
            for kind, upload in uploads.items():
                if not (upload.filename or "").lower().endswith(".pdf"):
                    raise TrackerError(f"The {kind} must be a PDF.")
            if company.strip() and title.strip():
                job = JobSpec.manual(title.strip(), company.strip(), location.strip())
            elif backend is not None:
                job = parse_job(backend(), text, model=config.models.parser)  # ~20 s with claude -p
            else:
                raise TrackerError("Enter the company and the role (parsing isn't available here).")
            when = _date(date)
            folder = application_dir(applications, job.company, job.title, jd_text=text)
            write_jd(folder, text, url.strip() or "pasted in the UI")
            write_json(folder / "job.json", job)
            with tempfile.TemporaryDirectory() as tmp:
                paths = {}
                for kind, upload in uploads.items():
                    paths[kind] = Path(tmp) / Path(upload.filename).name
                    paths[kind].write_bytes(await upload.read())
                row = tracker.add_manual(
                    job, JobText(text, origin="ui", url=url.strip() or None), folder, paths["cv"], paths.get("letter"),
                    channel=channel, note=note, at=when,
                )  # fmt: skip
        except (IngestError, TrackerError, LLMError) as e:
            return _back("/add", error=str(e))
        return _back(f"/jobs/{row.id}", msg="Added and marked as applied.")

    @app.get("/files/{path:path}")
    def files(path: str, download: bool = False):
        target = (config.root / path).resolve()
        if not target.is_relative_to(applications) or not target.is_file():
            raise HTTPException(404, "Not found")
        disposition = "attachment" if download else "inline"
        return FileResponse(target, filename=target.name, content_disposition_type=disposition)

    @app.get("/export.csv")
    def export():
        out = io.StringIO()
        tracker.export_csv(out)
        headers = {"Content-Disposition": f'attachment; filename="shortlist-{dt.date.today().isoformat()}.csv"'}
        return Response(out.getvalue(), media_type="text/csv", headers=headers)

    return app
