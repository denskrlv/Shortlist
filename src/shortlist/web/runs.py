"""`apply` runs started from the UI: one at a time, in a background thread.

A run has two phases. The fit check (read, parse, gate) takes about 30 seconds
and writes nothing; writing (generate, judge, revise) takes minutes, then
answers the application questions given with the job, if any. A run stops
after the check so you can decide, unless it was started with auto-write and the
gate passed. Either way the result is recorded in the tracker, so a finished run
is just a job page. Only the progress lives here, in memory: restarting
`shortlist ui` forgets runs in progress, never their results.
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from shortlist.config import Config
from shortlist.job.ingest import IngestError, JobText, ingest
from shortlist.job.parse import JobSpec
from shortlist.llm import LLMBackend, LLMError
from shortlist.pipeline.answer import Question, answer_job
from shortlist.pipeline.apply import Iteration, run_apply
from shortlist.pipeline.context import JobContext
from shortlist.pipeline.gate import GateResult
from shortlist.pipeline.run import gate_job
from shortlist.render.cv import RenderError
from shortlist.toolbox.check import unusable_reason
from shortlist.toolbox.loader import Toolbox, load_toolbox
from shortlist.tracker import Tracker

log = logging.getLogger(__name__)
# queued → checking → checked (passed, waiting for you) | stopped (by the gate) | failed
#                     → writing → done | failed
WAITING = ("checked", "stopped")
FINISHED = ("done", "failed", *WAITING)


class RunError(RuntimeError):
    """The run can't go on (for example, the toolbox isn't usable)."""


@dataclass
class ApplyRun:
    id: int
    url: str  # the posting URL, or "" for pasted text
    text: str  # the pasted description, or "" for a URL
    auto: bool  # write straight after a passing fit check
    questions: list[Question] = field(default_factory=list)  # answered after writing
    state: str = "queued"
    steps: list[str] = field(default_factory=list)
    started: dt.datetime = field(default_factory=dt.datetime.now)
    job: JobSpec | None = None
    gate: GateResult | None = None
    job_id: int | None = None
    folder: Path | None = None
    recommendation: str = ""
    score: float | None = None
    error: str = ""
    # kept between the phases, so writing doesn't parse and gate again
    _jd: JobText | None = field(default=None, repr=False)
    _toolbox: Toolbox | None = field(default=None, repr=False)
    _backend: LLMBackend | None = field(default=None, repr=False)
    _ticket: int = field(default=0, repr=False)

    @property
    def finished(self) -> bool:
        return self.state in FINISHED

    @property
    def title(self) -> str:
        return f"{self.job.title} at {self.job.company}" if self.job else ""

    @property
    def minutes(self) -> int:
        return int((dt.datetime.now() - self.started).total_seconds() // 60)

    @property
    def fit(self) -> str:
        """A label for the fit check: a filter, not a forecast of the judge's score."""
        if self.gate is None or self.gate.must_have_coverage is None:
            return "weak" if self.gate and not self.gate.passed else ""
        if not self.gate.passed:
            return "weak"
        return "strong" if self.gate.must_have_coverage >= 0.9 and not self.gate.missing_must_haves else "fair"


class ApplyRunner:
    def __init__(self, config: Config, backend: Callable[[], LLMBackend]):
        self.config = config
        self._backend = backend
        self._runs: dict[int, ApplyRun] = {}
        self._lock = threading.Lock()
        self._queue: queue.Queue[ApplyRun] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._tickets = 0

    def start(self, *, url: str = "", text: str = "", auto: bool = False, questions: list[Question] | None = None) -> ApplyRun:
        with self._lock:
            run = ApplyRun(len(self._runs) + 1, url, text, auto, list(questions or []))
            self._runs[run.id] = run
        self._enqueue(run)
        return run

    def write(self, run: ApplyRun) -> bool:
        """Go on to writing after the fit check (also after a stop: "write it anyway")."""
        if run.state not in WAITING or run._jd is None:
            return False
        run.state = "queued"
        self._enqueue(run)
        return True

    def get(self, run_id: int) -> ApplyRun | None:
        return self._runs.get(run_id)

    def active(self) -> list[ApplyRun]:
        return [r for r in self._runs.values() if not r.finished]

    def ahead_of(self, run: ApplyRun) -> int:
        return sum(1 for r in self.active() if r._ticket < run._ticket)

    def wait(self) -> None:
        """Block until every queued run has finished its phase (for tests)."""
        self._queue.join()

    def _enqueue(self, run: ApplyRun) -> None:
        with self._lock:
            self._tickets += 1
            run._ticket = self._tickets  # queue order: a run going on to writing queues behind newer checks
            if self._worker is None:
                # A daemon, so Ctrl+C on `shortlist ui` doesn't wait for a run to finish.
                self._worker = threading.Thread(target=self._work, name="shortlist-apply", daemon=True)
                self._worker.start()
        self._queue.put(run)

    def _work(self) -> None:
        while True:
            run = self._queue.get()
            try:
                if run._jd is None:
                    self._check(run)
                if run.state == "queued" or (run.state == "checked" and run.auto):
                    self._write(run)
            except (RunError, IngestError, LLMError, RenderError) as e:
                run.state, run.error = "failed", str(e)
            except Exception as e:  # keep the worker alive for the next run
                log.exception("apply run %s failed", run.id)
                run.state, run.error = "failed", f"Unexpected error: {e!r}"
            finally:
                self._queue.task_done()

    def _tracker(self) -> Tracker | None:
        return Tracker.from_config(self.config) if self.config.tracker.enabled else None

    def _check(self, run: ApplyRun) -> None:
        config, step = self.config, run.steps.append
        run.state = "checking"
        step("Reading the job description…")
        jd = ingest(run.url) if run.url else ingest("-", stdin=io.StringIO(run.text))
        toolbox = load_toolbox(config.toolbox_path)
        if reason := unusable_reason(toolbox):
            raise RunError(reason)
        backend = self._backend()
        gated = gate_job(backend, config, toolbox, jd, on_step=step)
        run.job, run.gate, run.folder = gated.job, gated.result, gated.folder
        run._jd, run._toolbox, run._backend = jd, toolbox, backend
        if tracker := self._tracker():
            run.job_id = tracker.record_gate(gated.job, jd, gated.folder, gated.result).job_id
        coverage = gated.result.must_have_coverage
        step(f"Fit check: {'passed' if gated.result.passed else 'stopped'}" + (f", must-have coverage {coverage:.0%}." if coverage is not None else "."))
        run.state = "checked" if gated.result.passed else "stopped"

    def _write(self, run: ApplyRun) -> None:
        config, step = self.config, run.steps.append
        assert run.job and run.gate and run.folder and run._jd and run._toolbox and run._backend
        run.state = "writing"

        def iteration_done(it: Iteration) -> None:
            step(f"Iteration {it.number} scored {it.total:.2f} ({it.judgement.reply.verdict}).")

        ctx = JobContext(job=run.job, jd_text=run._jd.text, toolbox=run._toolbox, coverage=run.gate.coverage)
        out = run_apply(run._backend, ctx, run.folder, config, on_step=step, on_iteration=iteration_done)
        run.recommendation, run.score = out.recommendation, out.best.total
        if tracker := self._tracker():
            run.job_id = tracker.record_apply(run.job, run._jd, run.folder, run.gate, out, config).job_id
        step(f"{out.recommendation}: best is iteration {out.best.number}, scored {out.best.total:.2f}.")
        if run.questions:
            self._answer(run)
        run.state = "done"

    def _answer(self, run: ApplyRun) -> None:
        """Answer the questions given with the job; a failure here leaves the documents done."""
        models, step = self.config.models, run.steps.append
        step(f"Answering {len(run.questions)} application question(s) with {models.generator}, then fact-checking…")
        try:
            answers = answer_job(
                run._backend, run._toolbox, run.folder, run.questions,
                model=models.generator, verifier_model=models.verifier, effort=models.generator_effort,
            )  # fmt: skip
        except LLMError as e:
            step(f"Couldn't answer the questions ({e}); ask again on the job page.")
            return
        dropped = sum(a.status == "dropped" for a in answers)
        step(f"Answered {len(answers) - dropped} of {len(answers)} question(s)" + (", some need facts situation.md doesn't have." if dropped or any(a.missing for a in answers) else "."))
