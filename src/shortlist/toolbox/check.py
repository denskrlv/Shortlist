"""`shortlist toolbox check`: validate the toolbox and point at weak spots.

Errors block generation (invalid files, broken references). Warnings and info
are quality hints: the generator can only be as specific as the toolbox is.
"""

from __future__ import annotations

import re

from .claims import build_claims, situation_claims
from .loader import Toolbox
from .models import Experience, Issue, Project, Skills

_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
_HAS_NUMBER = re.compile(r"\d")


def unusable_reason(toolbox: Toolbox) -> str | None:
    """Why generation can't start with this toolbox (for `gate`, `apply` and the UI), or None."""
    if toolbox.profile is None or any(i.severity == "error" for i in toolbox.issues):
        return "The toolbox has errors. Run `shortlist toolbox check` and fix them first."
    if not build_claims(toolbox):
        return "No usable claims: every toolbox file is still a draft. Review them and set `status: reviewed`."
    return None


def check_toolbox(toolbox: Toolbox) -> list[Issue]:
    issues = list(toolbox.issues)

    if toolbox.profile is None and toolbox.root.is_dir():
        issues.append(Issue("error", "profile", "profile.md is missing (name and contact details are required)"))
    if toolbox.skills is None and toolbox.root.is_dir():
        issues.append(Issue("warning", "skills", "skills.md is missing"))
    if toolbox.preferences is None and toolbox.root.is_dir():
        issues.append(Issue("warning", "preferences", "preferences.md is missing; the gate can't check dealbreakers"))
    if toolbox.situation is None and toolbox.root.is_dir():
        issues.append(Issue("info", "situation", "situation.md is missing; answers about visa, notice period or motivation can't be written"))
    elif toolbox.situation is not None and not situation_claims(toolbox, include_drafts=True):
        issues.append(Issue("warning", "situation", "no bullets: nothing here can answer an application question"))

    reviewed = [f for f in toolbox.files() if not f.is_draft]
    if toolbox.root.is_dir() and not any(isinstance(f.data, (Experience, Project)) for f in reviewed):
        issues.append(Issue("warning", "toolbox", "no reviewed experience or project files yet"))

    for file in toolbox.files():
        if file.is_draft:
            issues.append(Issue("info", file.slug, "draft: not used for generation until `status: reviewed`"))
        if file.body.todos:
            issues.append(Issue("warning", file.slug, f"{len(file.body.todos)} TODO marker(s) left to resolve"))

        if isinstance(file.data, (Experience, Project)):
            highlights = file.body.highlights
            if not highlights:
                issues.append(Issue("warning", file.slug, "no `## Highlights` bullets: nothing here can go on a CV"))
            for text in highlights:
                if not _HAS_NUMBER.search(text):
                    issues.append(Issue("info", file.slug, f"highlight has no number/metric: {_short(text)}"))
            duplicates = {text for text in highlights if highlights.count(text) > 1}
            for text in sorted(duplicates):
                issues.append(Issue("warning", file.slug, f"duplicate highlight: {_short(text)}"))

        if isinstance(file.data, Project) and not (file.data.repo or file.data.links):
            issues.append(Issue("info", file.slug, "no repo or links"))

    if toolbox.skills is not None:
        issues += _check_skill_evidence(toolbox, toolbox.skills.data)

    return sorted(issues, key=lambda i: (_SEVERITY_ORDER[i.severity], i.file))


def _check_skill_evidence(toolbox: Toolbox, skills: Skills) -> list[Issue]:
    issues = []
    for skill in skills.technical:
        if not skill.evidence:
            issues.append(Issue("info", "skills", f"{skill.name}: no evidence (link a project or experience file)"))
        for ref in skill.evidence:
            target = toolbox.get(ref.removesuffix(".md"))
            if target is None:
                issues.append(Issue("error", "skills", f"{skill.name}: evidence {ref!r} does not exist"))
            elif target.is_draft and not toolbox.skills.is_draft:
                issues.append(Issue("info", "skills", f"{skill.name}: evidence {ref!r} is still a draft"))
    return issues


def _short(text: str, limit: int = 70) -> str:
    return f"“{text}”" if len(text) <= limit else f"“{text[: limit - 1]}…”"
