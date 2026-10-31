"""Render the cover letter with Typst, in the CV theme's font."""

from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path

import rendercv_fonts
import typst

from shortlist.ats.extract import extract_text, page_count

from .cv import RenderError, RenderedPDF

TEMPLATES = files("shortlist.render") / "templates"
DEFAULT_FONT = "XCharter"  # the engineeringresumes body font, bundled with RenderCV


def render_letter(
    data: dict, out_dir: Path, *, template: str = "default", paper: str = "a4", font: str = DEFAULT_FONT, stem: str = "letter"
) -> RenderedPDF:
    name = "letter.typ" if template == "default" else f"{template}.typ"
    source = TEMPLATES / name
    if not source.is_file():
        raise RenderError(f"Unknown letter template {template!r}")
    out_dir.mkdir(parents=True, exist_ok=True)
    typ_path = out_dir / f"{stem}.typ"
    typ_path.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    (out_dir / f"{stem}.data.json").write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    pdf_path = out_dir / f"{stem}.pdf"
    try:
        typst.compile(
            str(typ_path),
            output=str(pdf_path),
            font_paths=[str(p) for p in rendercv_fonts.paths_to_font_folders],
            sys_inputs={"data": json.dumps({"paper": paper, "font": font, **data}, ensure_ascii=False)},
        )
    except Exception as e:  # typst raises its own error types
        raise RenderError(f"Letter rendering failed: {e}") from e
    return RenderedPDF(pdf=pdf_path, typst=typ_path, pages=page_count(pdf_path), text=extract_text(pdf_path))
