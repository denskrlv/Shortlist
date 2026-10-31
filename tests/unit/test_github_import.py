import datetime as dt
import json

import pytest
import typer
from typer.testing import CliRunner

from shortlist import cli
from shortlist.llm import FakeBackend
from shortlist.toolbox.check import check_toolbox
from shortlist.toolbox.claims import build_claims
from shortlist.toolbox.github import GhClient, GitHubError, RepoSummary, activity_period, collect_facts, list_repos
from shortlist.toolbox.github_import import import_repos, render_project, slugify
from shortlist.toolbox.loader import load_toolbox

TODAY = dt.date(2026, 10, 31)

README = """# Transit Tracker
Realtime bus positions for 3 cities. We cache GTFS feeds in Redis to keep p95 latency under 120 ms.
"""

REPO_LIST = [
    {
        "name": "transit-tracker",
        "nameWithOwner": "ada/transit-tracker",
        "url": "https://github.com/ada/transit-tracker",
        "description": "Realtime transit map",
        "primaryLanguage": {"name": "Python"},
        "stargazerCount": 2,
        "pushedAt": "2026-01-10T00:00:00Z",
        "repositoryTopics": [{"name": "gtfs"}],
        "isFork": False,
        "isArchived": False,
        "isPrivate": False,
        "parent": None,
    },
    {
        "name": "team-thing",
        "nameWithOwner": "ada/team-thing",
        "url": "https://github.com/ada/team-thing",
        "description": None,
        "primaryLanguage": None,
        "stargazerCount": 9,
        "pushedAt": "2026-05-01T00:00:00Z",
        "repositoryTopics": [],
        "isFork": True,
        "isArchived": False,
        "isPrivate": False,
        "parent": {"name": "thing", "owner": {"login": "org"}},
    },
    {
        "name": "fresh",
        "nameWithOwner": "ada/fresh",
        "url": "https://github.com/ada/fresh",
        "description": "",
        "primaryLanguage": None,
        "stargazerCount": 0,
        "pushedAt": "2026-10-30T00:00:00Z",
        "repositoryTopics": [],
        "isFork": False,
        "isArchived": False,
        "isPrivate": True,
        "parent": None,
    },
    {"name": "old", "nameWithOwner": "ada/old", "url": "u", "isArchived": True, "isFork": False},
]

COMMITS = ["2024-03-02T10:00:00Z", "2024-04-15T10:00:00Z", "2024-06-01T10:00:00Z", "2026-01-10T10:00:00Z"]


def fake_gh(commits=COMMITS, contributors=(("ada", 4),), calls=None):
    """A gh runner that answers the handful of requests the importer makes."""

    def run(args):
        if calls is not None:
            calls.append(args)
        path = next((a for a in args if a.startswith("repos/") or a == "user"), "")
        if args[1:3] == ["repo", "list"]:
            return 0, json.dumps(REPO_LIST), ""
        if path == "user":
            return 0, "ada\n", ""
        if path.endswith("/languages"):
            return 0, json.dumps({"Python": 900, "Dockerfile": 100}), ""
        if path.endswith("/contents"):
            return 0, json.dumps([{"name": "pyproject.toml", "type": "file"}, {"name": "src", "type": "dir"}]), ""
        if path.endswith("/contents/pyproject.toml"):
            return 0, '[project]\ndependencies = ["fastapi", "redis"]\n', ""
        if path.endswith("/readme"):
            return 0, README, ""
        if "/commits?" in path:
            return (0, "\n".join(commits), "") if commits else (1, "", "gh: Git Repository is empty. (HTTP 409)")
        if "/contributors" in path:
            return 0, json.dumps([{"login": l, "contributions": n} for l, n in contributors]), ""
        return 1, "", "gh: Not Found (HTTP 404)"

    return GhClient(run=run)


DRAFT = {
    "name": "Transit Tracker",
    "problem": "Shows realtime bus positions.",
    "what_i_did": ["Built the GTFS ingestion and the API."],
    "stack": ["Python", "FastAPI", "Redis"],
    "tags": ["backend", "data"],
    "highlights": [
        {"text": "Kept p95 latency under 120 ms by caching GTFS feeds in Redis.", "evidence": "We cache GTFS feeds in Redis to keep p95 latency under 120 ms.", "needs_metric": False},
        {"text": "Served 5,000 daily users across 3 cities.", "evidence": "Realtime bus positions for 3 cities.", "needs_metric": False},
        {"text": "Designed a REST API for live positions.", "evidence": "", "needs_metric": True},
        {"text": "Containerized the service.", "evidence": "Deploys with Kubernetes", "needs_metric": False},
    ],
    "angles": [{"angle": "backend", "pitch": "caching and API design"}],
}


def repo(name="transit-tracker"):
    return next(r for r in list_repos(fake_gh(), "ada") if r.name == name)


# --- gh data ---------------------------------------------------------------------


def test_list_repos_skips_archived_and_ranks_forks_last():
    names = [r.name for r in list_repos(fake_gh(), "ada")]
    assert names == ["transit-tracker", "fresh", "team-thing"]  # stars first, forks last despite 9 stars
    fork = repo("team-thing")
    assert fork.is_fork and fork.upstream == "org/thing"


def test_activity_period_ignores_later_touch_ups():
    period = activity_period(COMMITS, today=TODAY)
    assert (period.start, period.end, period.commits, period.outside) == ("2024-03", "2024-06", 3, 1)


def test_activity_period_recent_burst_is_ongoing():
    assert activity_period(["2026-10-01T00:00:00Z", "2026-10-25T00:00:00Z"], today=TODAY).end == "present"
    assert activity_period([], today=TODAY) is None


def test_collect_facts():
    facts = collect_facts(fake_gh(), repo(), "ada", today=TODAY)
    assert facts.languages == {"Python": 90.0, "Dockerfile": 10.0}
    assert facts.top_level == ["pyproject.toml", "src/"]
    assert "fastapi" in facts.manifests["pyproject.toml"]
    assert "GTFS" in facts.readme
    assert facts.is_solo and facts.my_commits == 4


def test_empty_repo_has_no_period():
    facts = collect_facts(fake_gh(commits=[], contributors=()), repo("fresh"), "ada", today=TODAY)
    assert facts.period is None and facts.my_commits == 0


def test_gh_errors_are_raised():
    gh = GhClient(run=lambda args: (1, "", "gh: Bad credentials (HTTP 401)"))
    with pytest.raises(GitHubError, match="Bad credentials"):
        gh.login()


# --- rendering -------------------------------------------------------------------


def render(**gh_kwargs):
    from shortlist.toolbox.github_import import ProjectDraft

    facts = collect_facts(fake_gh(**gh_kwargs), repo(), "ada", today=TODAY)
    return render_project(facts, ProjectDraft.model_validate(DRAFT), today=TODAY)


def test_render_marks_unbacked_highlights(tmp_path):
    markdown = render()
    lines = {line.split(" <!--")[0]: line for line in markdown.splitlines() if line.startswith("- ")}

    backed = lines["- Kept p95 latency under 120 ms by caching GTFS feeds in Redis."]
    assert "source:" in backed and "TODO" not in backed
    invented = lines["- Served 5,000 daily users across 3 cities."]
    assert "TODO verify: number(s) 5000 not in the repo" in invented
    inferred = lines["- Designed a REST API for live positions."]
    assert "TODO verify: inferred" in inferred and "add metric?" in inferred
    misquoted = lines["- Containerized the service."]
    assert "quote not found" in misquoted and "Kubernetes" not in misquoted


def test_rendered_draft_is_a_valid_toolbox_file(tmp_path):
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "transit-tracker.md").write_text(render())
    toolbox = load_toolbox(tmp_path)
    assert toolbox.issues == []
    project = toolbox.projects[0]
    assert project.is_draft
    assert project.data.role == "Sole developer"
    assert (project.data.start, project.data.end) == ("2024-03", "2024-06")
    assert project.data.stack == ["Python", "FastAPI", "Redis"]
    assert len(project.body.highlights) == 4
    assert build_claims(toolbox) == []  # drafts never become claims
    assert any("TODO marker" in i.message for i in check_toolbox(toolbox))


def test_team_project_role_and_note():
    markdown = render(contributors=(("ada", 4), ("bob", 12), ("cy", 2)))
    assert "role: Contributor (3-person team)" in markdown
    assert "you made 4 of 18 commits" in markdown
    assert "describe only your own part" in markdown
    highlights = [line for line in markdown.splitlines() if line.startswith("- ") and "cities" in line]
    assert all("was this your part?" in line for line in highlights)


def test_slugify():
    assert slugify("LaplaceRedux") == "laplaceredux"
    assert slugify("eve_lm.v2") == "eve-lm-v2"


# --- import ----------------------------------------------------------------------


def run_import(tmp_path, repos, **kwargs):
    backend = FakeBackend(lambda request: DRAFT)
    results = import_repos(
        fake_gh(), backend, repos, toolbox_path=tmp_path, author="ada", model="sonnet", today=TODAY, workers=1, **kwargs
    )
    return results, backend


def test_import_writes_drafts(tmp_path):
    results, backend = run_import(tmp_path, [repo()])
    assert [(r.action, r.path.name) for r in results] == [("created", "transit-tracker.md")]
    assert results[0].detail == "4 highlights, 3 to verify"
    request = backend.calls[0]
    assert "GTFS feeds" in request.prompt and "fastapi" in request.prompt
    assert "never invent" in request.system.lower()


def test_import_never_touches_reviewed_files(tmp_path):
    path = tmp_path / "projects" / "my-transit.md"
    path.parent.mkdir()
    reviewed = "---\ntype: project\nname: T\nrole: Sole developer\nrepo: https://github.com/ada/transit-tracker/\n---\n"
    path.write_text(reviewed)
    results, backend = run_import(tmp_path, [repo()], overwrite=True)
    assert results[0].action == "skipped" and results[0].path == path
    assert path.read_text() == reviewed and backend.calls == []


def test_import_redrafts_drafts_only_with_overwrite(tmp_path):
    run_import(tmp_path, [repo()])
    path = tmp_path / "projects" / "transit-tracker.md"
    path.write_text(path.read_text() + "\nmy edits\n")
    results, _ = run_import(tmp_path, [repo()])
    assert results[0].action == "skipped" and "my edits" in path.read_text()
    results, _ = run_import(tmp_path, [repo()], overwrite=True)
    assert results[0].action == "updated" and "my edits" not in path.read_text()


def test_dry_run_writes_nothing(tmp_path):
    results, _ = run_import(tmp_path, [repo()], dry_run=True)
    assert results[0].action == "preview" and "type: project" in results[0].markdown
    assert not (tmp_path / "projects").exists()


def test_llm_failure_is_reported_per_repo(tmp_path):
    results = import_repos(
        fake_gh(), FakeBackend([]), [repo()], toolbox_path=tmp_path, author="ada", model="m", today=TODAY
    )
    assert results[0].action == "failed" and "ran out" in results[0].detail


# --- CLI -------------------------------------------------------------------------


def test_parse_selection():
    repos = list_repos(fake_gh(), "ada")
    assert [r.name for r in cli.parse_selection("3, 1", repos)] == ["transit-tracker", "team-thing"]
    assert [r.name for r in cli.parse_selection("1-2,FRESH", repos)] == ["transit-tracker", "fresh"]
    for bad in ("4", "0-1", "nope", "2-1"):
        with pytest.raises(typer.BadParameter):
            cli.parse_selection(bad, repos)


def test_cli_import_with_picker_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "GhClient", lambda: fake_gh())
    monkeypatch.setattr(cli, "_backend", lambda config, cache=True: FakeBackend(lambda request: DRAFT))
    result = CliRunner().invoke(cli.app, ["toolbox", "import-github", "--limit", "1"], input="\n")
    assert result.exit_code == 0, result.output
    assert "team-thing" in result.output  # listed in the picker
    assert (tmp_path / "toolbox" / "projects" / "transit-tracker.md").exists()
    assert not (tmp_path / "toolbox" / "projects" / "fresh.md").exists()
