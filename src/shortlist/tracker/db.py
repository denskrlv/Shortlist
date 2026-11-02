"""The tracker database: every gate and apply run, and what you did with each job.

Applying is always your action: `mark_applied` freezes the final PDFs into the
job's `sent/` folder (read-only, hashed), so later regenerations can't change
what you actually sent.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from sqlalchemy import Engine
from sqlmodel import Session, SQLModel, create_engine, select

from shortlist.applications import ANSWERS_MD

from .models import RESPONDED, STATUSES, WAITING, Application, Document, Job, Run, StatusEvent, now

INTERVIEWED = ("interview", "offer", "accepted")

if TYPE_CHECKING:
    from shortlist.config import Config
    from shortlist.job.ingest import JobText
    from shortlist.job.parse import JobSpec
    from shortlist.pipeline.apply import ApplyOutput
    from shortlist.pipeline.gate import GateResult


class TrackerError(ValueError):
    pass


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass
class JobRow:
    job: Job
    run: Run | None  # latest run
    application: Application | None
    days_since_update: int
    ghosted_suggested: bool

    @property
    def status(self) -> str:
        return self.application.status if self.application else "–"


@dataclass
class Dashboard:
    jobs: int
    total_applied: int
    by_status: dict[str, int]
    weekly: list[tuple[dt.date, int]]  # Monday of each week → applications sent that week, oldest first
    responded: int  # applied jobs that ever reached screening or further
    interviewed: int
    ghosted_suggested: int
    avg_score_applied: float | None  # judge score of the documents you sent
    avg_score_responded: float | None

    @property
    def response_rate(self) -> float | None:
        return self.responded / self.total_applied if self.total_applied else None

    @property
    def interview_rate(self) -> float | None:
        return self.interviewed / self.total_applied if self.total_applied else None


@dataclass
class JobDetail:
    row: JobRow
    runs: list[Run]
    events: list[StatusEvent]
    documents: list[Document]


class Tracker:
    def __init__(self, db_path: Path, root: Path, *, ghosted_after_days: int = 21):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.root = root.resolve()
        self.ghosted_after_days = ghosted_after_days
        self.engine: Engine = create_engine(f"sqlite:///{db_path}")
        SQLModel.metadata.create_all(self.engine)

    @classmethod
    def from_config(cls, config: Config) -> Tracker:
        return cls(config.db_path, config.root, ghosted_after_days=config.tracker.ghosted_after_days)

    def _session(self) -> Session:
        return Session(self.engine, expire_on_commit=False)

    def rel(self, path: Path) -> str:
        path = path.resolve()
        return str(path.relative_to(self.root)) if path.is_relative_to(self.root) else str(path)

    def path(self, stored: str) -> Path:
        return self.root / stored

    # --- recording runs ----------------------------------------------------------

    def _job(self, s: Session, job: JobSpec, jd: JobText, folder: Path) -> Job:
        digest = hashlib.sha256(jd.text.strip().encode()).hexdigest()
        row = s.exec(select(Job).where(Job.jd_sha256 == digest)).first() or Job(jd_sha256=digest, company="", title="", folder="")
        row.company, row.title, row.location = job.company, job.title, job.location or ""
        row.source_url = jd.url or row.source_url
        row.folder = self.rel(folder)
        row.spec = job.model_dump(mode="json")
        s.add(row)
        s.flush()
        return row

    def record_gate(self, job: JobSpec, jd: JobText, folder: Path, result: GateResult) -> Run:
        with self._session() as s:
            row = self._job(s, job, jd, folder)
            run = Run(
                job_id=row.id,
                kind="gate",
                verdict="PASSED" if result.passed else "GATED",
                must_have_coverage=result.must_have_coverage,
                missing_must_haves=result.missing_must_haves,
                reasons=result.reasons,
                folder=self.rel(folder),
            )
            s.add(run)
            s.commit()
            return run

    def record_apply(self, job: JobSpec, jd: JobText, folder: Path, gate: GateResult, out: ApplyOutput, config: Config) -> Run:
        best = out.best.judgement
        criteria = {name: c.score for name, c in best.reply.cv}
        if best.reply.letter is not None:
            criteria |= {f"letter_{name}": c.score for name, c in best.reply.letter}
        with self._session() as s:
            row = self._job(s, job, jd, folder)
            run = Run(
                job_id=row.id,
                kind="apply",
                verdict=out.recommendation,
                score=best.total,
                stop_reason=out.stop,
                iterations=len(out.iterations),
                history=[i.total for i in out.iterations],
                criteria=criteria,
                must_have_coverage=gate.must_have_coverage,
                missing_must_haves=best.score.missing_must_haves,
                real_gaps=[w.issue for w in best.real_gaps],
                settings={
                    "threshold": config.loop.threshold,
                    "max_iterations": config.loop.max_iterations,
                    "models": config.models.model_dump(),
                    "cv_theme": config.output.cv_theme,
                },
                folder=self.rel(folder),
                cv_path=self.rel(out.final_cv),
                letter_path=self.rel(out.final_letter),
            )
            s.add(run)
            s.flush()
            app = s.exec(select(Application).where(Application.job_id == row.id)).first()
            if app is None:
                app = Application(job_id=row.id, run_id=run.id)
                s.add(app)
                s.flush()
                s.add(StatusEvent(application_id=app.id, to_status="generated"))
            elif app.applied_at is None:
                app.run_id = run.id  # not sent yet: the newest documents are the ones you'd send
                s.add(app)
            s.commit()
            return run

    # --- status changes ------------------------------------------------------------

    def _application(self, s: Session, job_id: int) -> Application:
        if s.get(Job, job_id) is None:
            raise TrackerError(f"No job with id {job_id}.")
        app = s.exec(select(Application).where(Application.job_id == job_id)).first()
        if app is None:
            app = Application(job_id=job_id, status="generated")
            s.add(app)
            s.flush()
        return app

    def _move(self, s: Session, app: Application, status: str, note: str, at: dt.datetime | None) -> None:
        if status not in STATUSES:
            raise TrackerError(f"Unknown status {status!r}. Use one of: {', '.join(STATUSES)}.")
        s.add(StatusEvent(application_id=app.id, from_status=app.status, to_status=status, at=at or now(), note=note))
        app.status = status
        app.updated_at = at or now()
        if note:
            app.notes = f"{app.notes}\n{note}".strip()
        s.add(app)

    def set_status(self, job_id: int, status: str, *, note: str = "", at: dt.datetime | None = None) -> Application:
        if status == "applied":
            return self.mark_applied(job_id, note=note, at=at)[0]
        with self._session() as s:
            app = self._application(s, job_id)
            self._move(s, app, status, note, at)
            s.commit()
            return app

    def _freeze(self, s: Session, app: Application, folder: Path, files: dict[str, Path], at: dt.datetime) -> list[Document]:
        sent = folder / "sent"
        sent.mkdir(parents=True, exist_ok=True)
        documents = []
        for kind, source in files.items():
            target = sent / source.name
            if target.exists():
                target.chmod(stat.S_IWUSR | stat.S_IRUSR)
            shutil.copyfile(source, target)
            target.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)  # read-only: this is what you sent
            doc = Document(application_id=app.id, kind=kind, path=self.rel(target), sha256=sha256(target), frozen_at=at)
            s.add(doc)
            documents.append(doc)
        return documents

    def mark_applied(
        self, job_id: int, *, channel: str = "", note: str = "", at: dt.datetime | None = None
    ) -> tuple[Application, list[Document]]:
        """You applied: freeze the final PDFs of the application's run (and answers.md, if any) and record it."""
        at = at or now()
        with self._session() as s:
            app = self._application(s, job_id)
            if app.applied_at is not None:
                raise TrackerError(f"Job {job_id} is already marked as applied (on {app.applied_at:%Y-%m-%d}).")
            run = s.get(Run, app.run_id) if app.run_id else None
            if run is None or not run.cv_path:
                raise TrackerError(f"Job {job_id} has no generated documents. Use `shortlist track add` for outside applications.")
            files = {"cv": self.path(run.cv_path)}
            if run.letter_path:
                files["letter"] = self.path(run.letter_path)
            missing = [str(p) for p in files.values() if not p.exists()]
            if missing:
                raise TrackerError(f"Can't freeze what you sent; missing: {', '.join(missing)}")
            if (answers := self.path(run.folder) / ANSWERS_MD).exists():
                files["answers"] = answers
            documents = self._freeze(s, app, self.path(run.folder), files, at)
            app.applied_at, app.channel = at, channel or app.channel
            self._move(s, app, "applied", note, at)
            s.commit()
            return app, documents

    def add_manual(
        self,
        job: JobSpec,
        jd: JobText,
        folder: Path,
        cv: Path,
        letter: Path | None = None,
        *,
        channel: str = "",
        note: str = "",
        at: dt.datetime | None = None,
    ) -> Job:
        """A job you applied to outside the tool, with the PDFs you used."""
        at = at or now()
        with self._session() as s:
            row = self._job(s, job, jd, folder)
            app = self._application(s, row.id)
            if app.applied_at is not None:
                raise TrackerError(f"This job (id {row.id}) is already marked as applied.")
            files = {"cv": cv} | ({"letter": letter} if letter else {})
            self._freeze(s, app, folder, files, at)
            app.applied_at, app.channel = at, channel
            self._move(s, app, "applied", note, at)
            s.commit()
            return row

    # --- deleting ------------------------------------------------------------------

    def delete(self, job_id: int, *, files_in: Path | None = None) -> list[Path]:
        """Forget a job: its runs, application, timeline and sent-document records.

        With `files_in`, also remove the job's folders inside it (sent copies
        included), unless another job uses the same folder. Returns those folders.
        """
        with self._session() as s:
            job = s.get(Job, job_id)
            if job is None:
                raise TrackerError(f"No job with id {job_id}.")
            runs = s.exec(select(Run).where(Run.job_id == job_id)).all()
            app = s.exec(select(Application).where(Application.job_id == job_id)).first()
            if app is not None:
                for row in [*s.exec(select(StatusEvent).where(StatusEvent.application_id == app.id)).all(),
                            *s.exec(select(Document).where(Document.application_id == app.id)).all()]:  # fmt: skip
                    s.delete(row)
                s.delete(app)
                s.flush()
            for run in runs:
                s.delete(run)
            folders = {job.folder, *(r.folder for r in runs)}
            s.delete(job)
            s.flush()
            shared = {j.folder for j in s.exec(select(Job)).all()} | {r.folder for r in s.exec(select(Run)).all()}
            s.commit()
        if files_in is None:
            return []
        base = files_in.resolve()
        removed = []
        for stored in sorted(folders - shared):
            folder = self.path(stored).resolve()
            if folder.is_dir() and folder.is_relative_to(base) and folder != base:
                shutil.rmtree(folder)  # sent/ files are read-only, but their directory isn't
                removed.append(folder)
        return removed

    # --- reading -------------------------------------------------------------------

    def _row(self, s: Session, job: Job) -> JobRow:
        run = s.exec(select(Run).where(Run.job_id == job.id).order_by(Run.id.desc())).first()
        app = s.exec(select(Application).where(Application.job_id == job.id)).first()
        last = app.updated_at if app else (run.created_at if run else job.created_at)
        days = (now() - last).days
        ghosted = bool(app and app.status in WAITING and days >= self.ghosted_after_days)
        return JobRow(job, run, app, days, ghosted)

    def rows(self, *, status: str | None = None, verdict: str | None = None) -> list[JobRow]:
        with self._session() as s:
            jobs = s.exec(select(Job).order_by(Job.id.desc())).all()
            rows = [self._row(s, j) for j in jobs]
        if status:
            rows = [r for r in rows if r.status == status]
        if verdict:
            rows = [r for r in rows if r.run and r.run.verdict == verdict]
        return rows

    def detail(self, job_id: int) -> JobDetail:
        with self._session() as s:
            job = s.get(Job, job_id)
            if job is None:
                raise TrackerError(f"No job with id {job_id}.")
            row = self._row(s, job)
            runs = s.exec(select(Run).where(Run.job_id == job_id).order_by(Run.id)).all()
            events, documents = [], []
            if row.application:
                app_id = row.application.id
                events = s.exec(select(StatusEvent).where(StatusEvent.application_id == app_id).order_by(StatusEvent.id)).all()
                documents = s.exec(select(Document).where(Document.application_id == app_id).order_by(Document.id)).all()
            return JobDetail(row, list(runs), list(events), list(documents))

    def stats(self) -> dict[str, int]:
        """Counts per status, plus `total_applied`: every job you applied to, whatever happened next."""
        with self._session() as s:
            apps = s.exec(select(Application)).all()
            jobs = len(s.exec(select(Job)).all())
        counts = {status: sum(a.status == status for a in apps) for status in STATUSES}
        return {"jobs": jobs, "total_applied": sum(a.applied_at is not None for a in apps), **counts}

    def dashboard(self, *, weeks: int = 12, today: dt.date | None = None) -> Dashboard:
        """Totals for the UI. Responses count from the timeline, so a rejection after an interview still counts."""
        today = today or dt.date.today()
        with self._session() as s:
            apps = s.exec(select(Application)).all()
            events = s.exec(select(StatusEvent)).all()
            runs = {r.id: r for r in s.exec(select(Run)).all()}
            jobs = len(s.exec(select(Job)).all())
        reached: dict[int, set[str]] = {}
        for e in events:
            reached.setdefault(e.application_id, set()).add(e.to_status)
        applied = [a for a in apps if a.applied_at is not None]
        responded = [a for a in applied if reached.get(a.id, set()) & set(RESPONDED)]
        interviewed = [a for a in applied if reached.get(a.id, set()) & set(INTERVIEWED)]

        def avg_score(group: list[Application]) -> float | None:
            scores = [runs[a.run_id].score for a in group if a.run_id in runs and runs[a.run_id].score is not None]
            return round(sum(scores) / len(scores), 2) if scores else None

        monday = today - dt.timedelta(days=today.weekday())
        starts = [monday - dt.timedelta(weeks=n) for n in range(weeks - 1, -1, -1)]
        weekly = {start: 0 for start in starts}
        for a in applied:
            day = a.applied_at.date()
            start = day - dt.timedelta(days=day.weekday())
            if start in weekly:
                weekly[start] += 1
        quiet = [a for a in apps if a.status in WAITING and (now() - a.updated_at).days >= self.ghosted_after_days]
        return Dashboard(
            jobs=jobs,
            total_applied=len(applied),
            by_status={status: sum(a.status == status for a in apps) for status in STATUSES},
            weekly=list(weekly.items()),
            responded=len(responded),
            interviewed=len(interviewed),
            ghosted_suggested=len(quiet),
            avg_score_applied=avg_score(applied),
            avg_score_responded=avg_score(responded),
        )

    def update_application(self, job_id: int, **fields: str) -> Application:
        """Edit the free-text fields: channel, contact, salary, notes."""
        allowed = {"channel", "contact", "salary", "notes"}
        unknown = set(fields) - allowed
        if unknown:
            raise TrackerError(f"Can't edit {', '.join(sorted(unknown))}.")
        with self._session() as s:
            app = self._application(s, job_id)
            for name, value in fields.items():
                setattr(app, name, value.strip())
            s.add(app)  # not a status change, so `updated_at` (and the ghosted clock) stays
            s.commit()
            return app

    def export_csv(self, out: TextIO) -> int:
        fields = [
            "id", "company", "title", "location", "source_url", "status", "applied_at", "channel", "verdict", "score",
            "iterations", "missing_must_haves", "must_have_coverage", "real_gaps", "folder", "notes",
        ]  # fmt: skip
        writer = csv.DictWriter(out, fieldnames=fields)
        writer.writeheader()
        rows = self.rows()
        for r in rows:
            run, app = r.run, r.application
            writer.writerow(
                {
                    "id": r.job.id,
                    "company": r.job.company,
                    "title": r.job.title,
                    "location": r.job.location,
                    "source_url": r.job.source_url or "",
                    "status": r.status if app else "",
                    "applied_at": app.applied_at.isoformat() if app and app.applied_at else "",
                    "channel": app.channel if app else "",
                    "verdict": run.verdict if run else "",
                    "score": run.score if run and run.score is not None else "",
                    "iterations": run.iterations if run else "",
                    "missing_must_haves": run.missing_must_haves if run and run.missing_must_haves is not None else "",
                    "must_have_coverage": run.must_have_coverage if run and run.must_have_coverage is not None else "",
                    "real_gaps": "; ".join(run.real_gaps) if run else "",
                    "folder": r.job.folder,
                    "notes": app.notes if app else "",
                }
            )
        return len(rows)
