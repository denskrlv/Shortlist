"""What every pipeline stage after the gate works from: one job, one toolbox."""

from __future__ import annotations

from dataclasses import dataclass, field

from shortlist.job.parse import JobSpec
from shortlist.toolbox.claims import Claim, build_claims
from shortlist.toolbox.loader import Toolbox
from shortlist.toolbox.models import Education, Experience, Project, ToolboxFile

from .gate import Coverage


@dataclass
class JobContext:
    job: JobSpec
    jd_text: str
    toolbox: Toolbox
    coverage: Coverage | None = None
    claims: list[Claim] = field(default_factory=list)

    def __post_init__(self):
        if not self.claims:
            self.claims = build_claims(self.toolbox)
        self.claims_by_id = {c.id: c for c in self.claims}

    def reviewed(self, files: list[ToolboxFile]) -> list[ToolboxFile]:
        return sorted((f for f in files if not f.is_draft), key=lambda f: getattr(f.data, "start", None) or "", reverse=True)

    @property
    def experience(self) -> list[ToolboxFile[Experience]]:
        return self.reviewed(self.toolbox.experience)

    @property
    def projects(self) -> list[ToolboxFile[Project]]:
        return self.reviewed(self.toolbox.projects)

    @property
    def education(self) -> list[ToolboxFile[Education]]:
        return self.reviewed(self.toolbox.education)

    def file(self, slug: str) -> ToolboxFile | None:
        found = self.toolbox.get(slug)
        return found if found is not None and not found.is_draft else None

    def claims_for(self, slug: str) -> list[Claim]:
        return [c for c in self.claims if c.source == slug]

    def skill_vocabulary(self) -> dict[str, str]:
        """lowercase → display name of every skill the CV may list: skills.md plus reviewed stacks."""
        names: list[str] = []
        if self.toolbox.skills and not self.toolbox.skills.is_draft:
            names += [s.name for s in self.toolbox.skills.data.technical]
        for file in self.experience + self.projects:
            names += getattr(file.data, "stack", [])
        vocabulary: dict[str, str] = {}
        for name in names:
            vocabulary.setdefault(name.strip().lower(), name.strip())
        return vocabulary
