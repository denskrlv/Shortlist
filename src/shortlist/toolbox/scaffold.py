"""`shortlist init`: create shortlist.toml and a starter toolbox from bundled templates.

Existing files are never overwritten, so running it again only fills in what's missing.
"""

from __future__ import annotations

from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

from shortlist.config import CONFIG_FILE

TEMPLATES = files("shortlist") / "templates"


def init_project(root: Path, toolbox_path: Path) -> list[tuple[Path, bool]]:
    """Copy templates into place. Returns (path, created) for every template file."""
    results = [_copy(TEMPLATES / CONFIG_FILE, root / CONFIG_FILE)]
    for source, relative in _walk(TEMPLATES / "toolbox", Path()):
        results.append(_copy(source, toolbox_path / relative))
    return results


def _walk(node: Traversable, relative: Path):
    for child in sorted(node.iterdir(), key=lambda c: c.name):
        if child.is_dir():
            yield from _walk(child, relative / child.name)
        elif child.name.endswith(".md"):
            yield child, relative / child.name


def _copy(source: Traversable, target: Path) -> tuple[Path, bool]:
    if target.exists():
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    return target, True
