"""Read-only GitHub access through the `gh` CLI, for `toolbox import-github`.

Everything here is deterministic: it lists repositories and collects the facts a
project draft is written from (README, manifests, languages, commit history).
Dates and your role are derived from commits in code, never by the LLM.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise

README_LIMIT = 15_000
MANIFEST_LIMIT = 4_000
# Top-level files that reveal the stack. Fetched only when present.
MANIFESTS = (
    "pyproject.toml",
    "requirements.txt",
    "environment.yml",
    "environment.yaml",
    "setup.py",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "Dockerfile",
    "docker-compose.yml",
    "compose.yaml",
)
ACTIVITY_GAP_DAYS = 120  # commits further apart than this start a new burst of activity
ONGOING_DAYS = 30  # a burst whose last commit is this recent counts as ongoing ("present")

Runner = Callable[[list[str]], tuple[int, str, str]]


class GitHubError(RuntimeError):
    """`gh` is missing, not logged in, or a request failed."""


def _run(args: list[str]) -> tuple[int, str, str]:
    result = subprocess.run(args, capture_output=True, text=True, timeout=120)
    return result.returncode, result.stdout, result.stderr


class GhClient:
    def __init__(self, run: Runner | None = None, executable: str = "gh"):
        self._run = run or _run
        self.executable = executable
        if run is None and shutil.which(executable) is None:
            raise GitHubError(f"`{executable}` not found on PATH. Install the GitHub CLI and run `gh auth login`.")

    def call(self, *args: str, optional: bool = False) -> str:
        """Run `gh <args>`. With `optional`, a 404/409 (missing file, empty repo) returns ""."""
        code, out, err = self._run([self.executable, *args])
        if code == 0:
            return out
        if optional and ("(HTTP 404)" in err or "(HTTP 409)" in err):
            return ""
        raise GitHubError(f"gh {' '.join(args)} failed: {err.strip() or out.strip()}")

    def api(self, path: str, *, jq: str | None = None, paginate: bool = False, optional: bool = False) -> str:
        args = ["api", path]
        if paginate:
            args.append("--paginate")
        if jq:
            args += ["--jq", jq]
        return self.call(*args, optional=optional)

    def raw_file(self, full_name: str, path: str) -> str:
        return self.call(
            "api", "-H", "Accept: application/vnd.github.raw+json", f"repos/{full_name}/contents/{path}", optional=True
        )

    def login(self) -> str:
        return self.api("user", jq=".login").strip()


# --- repository list -------------------------------------------------------------


@dataclass(frozen=True)
class RepoSummary:
    name: str
    full_name: str
    url: str
    description: str
    language: str | None
    stars: int
    pushed_at: str
    topics: tuple[str, ...]
    is_fork: bool
    is_private: bool
    upstream: str | None = None


def list_repos(gh: GhClient, owner: str, limit: int = 100) -> list[RepoSummary]:
    """Non-archived repos of `owner`, own repos first, then by stars and recency."""
    fields = "name,nameWithOwner,url,description,primaryLanguage,stargazerCount,pushedAt,repositoryTopics,isFork,isArchived,isPrivate,parent"
    rows = json.loads(gh.call("repo", "list", owner, "--json", fields, "--limit", str(limit)) or "[]")
    repos = [
        RepoSummary(
            name=row["name"],
            full_name=row["nameWithOwner"],
            url=row["url"],
            description=row.get("description") or "",
            language=(row.get("primaryLanguage") or {}).get("name"),
            stars=row.get("stargazerCount") or 0,
            pushed_at=row.get("pushedAt") or "",
            topics=tuple(t["name"] for t in row.get("repositoryTopics") or []),
            is_fork=bool(row.get("isFork")),
            is_private=bool(row.get("isPrivate")),
            upstream=_parent_name(row.get("parent")),
        )
        for row in rows
        if not row.get("isArchived")
    ]
    return rank(repos)


def rank(repos: list[RepoSummary]) -> list[RepoSummary]:
    by_recency = sorted(repos, key=lambda r: r.pushed_at, reverse=True)
    return sorted(by_recency, key=lambda r: (r.is_fork, -r.stars))


def _parent_name(parent: dict | None) -> str | None:
    if not parent:
        return None
    if parent.get("nameWithOwner"):
        return parent["nameWithOwner"]
    owner = (parent.get("owner") or {}).get("login")
    return f"{owner}/{parent['name']}" if owner and parent.get("name") else parent.get("name")


# --- facts for one repository ----------------------------------------------------


@dataclass(frozen=True)
class Period:
    """The main burst of your commits: start/end as YYYY-MM (end may be "present")."""

    start: str
    end: str
    commits: int  # your commits inside the burst
    total: int  # all your commits

    @property
    def outside(self) -> int:
        return self.total - self.commits


@dataclass
class RepoFacts:
    repo: RepoSummary
    languages: dict[str, float] = field(default_factory=dict)  # name → share in percent
    top_level: list[str] = field(default_factory=list)
    readme: str = ""
    manifests: dict[str, str] = field(default_factory=dict)
    my_commits: int = 0
    total_commits: int = 0
    contributors: int = 0
    period: Period | None = None

    @property
    def is_solo(self) -> bool:
        return self.contributors <= 1 or self.my_commits == self.total_commits


def collect_facts(gh: GhClient, repo: RepoSummary, author: str, *, today: dt.date | None = None) -> RepoFacts:
    name = repo.full_name
    facts = RepoFacts(repo=repo)

    languages = json.loads(gh.api(f"repos/{name}/languages", optional=True) or "{}")
    total_bytes = sum(languages.values()) or 1
    facts.languages = {lang: round(100 * size / total_bytes, 1) for lang, size in languages.items()}

    entries = json.loads(gh.api(f"repos/{name}/contents", optional=True) or "[]")
    facts.top_level = sorted(f"{e['name']}/" if e["type"] == "dir" else e["name"] for e in entries)
    for manifest in MANIFESTS:
        if manifest in facts.top_level:
            facts.manifests[manifest] = _truncate(gh.raw_file(name, manifest), MANIFEST_LIMIT)

    readme = gh.call("api", "-H", "Accept: application/vnd.github.raw+json", f"repos/{name}/readme", optional=True)
    facts.readme = _truncate(readme, README_LIMIT)

    dates = gh.api(
        f"repos/{name}/commits?author={author}&per_page=100", jq=".[].commit.author.date", paginate=True, optional=True
    ).split()
    facts.my_commits = len(dates)
    facts.period = activity_period(dates, today=today)

    contributors = json.loads(
        gh.api(f"repos/{name}/contributors?per_page=100", jq="[.[] | {login, contributions}]", optional=True) or "[]"
    )
    facts.contributors = len(contributors)
    facts.total_commits = sum(c["contributions"] for c in contributors) or facts.my_commits
    return facts


def activity_period(dates: list[str], *, today: dt.date | None = None) -> Period | None:
    """Find the largest burst of commits; later touch-ups (README fixes) don't stretch the period."""
    if not dates:
        return None
    stamps = sorted(dt.datetime.fromisoformat(d.replace("Z", "+00:00")) for d in dates)
    bursts = [[stamps[0]]]
    for previous, current in pairwise(stamps):
        if (current - previous).days > ACTIVITY_GAP_DAYS:
            bursts.append([])
        bursts[-1].append(current)
    main = max(bursts, key=len)
    today = today or dt.date.today()
    ongoing = main is bursts[-1] and (today - main[-1].date()).days <= ONGOING_DAYS
    return Period(
        start=main[0].strftime("%Y-%m"),
        end="present" if ongoing else main[-1].strftime("%Y-%m"),
        commits=len(main),
        total=len(stamps),
    )


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n[… truncated]"
