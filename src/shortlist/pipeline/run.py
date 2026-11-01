"""The shared front half of `gate`, `apply` and `eval`: read, parse, gate, save."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from shortlist.applications import application_dir, write_jd, write_json
from shortlist.config import Config
from shortlist.job.ingest import JobText
from shortlist.job.parse import JobSpec, parse_job
from shortlist.llm import LLMBackend
from shortlist.toolbox.claims import build_claims
from shortlist.toolbox.loader import Toolbox

from .gate import GateInput, GateResult, run_gate


@dataclass
class GatedJob:
    job: JobSpec
    folder: Path
    result: GateResult


def gate_job(
    backend: LLMBackend,
    config: Config,
    toolbox: Toolbox,
    jd: JobText,
    *,
    today: dt.date | None = None,
    on_step: Callable[[str], None] = lambda _: None,
) -> GatedJob:
    """Parse the job description, gate it against the toolbox, and save jd.md, job.json and gate.json."""
    on_step(f"Parsing the job description with {config.models.parser}…")
    job = parse_job(backend, jd.text, model=config.models.parser)
    folder = application_dir(config.applications_path, job.company, job.title, jd_text=jd.text, today=today)
    write_jd(folder, jd.text, jd.origin)
    write_json(folder / "job.json", job)
    claims = build_claims(toolbox)
    on_step(f"Checking fit against {len(claims)} claims with {config.models.gate}…")
    preferences = toolbox.preferences.data if toolbox.preferences else None
    result = run_gate(
        backend,
        GateInput(job=job, jd_text=jd.text, claims=claims, preferences=preferences),
        config=config.gate,
        model=config.models.gate,
    )
    write_json(folder / "gate.json", result)
    return GatedJob(job, folder, result)
