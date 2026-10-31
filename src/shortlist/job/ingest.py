"""Turn a job-description argument into plain text: pasted via stdin, a file, or a URL.

URLs are fetched once and reduced to the main text with trafilatura. Pages that
need a login or JavaScript (LinkedIn, many Workday sites) yield little or no
text; those fail with a clear message pointing at the paste fallback.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import httpx
import trafilatura

from shortlist.ats.extract import extract_text

MIN_CHARS = 300  # shorter than this is not a usable job description
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
_LOGIN_WALL = re.compile(r"\b(sign in|log in|join now|enable javascript)\b", re.IGNORECASE)
PASTE_HINT = "Copy the job description text and run `pbpaste | shortlist gate -` (or save it to a file)."


class IngestError(RuntimeError):
    """The input could not be turned into a usable job description."""


@dataclass(frozen=True)
class JobText:
    text: str
    origin: str  # "stdin", a file path, or a URL
    url: str | None = None


def ingest(source: str, *, stdin: TextIO | None = None, client: httpx.Client | None = None) -> JobText:
    if source == "-":
        job = JobText((stdin or sys.stdin).read(), "stdin")
    elif re.match(r"^https?://", source, re.IGNORECASE):
        job = JobText(fetch_url(source, client=client), source, url=source)
    else:
        path = Path(source).expanduser()
        if not path.is_file():
            raise IngestError(f"{source!r} is not a file, a URL or '-' (stdin)")
        text = extract_text(path) if path.suffix.lower() == ".pdf" else path.read_text(encoding="utf-8")
        job = JobText(text, str(path))
    text = _clean(job.text)
    if len(text) < MIN_CHARS:
        raise IngestError(f"Only {len(text)} characters of text from {job.origin}; that's too short for a job description.")
    return JobText(text, job.origin, job.url)


def fetch_url(url: str, *, client: httpx.Client | None = None) -> str:
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=20, headers={"User-Agent": USER_AGENT})
    try:
        response = client.get(url)
    except httpx.HTTPError as e:
        raise IngestError(f"Couldn't fetch {url}: {e}. {PASTE_HINT}") from e
    finally:
        if own:
            client.close()
    if response.status_code >= 400:
        raise IngestError(f"{url} returned HTTP {response.status_code}. {PASTE_HINT}")

    text = trafilatura.extract(
        response.text, url=str(response.url), include_tables=True, include_comments=False, favor_recall=True
    ) or ""
    if len(text) < MIN_CHARS or (len(text) < 1500 and _LOGIN_WALL.search(text)):
        raise IngestError(
            f"{url} gave {len(text)} characters of readable text; the page probably needs a login or JavaScript. "
            + PASTE_HINT
        )
    return text


def _clean(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
