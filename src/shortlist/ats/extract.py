"""Read rendered PDFs the way an ATS would: plain text and page count."""

from __future__ import annotations

from pathlib import Path

from pypdf import PdfReader


def page_count(pdf: Path) -> int:
    return len(PdfReader(pdf).pages)


def extract_text(pdf: Path) -> str:
    """Text of every page, in reading order as pypdf sees it.

    This is what the judge scores, so layout problems that garble extraction
    show up as a worse score instead of being hidden by a nice-looking PDF.
    """
    return "\n".join(page.extract_text() or "" for page in PdfReader(pdf).pages).strip()
