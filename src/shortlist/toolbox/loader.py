"""Load a toolbox folder into validated models.

Loading never stops at the first bad file: every problem becomes an `Issue`, and
the files that did validate are still returned, so `toolbox check` can report
everything at once.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import frontmatter
import pydantic
import yaml

from .models import (
    Body,
    Education,
    Experience,
    Issue,
    Preferences,
    Profile,
    Project,
    Situation,
    Skills,
    ToolboxFile,
)

SINGLETONS: dict[str, type[pydantic.BaseModel]] = {
    "profile": Profile,
    "skills": Skills,
    "preferences": Preferences,
    "situation": Situation,
}
COLLECTIONS: dict[str, type[pydantic.BaseModel]] = {
    "experience": Experience,
    "projects": Project,
    "education": Education,
}

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADING = re.compile(r"^##\s+(.+?)\s*#*\s*$")
_BULLET = re.compile(r"^[-*]\s+(.*)$")


@dataclass
class Toolbox:
    root: Path
    profile: ToolboxFile[Profile] | None = None
    skills: ToolboxFile[Skills] | None = None
    preferences: ToolboxFile[Preferences] | None = None
    situation: ToolboxFile[Situation] | None = None
    experience: list[ToolboxFile[Experience]] = field(default_factory=list)
    projects: list[ToolboxFile[Project]] = field(default_factory=list)
    education: list[ToolboxFile[Education]] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    def files(self) -> Iterator[ToolboxFile]:
        for single in (self.profile, self.skills, self.preferences, self.situation):
            if single is not None:
                yield single
        yield from self.experience
        yield from self.projects
        yield from self.education

    def get(self, slug: str) -> ToolboxFile | None:
        return next((f for f in self.files() if f.slug == slug), None)


def load_toolbox(root: Path) -> Toolbox:
    root = root.resolve()
    toolbox = Toolbox(root=root)
    if not root.is_dir():
        toolbox.issues.append(Issue("error", str(root), "toolbox folder not found (run `shortlist init`)"))
        return toolbox

    for name, model in SINGLETONS.items():
        path = root / f"{name}.md"
        if path.exists():
            setattr(toolbox, name, _load_file(root, path, model, toolbox.issues))

    for folder, model in COLLECTIONS.items():
        directory = root / folder
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            loaded = _load_file(root, path, model, toolbox.issues)
            if loaded is not None:
                getattr(toolbox, folder).append(loaded)

    known = {f"{name}.md" for name in SINGLETONS} | set(COLLECTIONS) | {"examples"}  # examples/: the committed templates
    for entry in sorted(root.iterdir()):
        if entry.name.startswith(".") or entry.name in known or entry.name.lower() == "readme.md":
            continue
        toolbox.issues.append(Issue("warning", entry.name, "not a recognised toolbox file or folder; ignored"))
    return toolbox


def _load_file(root: Path, path: Path, model: type[pydantic.BaseModel], issues: list[Issue]) -> ToolboxFile | None:
    slug = path.relative_to(root).with_suffix("").as_posix()
    try:
        post = frontmatter.loads(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        issues.append(Issue("error", slug, f"invalid YAML frontmatter: {e}"))
        return None

    expected_type = model.model_fields["type"].annotation.__args__[0]
    if not post.metadata:
        issues.append(Issue("error", slug, f"missing frontmatter (expected at least `type: {expected_type}`)"))
        return None
    if post.metadata.get("type") != expected_type:
        issues.append(
            Issue("error", slug, f"`type` is {post.metadata.get('type')!r} but files here must be {expected_type!r}")
        )
        return None
    try:
        data = model.model_validate(post.metadata)
    except pydantic.ValidationError as e:
        for err in e.errors():
            location = ".".join(str(p) for p in err["loc"]) or "frontmatter"
            issues.append(Issue("error", slug, f"{location}: {err['msg']}"))
        return None
    return ToolboxFile(slug=slug, path=path, data=data, body=parse_body(post.content))


def parse_body(text: str) -> Body:
    body = Body()
    body.todos = [line.strip() for line in text.splitlines() if "TODO" in line]

    current: str | None = None
    lines_by_section: dict[str, list[str]] = {}
    for line in _COMMENT.sub("", text).splitlines():
        heading = _HEADING.match(line)
        if heading:
            current = heading.group(1).strip().lower()
            lines_by_section.setdefault(current, [])
        elif current is not None:
            lines_by_section[current].append(line)

    for heading, lines in lines_by_section.items():
        body.sections[heading] = "\n".join(lines).strip()

    body.highlights = _bullets(lines_by_section.get("highlights", []))
    body.private_notes = _bullets(lines_by_section.get("private notes", [])) or (
        [body.sections["private notes"]] if body.sections.get("private notes") else []
    )
    for item in _bullets(lines_by_section.get("angles", [])):
        key, sep, value = item.partition(":")
        if sep:
            body.angles[key.strip().lower()] = value.strip()
        else:
            body.angles.setdefault("general", item)
    return body


def _bullets(lines: list[str]) -> list[str]:
    """Top-level bullets; indented non-bullet lines continue the previous bullet."""
    items: list[str] = []
    for line in lines:
        bullet = _BULLET.match(line)
        if bullet:
            items.append(bullet.group(1).strip())
        elif items and line.startswith((" ", "\t")) and line.strip():
            items[-1] = f"{items[-1]} {line.strip()}"
    return [item for item in items if item]
