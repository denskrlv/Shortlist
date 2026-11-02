"""Fit the CV to the page limit by removing content, never by rewriting it.

Trimming only deletes verified bullets, so the result stays verified. Bullets are
already ordered most relevant first, so the last bullet goes first. The order
protects what a reader looks for: the top project and the latest job keep up to
three bullets until every other entry is down to one and the extra projects are
gone. Education bullets below the latest degree go before any of that. Education
and experience entries are never removed (an honest timeline). Deterministic,
free, and can't introduce anything new.
"""

from __future__ import annotations

from collections.abc import Callable

from .generate import CVContent, EntryContent
from .select import SelectionPlan

MAX_TRIMS = 40
MAX_BULLETS = 4  # per entry; more than this reads as a wall of text
PROTECTED_BULLETS = 3


def trim_once(content: CVContent, plan: SelectionPlan) -> str | None:
    """Remove one piece of content in place. Returns what was removed, or None if nothing is left to trim."""
    education = {e.slug for e in plan.education}
    protected = {e[0].slug for e in (plan.experience, plan.projects) if e}
    entries = [e for e in content.entries if e.bullets]
    older_education = [e for e in entries if e.slug in education and e.slug != plan.education[0].slug]
    work = [e for e in entries if e.slug not in education]
    others = [e for e in work if e.slug not in protected]
    top = [e for e in work if e.slug in protected]

    def longest(candidates: list[EntryContent], minimum: int) -> EntryContent | None:
        candidates = [e for e in candidates if len(e.bullets) > minimum]
        # Ties go to the entry furthest down the page (least relevant).
        return max(reversed(candidates), key=lambda e: len(e.bullets)) if candidates else None

    def bullet(entry: EntryContent) -> str:
        return f"bullet from {entry.slug}: {entry.bullets.pop().text}"

    if older_education:
        return bullet(older_education[-1])
    if entry := longest(work, MAX_BULLETS):
        return bullet(entry)
    if entry := longest(others, 2):
        return bullet(entry)
    if content.summary is not None:
        content.summary = None
        return "summary"
    if entry := longest(others, 1):
        return bullet(entry)
    if entry := longest(top, PROTECTED_BULLETS):
        return bullet(entry)
    if len(plan.projects) > 1:
        dropped = plan.projects.pop()
        content.entries = [e for e in content.entries if e.slug != dropped.slug]
        return f"project {dropped.slug}"
    if entry := longest(entries, 1):
        return bullet(entry)
    return None


def fit_to_pages(
    content: CVContent, plan: SelectionPlan, render: Callable[[CVContent, SelectionPlan], int], *, page_limit: int
) -> list[str]:
    """Render, trim, repeat until it fits. `render` returns the page count. Returns the trim log."""
    trims: list[str] = []
    for _ in range(MAX_TRIMS + 1):
        if render(content, plan) <= page_limit:
            return trims
        removed = trim_once(content, plan)
        if removed is None:
            break
        trims.append(removed)
    trims.append(f"still over {page_limit} page(s) after trimming")
    return trims
