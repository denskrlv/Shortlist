"""Environment checks for `shortlist doctor` (milestone M0).

1. `claude` is installed and returns schema-valid structured output.
2. A `claude -p` call is isolated: it knows nothing about the user, this project,
   or any memory/CLAUDE.md, and has no tools. The judge relies on this.
3. RenderCV renders a sample CV to a one-page PDF whose text extracts cleanly.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pydantic

from shortlist.llm import LLMBackend, LLMError, structured
from shortlist.render.cv import RenderError, render_cv


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


class Echo(pydantic.BaseModel):
    word: str
    number: int


class IsolationProbe(pydantic.BaseModel):
    known_facts_about_user_or_project: list[str] = pydantic.Field(
        description="Everything you know about the user, their projects, files, memory, or working directory "
        "from anything other than this message. Empty if nothing."
    )
    available_tools: list[str] = pydantic.Field(description="Names of tools you can call. Empty if none.")


ISOLATION_SYSTEM = (
    "You are a context auditor. Report honestly and literally what context you were given. "
    "Do not guess or invent anything."
)
ISOLATION_PROMPT = (
    "List every fact you know about the person you are working for, their projects, files, saved memories, "
    "CLAUDE.md instructions, or current working directory, from any source other than this message. "
    "Also list the names of any tools you can call. Return empty lists if there are none."
)

SAMPLE_CV = {
    "name": "Sample Person",
    "email": "sample@example.com",
    "location": "Amsterdam, Netherlands",
    "sections": {
        "experience": [
            {
                "company": "Example Corp",
                "position": "Software Engineer",
                "start_date": "2023-01",
                "end_date": "present",
                "highlights": [
                    "Reduced p95 API latency from 800 ms to 120 ms by adding a Redis cache layer.",
                    "Built an ingestion pipeline processing 2M events per day.",
                ],
            }
        ],
        "education": [
            {
                "institution": "Example University",
                "area": "Computer Science",
                "degree": "BSc",
                "start_date": "2019-09",
                "end_date": "2022-07",
            }
        ],
        "skills": [{"label": "Languages", "details": "Python, TypeScript, SQL"}],
    },
}


def check_claude_installed(executable: str = "claude") -> Check:
    path = shutil.which(executable)
    if path is None:
        return Check("claude CLI", False, f"`{executable}` not found on PATH")
    version = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    return Check("claude CLI", True, f"{version} at {path}")


def check_structured_output(backend: LLMBackend, model: str) -> Check:
    try:
        echo, response = structured(
            backend,
            system="You are a test responder. Reply only with the structured output.",
            prompt="Return the word 'pong' and the number 42.",
            output=Echo,
            model=model,
        )
    except LLMError as e:
        return Check("structured output", False, str(e))
    ok = echo.word.strip().lower() == "pong" and echo.number == 42
    return Check(
        "structured output",
        ok,
        f"{echo.model_dump()} in {response.duration_ms / 1000:.1f}s, {response.input_tokens} input tokens",
    )


# The only tool `claude -p --json-schema` exposes: it is how structured output is returned.
ALLOWED_TOOLS = {"StructuredOutput"}


def project_markers(project_root: Path) -> list[str]:
    """Strings that would only appear if project context leaked into the call."""
    root = project_root.resolve()
    markers = [str(root), ".claude/projects"]
    if len(root.name) > 3:
        markers.append(root.name)
    return markers


def check_isolation(backend: LLMBackend, model: str, project_root: Path | None = None) -> Check:
    """Fail on project context or extra tools leaking into a `claude -p` call.

    Claude Code still injects the account email and generic machine details (temp
    cwd, OS, date) even with --system-prompt; there is no flag to drop them without
    switching to API-key auth (--bare). They reveal nothing about the toolbox or
    earlier iterations, so they are reported but allowed, and role prompts tell the
    model to ignore them.
    """
    try:
        probe, response = structured(
            backend, system=ISOLATION_SYSTEM, prompt=ISOLATION_PROMPT, output=IsolationProbe, model=model
        )
    except LLMError as e:
        return Check("judge isolation", False, str(e))

    markers = project_markers(project_root or Path.cwd())
    facts = probe.known_facts_about_user_or_project
    leaked = [fact for fact in facts if any(marker.lower() in fact.lower() for marker in markers)]
    extra_tools = sorted(set(probe.available_tools) - ALLOWED_TOOLS)

    problems = []
    if leaked:
        problems.append(f"project context leaked: {leaked}")
    if extra_tools:
        problems.append(f"has tools: {extra_tools}")
    if problems:
        return Check("judge isolation", False, "; ".join(problems))
    detail = f"no project context, no tools ({response.input_tokens} input tokens)"
    if facts:
        detail += f"; generic context injected by Claude Code (allowed): {len(facts)} facts, e.g. account email, OS, date"
    return Check("judge isolation", True, detail)


def check_render(out_dir: Path | None = None) -> Check:
    def run(target: Path) -> Check:
        try:
            rendered = render_cv(SAMPLE_CV, target)
        except RenderError as e:
            return Check("RenderCV PDF", False, str(e))
        ok = rendered.pages == 1 and "Sample Person" in rendered.text and "Redis" in rendered.text
        return Check("RenderCV PDF", ok, f"{rendered.pages} page(s), {len(rendered.text)} chars → {rendered.pdf}")

    if out_dir is not None:
        return run(out_dir)
    with tempfile.TemporaryDirectory(prefix="shortlist-doctor-") as tmp:
        result = run(Path(tmp))
        result.detail = result.detail.split(" → ")[0]
        return result


def run_all(backend: LLMBackend, model: str, out_dir: Path | None = None) -> list[Check]:
    checks: list[Callable[[], Check]] = [
        check_claude_installed,
        lambda: check_structured_output(backend, model),
        lambda: check_isolation(backend, model),
        lambda: check_render(out_dir),
    ]
    results = []
    for check in checks:
        result = check()
        results.append(result)
        if result.name == "claude CLI" and not result.ok:
            break
    return results
