"""`shortlist toolbox import-github`: draft `projects/<slug>.md` files from your repos.

The LLM only writes prose and highlight candidates from the repo's own facts.
Dates, role and links come from GitHub data in code. Every draft is written with
`status: draft`, so nothing reaches a CV until you review it, and anything that
isn't backed by a quote from the repo is marked `<!-- TODO verify -->`.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import frontmatter
import pydantic
import yaml

from shortlist import prompts
from shortlist.llm import LLMBackend, LLMError, structured

from .github import GhClient, GitHubError, RepoFacts, RepoSummary, collect_facts

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_SPACE = re.compile(r"\s+")


class DraftHighlight(pydantic.BaseModel):
    text: str
    evidence: str = pydantic.Field(description='Verbatim quote from the README or a manifest, or "" if inferred.')
    needs_metric: bool = False


class DraftAngle(pydantic.BaseModel):
    angle: str
    pitch: str


class ProjectDraft(pydantic.BaseModel):
    name: str
    problem: str
    what_i_did: list[str]
    stack: list[str]
    tags: list[str]
    highlights: list[DraftHighlight]
    angles: list[DraftAngle]


# --- drafting --------------------------------------------------------------------


def build_prompt(facts: RepoFacts) -> str:
    repo = facts.repo
    team = (
        "1 (the developer alone)"
        if facts.is_solo
        else f"{facts.contributors} (the developer made {facts.my_commits} of {facts.total_commits} commits)"
    )
    meta = {
        "repository": repo.full_name,
        "description": repo.description,
        "topics": list(repo.topics),
        "fork_of": repo.upstream,
        "contributors": team,
        "languages_percent": facts.languages,
        "top_level_files": facts.top_level,
    }
    parts = [f"Repository metadata:\n{json.dumps(meta, indent=2, ensure_ascii=False)}"]
    for name, content in facts.manifests.items():
        parts.append(f'<file name="{name}">\n{content}\n</file>')
    parts.append(f'<file name="README">\n{facts.readme or "(no README)"}\n</file>')
    parts.append("Draft the knowledge-base entry for this project.")
    return "\n\n".join(parts)


def draft_project(backend: LLMBackend, facts: RepoFacts, model: str) -> ProjectDraft:
    draft, _ = structured(
        backend, system=prompts.load("import_project"), prompt=build_prompt(facts), output=ProjectDraft, model=model
    )
    return draft


# --- rendering -------------------------------------------------------------------


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "project"


def _normalize(text: str) -> str:
    return _SPACE.sub(" ", text).strip().lower()


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _comment(text: str) -> str:
    return _SPACE.sub(" ", text).replace("--", "–").strip()  # "--" ends an HTML comment early


@dataclass
class HighlightCheck:
    text: str
    quote: str | None  # the supporting quote, when it really is in the sources
    reasons: list[str]  # why it needs verifying; empty when backed by a quote
    needs_metric: bool


def check_highlights(draft: ProjectDraft, facts: RepoFacts) -> list[HighlightCheck]:
    """Re-check the model's evidence in code: quotes must exist and numbers must appear in the sources."""
    sources = "\n".join([facts.readme, facts.repo.description, *facts.manifests.values()])
    haystack = _normalize(sources)
    source_numbers = _numbers(sources)
    checked = []
    for h in draft.highlights:
        reasons = []
        quote = h.evidence.strip().strip("\"'“”") or None
        if quote is None:
            reasons.append("inferred")
        elif _normalize(quote) not in haystack:
            reasons.append("quote not found in the repo")
            quote = None
        unknown = sorted(_numbers(h.text) - source_numbers)
        if unknown:
            reasons.append(f"number(s) {', '.join(unknown)} not in the repo")
        if not facts.is_solo:
            reasons.append("team project: was this your part?")
        checked.append(HighlightCheck(h.text.strip(), quote, reasons, h.needs_metric))
    return checked


def role_for(facts: RepoFacts) -> str:
    return "Sole developer" if facts.is_solo else f"Contributor ({facts.contributors}-person team)"


def render_project(facts: RepoFacts, draft: ProjectDraft, *, today: dt.date | None = None) -> str:
    repo = facts.repo
    today = today or dt.date.today()
    meta: dict = {"type": "project", "status": "draft", "name": draft.name, "role": role_for(facts), "repo": repo.url}
    if facts.period:
        meta["start"] = facts.period.start
        meta["end"] = facts.period.end
    meta["stack"] = draft.stack
    meta["tags"] = draft.tags
    meta["links"] = {"upstream": f"https://github.com/{repo.upstream}"} if repo.upstream else {}

    notes = [f"Drafted by `shortlist toolbox import-github` from {repo.url} on {today.isoformat()}."]
    notes.append("TODO verify everything below, delete the TODO markers, then set `status: reviewed`.")
    if facts.period:
        p = facts.period
        line = f"Dates: your main burst of commits ({p.commits} of {p.total}) ran {p.start} → {p.end}."
        if p.outside:
            line += f" {p.outside} commit(s) outside it were left out (likely later touch-ups)."
        notes.append(line)
    else:
        notes.append("Dates: none of your commits were found, so start/end are left out.")
    if facts.is_solo:
        count = "the only commit" if facts.my_commits == 1 else f"all {facts.my_commits} commits"
        notes.append(f"Role: you made {count}.")
    else:
        notes.append(
            f"Role: team project, you made {facts.my_commits} of {facts.total_commits} commits "
            f"across {facts.contributors} contributors. Keep only highlights about your own work."
        )
    if repo.upstream:
        notes.append(f"Forked from {repo.upstream}.")

    highlights = []
    for h in check_highlights(draft, facts):
        line = f"- {h.text}"
        if h.quote:
            line += f' <!-- source: "{_comment(h.quote)}" -->'
        if h.reasons:
            line += f" <!-- TODO verify: {_comment('; '.join(h.reasons))} -->"
        if h.needs_metric:
            line += " <!-- add metric? -->"
        highlights.append(line)

    body = [
        "<!--\n" + "\n".join(_comment(n) for n in notes) + "\n-->",
        "## Problem\n" + draft.problem.strip(),
        "## What I did\n"
        + ("" if facts.is_solo else "<!-- TODO: team project; describe only your own part. -->\n")
        + "\n".join(f"- {item.strip()}" for item in draft.what_i_did),
        "## Highlights\n" + ("\n".join(highlights) or "<!-- TODO: add highlights; the README gave nothing usable. -->"),
        "## Angles\n" + "\n".join(f"- {a.angle.strip()}: {a.pitch.strip()}" for a in draft.angles),
        "## Private notes\n<!-- Anything the generator may know but must never put on a CV. -->",
    ]
    header = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=None, width=1000)
    return f"---\n{header}---\n" + "\n\n".join(body) + "\n"


# --- import ----------------------------------------------------------------------


@dataclass
class ImportResult:
    repo: RepoSummary
    path: Path
    action: str  # created | updated | skipped | failed | preview
    detail: str = ""
    markdown: str = ""


def _existing_repo_urls(projects_dir: Path) -> dict[str, tuple[Path, str]]:
    """repo URL → (file, status) for project files already in the toolbox."""
    found = {}
    for path in sorted(projects_dir.glob("*.md")) if projects_dir.is_dir() else []:
        try:
            meta = frontmatter.loads(path.read_text(encoding="utf-8")).metadata
        except Exception:  # broken files are `toolbox check`'s job
            continue
        if meta.get("repo"):
            found[str(meta["repo"]).rstrip("/").lower()] = (path, str(meta.get("status", "reviewed")))
    return found


def import_repos(
    gh: GhClient,
    backend: LLMBackend,
    repos: Iterable[RepoSummary],
    *,
    toolbox_path: Path,
    author: str,
    model: str,
    overwrite: bool = False,
    dry_run: bool = False,
    workers: int = 3,
    today: dt.date | None = None,
    on_done: Callable[[ImportResult], None] | None = None,
) -> list[ImportResult]:
    """Draft one project file per repo. Reviewed files are never touched; drafts only with `overwrite`."""
    projects_dir = toolbox_path / "projects"
    existing = _existing_repo_urls(projects_dir)
    todo: list[tuple[RepoSummary, Path, str]] = []
    results: list[ImportResult] = []

    for repo in repos:
        path = projects_dir / f"{slugify(repo.name)}.md"
        match = existing.get(repo.url.rstrip("/").lower())
        if match and match[0] != path:
            path = match[0]  # the repo already has a file under another name: treat that one as the target
        status = match[1] if match else (_status(path) if path.exists() else None)
        if status == "reviewed":
            results.append(ImportResult(repo, path, "skipped", "already reviewed; never overwritten"))
        elif status is not None and not overwrite and not dry_run:
            results.append(ImportResult(repo, path, "skipped", "draft exists (use --overwrite to redraft)"))
        else:
            todo.append((repo, path, "updated" if status else "created"))

    def work(item: tuple[RepoSummary, Path, str]) -> ImportResult:
        repo, path, action = item
        try:
            facts = collect_facts(gh, repo, author, today=today)
            markdown = render_project(facts, draft_project(backend, facts, model), today=today)
        except (GitHubError, LLMError) as e:
            result = ImportResult(repo, path, "failed", str(e))
        else:
            if dry_run:
                result = ImportResult(repo, path, "preview", markdown=markdown)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(markdown, encoding="utf-8")
                result = ImportResult(repo, path, action, markdown=markdown)
            result.detail = _summary(markdown)
        if on_done:
            on_done(result)
        return result

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results += list(pool.map(work, todo))
    return results


def _status(path: Path) -> str:
    try:
        return str(frontmatter.loads(path.read_text(encoding="utf-8")).metadata.get("status", "reviewed"))
    except Exception:
        return "reviewed"  # unreadable: be safe and leave it alone


def _summary(markdown: str) -> str:
    highlights = markdown.split("## Highlights", 1)[-1].split("## Angles", 1)[0]
    total = sum(line.startswith("- ") for line in highlights.splitlines())
    verify = highlights.count("TODO verify")
    return f"{total} highlights, {verify} to verify"
