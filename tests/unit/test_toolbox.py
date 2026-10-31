from pathlib import Path
from textwrap import dedent

import pytest
from typer.testing import CliRunner

from shortlist.cli import app
from shortlist.config import load_config
from shortlist.toolbox.check import check_toolbox
from shortlist.toolbox.claims import build_claims, claim_id
from shortlist.toolbox.loader import load_toolbox, parse_body
from shortlist.toolbox.scaffold import init_project

PROFILE = """\
---
type: profile
name: Ada Example
email: ada@example.com
---
## Highlights
- 5 years of backend development.
"""

EXPERIENCE = """\
---
type: experience
company: Acme
title: Backend Engineer
start: 2021-02
end: present
---
## Highlights
- Cut p95 latency from 800 ms to 120 ms with a Redis cache.
- Mentored new hires.
  Ran onboarding sessions.
<!-- - Commented-out bullet that must not become a claim. -->

## Angles
- backend: caching
- data: pipelines

## Private notes
- Don't mention the client.
"""

PROJECT_DRAFT = """\
---
type: project
status: draft
name: Tracker
role: Sole developer
---
## Highlights
- Served 2,000 daily users. <!-- TODO verify -->
"""

SKILLS = """\
---
type: skills
technical:
  - name: Python
    level: expert
    years: 5
    evidence: [experience/acme, projects/missing]
  - name: Go
    level: familiar
---
"""


def write(root: Path, files: dict[str, str]) -> Path:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(content), encoding="utf-8")
    return root


@pytest.fixture
def toolbox_dir(tmp_path):
    return write(
        tmp_path / "toolbox",
        {
            "profile.md": PROFILE,
            "experience/acme.md": EXPERIENCE,
            "projects/tracker.md": PROJECT_DRAFT,
            "skills.md": SKILLS,
        },
    )


# --- body parsing --------------------------------------------------------------


def test_parse_body_sections_bullets_angles_and_notes():
    body = parse_body(EXPERIENCE.split("---\n", 2)[2])
    assert body.highlights == [
        "Cut p95 latency from 800 ms to 120 ms with a Redis cache.",
        "Mentored new hires. Ran onboarding sessions.",
    ]
    assert body.angles == {"backend": "caching", "data": "pipelines"}
    assert body.private_notes == ["Don't mention the client."]
    assert "commented-out" not in body.sections["highlights"].lower()


def test_parse_body_collects_todo_markers():
    assert parse_body("## Highlights\n- x <!-- TODO verify -->\n").todos == ["- x <!-- TODO verify -->"]


# --- loading -------------------------------------------------------------------


def test_load_valid_files(toolbox_dir):
    toolbox = load_toolbox(toolbox_dir)
    assert toolbox.issues == []
    assert toolbox.profile.data.name == "Ada Example"
    assert [f.slug for f in toolbox.experience] == ["experience/acme"]
    assert toolbox.experience[0].data.start == "2021-02"
    assert toolbox.projects[0].is_draft


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("---\ntype: experience\ncompany: A\ntitle: B\nstart: 2023-05\nend: 2022-01\n---\n", "end (2022-01) is before"),
        ("---\ntype: experience\ncompany: A\ntitle: B\nstart: May 2023\n---\n", "expected YYYY, YYYY-MM"),
        ("---\ntype: experience\ncompany: A\nstart: 2023\n---\n", "title: Field required"),
        ("---\ntype: experience\ncompany: A\ntitle: B\nstart: 2023\nmanager: Bob\n---\n", "manager: Extra inputs"),
        ("---\ntype: project\nname: X\nrole: Y\n---\n", "files here must be 'experience'"),
        ("no frontmatter at all\n", "missing frontmatter"),
        ("---\ntype: [unclosed\n---\n", "invalid YAML"),
    ],
)
def test_invalid_files_become_errors(tmp_path, content, message):
    toolbox = load_toolbox(write(tmp_path, {"experience/bad.md": content}))
    assert toolbox.experience == []
    assert any(i.severity == "error" and i.file == "experience/bad" and message in i.message for i in toolbox.issues)


def test_yaml_dates_and_years_are_normalized(tmp_path):
    content = "---\ntype: education\ninstitution: U\ndegree: BSc\nfield: CS\nstart: 2019\nend: 2022-07-01\n---\n"
    education = load_toolbox(write(tmp_path, {"education/u.md": content})).education[0].data
    assert (education.start, education.end) == ("2019", "2022-07")


def test_missing_folder_is_an_error(tmp_path):
    toolbox = load_toolbox(tmp_path / "nope")
    assert toolbox.issues[0].severity == "error"


def test_unknown_entries_are_warned_about(tmp_path):
    toolbox = load_toolbox(write(tmp_path, {"profile.md": PROFILE, "notes.md": "x", "README.md": "readme"}))
    assert [(i.severity, i.file) for i in toolbox.issues] == [("warning", "notes.md")]


# --- claims --------------------------------------------------------------------


def test_claims_exclude_drafts_and_private_notes(toolbox_dir):
    claims = build_claims(load_toolbox(toolbox_dir))
    texts = [c.text for c in claims]
    assert "Backend Engineer at Acme (2021-02 – present)" in texts
    assert "Cut p95 latency from 800 ms to 120 ms with a Redis cache." in texts
    assert "Python: expert, 5 years" in texts
    assert not any("2,000" in t or "client" in t for t in texts)
    assert any("2,000" in c.text for c in build_claims(load_toolbox(toolbox_dir), include_drafts=True))


def test_claim_ids_are_stable_under_reordering_and_whitespace(tmp_path):
    a = load_toolbox(write(tmp_path / "a", {"experience/acme.md": EXPERIENCE}))
    reordered = EXPERIENCE.replace(
        "- Cut p95 latency from 800 ms to 120 ms with a Redis cache.\n- Mentored new hires.\n  Ran onboarding sessions.\n",
        "- Mentored new hires.\n  Ran onboarding sessions.\n- Cut p95 latency from  800 ms to 120 ms with a Redis cache.\n",
    )
    b = load_toolbox(write(tmp_path / "b", {"experience/acme.md": reordered}))
    assert {c.id for c in build_claims(a)} == {c.id for c in build_claims(b)}


def test_claim_id_format():
    assert claim_id("projects/x", "hello").startswith("projects/x#")
    assert len(claim_id("projects/x", "hello").split("#")[1]) == 8


# --- check ---------------------------------------------------------------------


def test_check_reports_quality_issues(toolbox_dir):
    issues = check_toolbox(load_toolbox(toolbox_dir))
    found = {(i.severity, i.file, i.message.split(":")[0]) for i in issues}
    assert ("error", "skills", "Python") in found  # evidence 'projects/missing' does not exist
    assert ("info", "skills", "Go") in found  # no evidence
    assert ("info", "projects/tracker", "draft") in found
    assert ("warning", "projects/tracker", "1 TODO marker(s) left to resolve") in found
    assert ("info", "experience/acme", "highlight has no number/metric") in found
    assert ("warning", "preferences", "preferences.md is missing; the gate can't check dealbreakers") in found
    assert issues[0].severity == "error"  # errors sort first


def test_check_requires_profile(tmp_path):
    issues = check_toolbox(load_toolbox(write(tmp_path, {"experience/acme.md": EXPERIENCE})))
    assert any(i.severity == "error" and i.file == "profile" for i in issues)


# --- init and CLI ---------------------------------------------------------------


def test_init_scaffold_is_valid_and_all_draft(tmp_path):
    results = init_project(tmp_path, tmp_path / "toolbox")
    assert all(created for _, created in results)
    toolbox = load_toolbox(tmp_path / "toolbox")
    assert toolbox.issues == []
    assert all(f.is_draft for f in toolbox.files())
    assert build_claims(toolbox) == []
    assert not [i for i in check_toolbox(toolbox) if i.severity == "error"]
    assert load_config(tmp_path).toolbox_path == (tmp_path / "toolbox").resolve()


def test_init_never_overwrites(tmp_path):
    write(tmp_path, {"toolbox/profile.md": PROFILE})
    results = dict(init_project(tmp_path, tmp_path / "toolbox"))
    assert results[tmp_path / "toolbox" / "profile.md"] is False
    assert (tmp_path / "toolbox" / "profile.md").read_text() == PROFILE


def test_cli_check_exit_codes(toolbox_dir, monkeypatch):
    monkeypatch.chdir(toolbox_dir.parent)
    runner = CliRunner()
    result = runner.invoke(app, ["toolbox", "check"])
    assert result.exit_code == 1  # broken evidence reference
    assert "does not exist" in result.output

    (toolbox_dir / "skills.md").write_text(SKILLS.replace(", projects/missing", ""))
    result = runner.invoke(app, ["toolbox", "check"])
    assert result.exit_code == 0, result.output


def test_cli_claims_filters_by_source(toolbox_dir, monkeypatch):
    monkeypatch.chdir(toolbox_dir.parent)
    result = CliRunner().invoke(app, ["toolbox", "claims", "--source", "experience/acme"])
    assert result.exit_code == 0
    assert "Redis" in result.output and "Python: expert" not in result.output


def test_config_rejects_unknown_keys(tmp_path):
    from shortlist.config import ConfigError

    (tmp_path / "shortlist.toml").write_text("[loop]\nthreshhold = 8\n")
    with pytest.raises(ConfigError, match="threshhold"):
        load_config(tmp_path)
