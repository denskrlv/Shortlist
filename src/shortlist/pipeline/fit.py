"""Fit the CV to the page limit by removing content, never by rewriting it.

Trimming only deletes verified bullets, so the result stays verified. Bullets are
already ordered most relevant first, so the last bullet of the longest entry goes
first. That is deterministic, free and can't introduce anything new.
"""

from __future__ import annotations

from collections.abc import Callable

from .generate import CVContent
from .select import SelectionPlan

MAX_TRIMS = 20


def trim_once(content: CVContent, plan: SelectionPlan) -> str | None:
    """Remove one piece of content in place. Returns what was removed, or None if nothing is left to trim."""
    with_bullets = [e for e in content.entries if e.bullets]

    def longest(minimum: int):
        candidates = [e for e in with_bullets if len(e.bullets) > minimum]
        # Ties go to the entry furthest down the page (least relevant).
        return max(reversed(candidates), key=lambda e: len(e.bullets)) if candidates else None

    if entry := longest(2):
        return f"bullet from {entry.slug}: {entry.bullets.pop().text}"
    if content.summary is not None:
        content.summary = None
        return "summary"
    if entry := longest(1):
        return f"bullet from {entry.slug}: {entry.bullets.pop().text}"
    if len(plan.projects) > 1:
        dropped = plan.projects.pop()
        content.entries = [e for e in content.entries if e.slug != dropped.slug]
        return f"project {dropped.slug}"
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
