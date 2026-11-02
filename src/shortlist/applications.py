"""One folder per job under `applications/` (PLAN.md §9)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pydantic

from shortlist.util import slugify


JD_FILE = "jd.md"
ANSWERS_MD = "answers.md"  # answers to application questions, frozen into sent/ with the PDFs


def application_dir(
    base: Path, company: str, title: str, *, jd_text: str | None = None, today: dt.date | None = None
) -> Path:
    """`<base>/<date>-<company>-<role>`.

    Re-running the same job description on the same day reuses its folder; a
    different description that would get the same name gets `-2`, `-3`, ….
    """
    today = today or dt.date.today()
    company_slug = slugify(company, max_length=30, default="unknown")
    name = f"{today.isoformat()}-{company_slug}-{slugify(title, max_length=40, default='role')}"
    for n in range(1, 100):
        folder = base / (name if n == 1 else f"{name}-{n}")
        existing = folder / JD_FILE
        if jd_text is None or not existing.exists() or read_jd(existing) == jd_text.strip():
            return folder
    raise RuntimeError(f"Too many applications named {name}")


def write_jd(folder: Path, text: str, origin: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / JD_FILE).write_text(f"<!-- source: {origin} -->\n\n{text.strip()}\n", encoding="utf-8")


def read_jd(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if text.startswith("<!-- source:"):
        text = text.split("-->", 1)[1]
    return text.strip()


def write_json(path: Path, data: pydantic.BaseModel | dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = data.model_dump(mode="json") if isinstance(data, pydantic.BaseModel) else data
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
