"""Small helpers shared across modules."""

from __future__ import annotations

import re


def slugify(text: str, *, max_length: int = 60, default: str = "item") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:max_length].strip("-")
    return slug or default
