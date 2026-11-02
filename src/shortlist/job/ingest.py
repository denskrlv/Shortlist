"""Turn a job-description argument into plain text: pasted via stdin, a file, or a URL.

URLs are fetched once and reduced to the main text with trafilatura. Pages that
need a login or JavaScript (LinkedIn, many Workday sites) yield little or no
text; those fail with a clear message pointing at the paste fallback. Workable
postings render with JavaScript too, but the same posting is public JSON, so
those are read from its API instead.
"""

from __future__ import annotations

import html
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
PASTE_HINT = "Copy the job description text and paste it instead (in the terminal: `pbpaste | shortlist apply -`)."
_WORKABLE = re.compile(r"^https?://apply\.workable\.com/(?P<account>[\w-]+)/j/(?P<code>\w+)", re.IGNORECASE)
WORKABLE_JOB = "https://apply.workable.com/api/v2/accounts/{account}/jobs/{code}"
WORKABLE_ACCOUNT = "https://apply.workable.com/api/v1/accounts/{account}"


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
        if workable := _WORKABLE.match(url):
            return _fetch_workable(client, url, workable["account"], workable["code"])
        response = _get(client, url, url)
    finally:
        if own:
            client.close()

    text = trafilatura.extract(
        response.text, url=str(response.url), include_tables=True, include_comments=False, favor_recall=True
    ) or ""
    if len(text) < MIN_CHARS or (len(text) < 1500 and _LOGIN_WALL.search(text)):
        raise IngestError(
            f"{url} gave {len(text)} characters of readable text; the page probably needs a login or JavaScript. "
            + PASTE_HINT
        )
    return text


def _get(client: httpx.Client, target: str, url: str) -> httpx.Response:
    try:
        response = client.get(target)
    except httpx.HTTPError as e:
        raise IngestError(f"Couldn't fetch {url}: {e}. {PASTE_HINT}") from e
    if response.status_code >= 400:
        raise IngestError(f"{url} returned HTTP {response.status_code}. {PASTE_HINT}")
    return response


def _fetch_workable(client: httpx.Client, url: str, account: str, code: str) -> str:
    try:
        posting = _get(client, WORKABLE_JOB.format(account=account, code=code), url).json()
        title = posting["title"]
    except (ValueError, KeyError, TypeError) as e:
        raise IngestError(f"{url}: Workable sent an unexpected reply ({e}). {PASTE_HINT}") from e
    try:  # the posting itself doesn't name the company
        company = _get(client, WORKABLE_ACCOUNT.format(account=account), url).json()["name"]
    except (IngestError, ValueError, KeyError, TypeError):
        company = account
    location = posting.get("location") or {}
    where = ", ".join(x for x in (location.get("city"), location.get("country")) if x)
    facts = (("Company", company), ("Location", where), ("Workplace", posting.get("workplace")), ("Type", posting.get("type")))
    lines = [f"# {title}", "", *(f"{label}: {value}" for label, value in facts if value)]
    for key in ("description", "requirements", "benefits"):
        if posting.get(key):
            lines += ["", _html_text(posting[key])]
    return "\n".join(lines)


def _html_text(fragment: str) -> str:
    text = re.sub(r"<li[^>]*>", "\n- ", fragment)
    text = re.sub(r"</(p|h\d|ul|ol|div)>|<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def _clean(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
