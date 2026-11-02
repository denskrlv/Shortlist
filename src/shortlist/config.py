"""Configuration from `shortlist.toml`, with defaults for every key.

Sections mirror PLAN.md §12. Keys for later milestones are defined now so the
file format stays stable as features land.
"""

from __future__ import annotations

import tomllib
from typing import Literal
from pathlib import Path

import pydantic

CONFIG_FILE = "shortlist.toml"


class _Section(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")


class ToolboxConfig(_Section):
    path: Path = Path("toolbox")


class OutputConfig(_Section):
    dir: Path = Path("applications")  # one folder per job
    language: str = "en"
    cv_theme: str = "engineeringresumes"
    letter_template: str = "default"
    page_limit: int = 1
    paper: Literal["a4", "us-letter"] = "a4"


class LoopConfig(_Section):
    threshold: float = 7.5
    max_iterations: int = 4
    plateau_delta: float = 0.3
    stretch_margin: float = 1.0  # STRETCH: within this of the threshold with no must-have missing
    hopeless_margin: float = 2.0  # stop rewriting when the score is more than this below the threshold


class GateConfig(_Section):
    max_missing_must_haves: int = 1
    min_coverage: float = 0.75


class JudgeConfig(_Section):
    letter_weight: float = 0.15
    samples: int = 1


class ModelsConfig(_Section):
    parser: str = "sonnet"
    gate: str = "sonnet"
    selector: str = "sonnet"
    generator: str = "opus"
    # Thinking effort for the generator's calls (writing and repairs); "" keeps Claude Code's default.
    generator_effort: Literal["", "low", "medium", "high", "xhigh", "max"] = "medium"
    verifier: str = "sonnet"
    judge: str = "sonnet"
    importer: str = "sonnet"  # drafts toolbox files in `toolbox import-github`


class LimitsConfig(_Section):
    keyword_max_repeats: int = 3
    skills_max_items: int = 18


class TrackerConfig(_Section):
    enabled: bool = True
    db_path: Path = Path("shortlist.db")
    ui_port: int = 8765
    ghosted_after_days: int = 21


class Config(_Section):
    toolbox: ToolboxConfig = ToolboxConfig()
    output: OutputConfig = OutputConfig()
    loop: LoopConfig = LoopConfig()
    gate: GateConfig = GateConfig()
    judge: JudgeConfig = JudgeConfig()
    models: ModelsConfig = ModelsConfig()
    limits: LimitsConfig = LimitsConfig()
    tracker: TrackerConfig = TrackerConfig()

    # Directory the config was loaded from; relative paths resolve against it.
    root: Path = pydantic.Field(default=Path("."), exclude=True)

    def resolve(self, path: Path) -> Path:
        return path if path.is_absolute() else (self.root / path).resolve()

    @property
    def applications_path(self) -> Path:
        return self.resolve(self.output.dir)

    @property
    def db_path(self) -> Path:
        return self.resolve(self.tracker.db_path)

    @property
    def toolbox_path(self) -> Path:
        return self.resolve(self.toolbox.path)


class ConfigError(ValueError):
    pass


def load_config(root: Path | None = None) -> Config:
    """Read `shortlist.toml` from `root` (default: cwd). Missing file → all defaults."""
    root = (root or Path.cwd()).resolve()
    path = root / CONFIG_FILE
    data: dict = {}
    if path.exists():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{path}: {e}") from e
    try:
        return Config.model_validate({**data, "root": root})
    except pydantic.ValidationError as e:
        raise ConfigError(f"{path}: {e}") from e
