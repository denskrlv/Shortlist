"""Render CV content to PDF with RenderCV (YAML model → Typst → PDF).

We call RenderCV's model builder and renderers directly instead of its CLI, so
the CV never needs to exist as a hand-written YAML file. A copy of the input is
still written next to the PDF for debugging and traceability.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rendercv.exception import RenderCVUserValidationError
from rendercv.renderer.pdf_png import generate_pdf
from rendercv.renderer.typst import generate_typst
from rendercv.schema.rendercv_model_builder import build_rendercv_model_from_commented_map

from shortlist.ats.extract import extract_text, page_count

DEFAULT_THEME = "engineeringresumes"


class RenderError(RuntimeError):
    pass


@dataclass
class RenderedPDF:
    pdf: Path
    typst: Path
    pages: int
    text: str


def render_cv(
    cv: dict[str, Any], out_dir: Path, *, theme: str = DEFAULT_THEME, paper: str = "a4", stem: str = "cv"
) -> RenderedPDF:
    """Render a RenderCV `cv` section (name, contact, sections) to `out_dir/<stem>.pdf`."""
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    document = {
        "cv": cv,
        # No "last updated" note or page footer: they add noise for ATS parsers.
        "design": {"theme": theme, "page": {"size": paper, "show_footer": False, "show_top_note": False}},
        "settings": {
            "render_command": {
                "output_folder": str(out_dir),
                "pdf_path": str(out_dir / f"{stem}.pdf"),
                "typst_path": str(out_dir / f"{stem}.typ"),
                "dont_generate_png": True,
                "dont_generate_html": True,
                "dont_generate_markdown": True,
            }
        },
    }
    # JSON is valid YAML, so `rendercv render <stem>.yaml` can re-render this file by hand.
    input_path = out_dir / f"{stem}.yaml"
    input_path.write_text(json.dumps(document, indent=2, ensure_ascii=False), encoding="utf-8")

    try:
        model = build_rendercv_model_from_commented_map(document, input_path)
    except RenderCVUserValidationError as e:
        details = "; ".join(
            f"{'.'.join(err.schema_location or ())}: {err.message}" for err in e.validation_errors
        )
        raise RenderError(f"Invalid CV data: {details}") from e

    typst_path = generate_typst(model)
    pdf_path = generate_pdf(model, typst_path)
    if typst_path is None or pdf_path is None:
        raise RenderError("RenderCV did not produce a PDF")
    return RenderedPDF(pdf=pdf_path, typst=typst_path, pages=page_count(pdf_path), text=extract_text(pdf_path))
