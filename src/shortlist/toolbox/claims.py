"""Claim index: every fact the generator may use, with a stable ID.

A claim is either a `## Highlights` bullet or a structured fact derived from
frontmatter (a role, a degree, a skill). IDs are `<slug>#<hash>` where the hash
covers the claim kind and its normalized text, so you never write IDs by hand and
reordering bullets keeps them stable. Editing a bullet's wording gives it a new ID.

Draft files are excluded unless asked for: nothing unreviewed reaches a CV.
`situation.md` (visa, notice period, motivation) is kept apart in
`situation_claims`: it answers application questions and never reaches a CV.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Literal

from .loader import Toolbox, _bullets
from .models import Education, Experience, Profile, Project, Situation, Skills, ToolboxFile

ClaimKind = Literal["highlight", "role", "degree", "project", "skill", "language", "certification", "situation"]


@dataclass(frozen=True)
class Claim:
    id: str
    source: str  # toolbox slug
    kind: ClaimKind
    text: str


def claim_id(slug: str, text: str) -> str:
    normalized = re.sub(r"\s+", " ", text).strip().lower()
    return f"{slug}#{hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:8]}"


def _claim(file: ToolboxFile, kind: ClaimKind, text: str) -> Claim:
    return Claim(id=claim_id(file.slug, f"{kind}:{text}"), source=file.slug, kind=kind, text=text)


def _span(start: str | None, end: str | None) -> str:
    if not start:
        return ""
    return f" ({start} – {end or 'present'})"


def facts_for(file: ToolboxFile) -> list[Claim]:
    """Structured facts from a file's frontmatter."""
    data = file.data
    match data:
        case Experience():
            where = f", {data.location}" if data.location else ""
            return [_claim(file, "role", f"{data.title} at {data.company}{where}{_span(data.start, data.end)}")]
        case Education():
            facts = [_claim(file, "degree", f"{data.degree} in {data.field}, {data.institution}{_span(data.start, data.end)}")]
            if data.grade:
                facts.append(_claim(file, "degree", f"Grade: {data.grade}"))
            if data.thesis:
                facts.append(_claim(file, "degree", f"Thesis: {data.thesis}"))
            if data.coursework:
                facts.append(_claim(file, "degree", f"Coursework: {', '.join(data.coursework)}"))
            return facts
        case Project():
            stack = f"; stack: {', '.join(data.stack)}" if data.stack else ""
            return [_claim(file, "project", f"{data.name}: {data.role}{_span(data.start, data.end)}{stack}")]
        case Skills():
            facts = []
            for skill in data.technical:
                years = f", {skill.years:g} years" if skill.years else ""
                facts.append(_claim(file, "skill", f"{skill.name}: {skill.level}{years}"))
            facts += [_claim(file, "language", f"{lang.name}: {lang.level}") for lang in data.languages]
            for cert in data.certifications:
                issuer = f" ({cert.issuer})" if cert.issuer else ""
                date = f", {cert.date}" if cert.date else ""
                facts.append(_claim(file, "certification", f"{cert.name}{issuer}{date}"))
            return facts
        case Profile():
            return []
        case _:
            return []


def build_claims(toolbox: Toolbox, *, include_drafts: bool = False) -> list[Claim]:
    claims: list[Claim] = []
    seen: set[str] = set()
    for file in toolbox.files():
        if (file.is_draft and not include_drafts) or isinstance(file.data, Situation):
            continue
        candidates = facts_for(file) + [_claim(file, "highlight", text) for text in file.body.highlights]
        for claim in candidates:
            if claim.id not in seen:
                seen.add(claim.id)
                claims.append(claim)
    return claims


def situation_claims(toolbox: Toolbox, *, include_drafts: bool = False) -> list[Claim]:
    """Every bullet in situation.md, under any heading but Private notes, as "Heading: bullet"."""
    file = toolbox.situation
    if file is None or (file.is_draft and not include_drafts):
        return []
    claims: list[Claim] = []
    for heading, text in file.body.sections.items():
        if heading == "private notes":
            continue
        for bullet in _bullets(text.splitlines()):
            claim = _claim(file, "situation", f"{heading[:1].upper()}{heading[1:]}: {bullet}")
            if claim not in claims:
                claims.append(claim)
    return claims
