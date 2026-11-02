import datetime as dt
from pathlib import Path

import pytest
from typer.testing import CliRunner

from shortlist import cli
from shortlist.config import Config
from shortlist.job.parse import JobSpec, ParsedJob
from shortlist.llm import FakeBackend
from shortlist.pipeline.apply import run_apply
from shortlist.pipeline.context import JobContext
from shortlist.pipeline.fit import fit_to_pages, trim_once
from shortlist.pipeline.generate import Bullet, CVContent, EntryContent, LetterContent, SkillGroup, build_cv, cv_prompt, letter_data
from shortlist.pipeline.select import SelectionReply, validate_selection
from shortlist.pipeline.select import _prompt as select_prompt
from shortlist.pipeline.verify import Item, deterministic_issues, verify_and_repair
from shortlist.render.letter import render_letter
from shortlist.toolbox.claims import claim_id
from shortlist.toolbox.loader import load_toolbox
from shortlist.tracker import Tracker

FILES = {
    "profile.md": """---
type: profile
name: Ada Example
email: ada@example.com
location: Delft, Netherlands
links: {github: https://github.com/ada, linkedin: https://www.linkedin.com/in/ada-ex/, site: https://ada.dev}
headlines: [Backend engineer]
---
""",
    "skills.md": """---
type: skills
technical:
  - {name: Python, level: expert, years: 5}
  - {name: PostgreSQL, level: proficient}
---
""",
    "experience/acme.md": """---
type: experience
company: Acme
title: Backend Engineer
location: Amsterdam
start: 2022-01
---
## Highlights
- Cut p95 latency from 800 ms to 120 ms with a Redis cache.
- Mentored 2 new hires.
""",
    "projects/tracker.md": """---
type: project
name: Tracker
role: Contributor (3-person team)
repo: https://github.com/ada/tracker
start: 2024-03
end: 2024-03
stack: [FastAPI, Redis]
---
## Highlights
- Built a GTFS ingestion pipeline in FastAPI.
- Served 2,000 daily users.
""",
    "projects/draft.md": "---\ntype: project\nstatus: draft\nname: D\nrole: Sole developer\n---\n## Highlights\n- Secret.\n",
    "education/tu.md": """---
type: education
institution: TU Delft
degree: MSc
field: Computer Science
start: 2019-09
end: 2021-08
grade: "8.1/10"
---
""",
}

JOB = {
    "title": "Backend Engineer",
    "company": "Initech",
    "location": "Amsterdam",
    "remote": "hybrid",
    "seniority": "mid",
    "employment_type": "full-time",
    "must_haves": [{"text": "Python", "keywords": ["Python"]}, {"text": "Caching", "keywords": ["Redis"]}],
    "nice_to_haves": [{"text": "Kafka", "keywords": ["Kafka"]}],
    "responsibilities": ["Build APIs"],
    "keywords": ["Python", "Redis", "Kafka"],
    "stack": ["Python", "Redis", "Kafka"],
    "tone": "Plain.",
    "logistics": [],
    "red_flags": [],
    "language": "en",
}
JD = "Initech is hiring a Backend Engineer in Amsterdam. Python, Redis, Kafka. We run 40 services."


def cid(slug: str, kind: str, text: str) -> str:
    return claim_id(slug, f"{kind}:{text}")


LATENCY = cid("experience/acme", "highlight", "Cut p95 latency from 800 ms to 120 ms with a Redis cache.")
MENTOR = cid("experience/acme", "highlight", "Mentored 2 new hires.")
GTFS = cid("projects/tracker", "highlight", "Built a GTFS ingestion pipeline in FastAPI.")
USERS = cid("projects/tracker", "highlight", "Served 2,000 daily users.")


@pytest.fixture
def ctx(tmp_path) -> JobContext:
    for name, content in FILES.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(content)
    toolbox = load_toolbox(tmp_path)
    assert toolbox.issues == []
    return JobContext(job=JobSpec.from_parsed(ParsedJob.model_validate(JOB)), jd_text=JD, toolbox=toolbox)


SELECTION = {
    "emphasis": "Low-latency backends.",
    "entries": [
        {"slug": "experience/acme", "claim_ids": [LATENCY, "projects/tracker#00000000"]},
        {"slug": "projects/tracker", "claim_ids": [GTFS]},
    ],
    "projects": ["projects/tracker", "projects/draft", "projects/nope"],
    "skills": ["python", "Redis", "Kafka"],
    "keywords": [{"keyword": "Redis", "claim_ids": [LATENCY]}, {"keyword": "Kafka", "claim_ids": ["x#1"]}],
    "gaps": [],
}


def plan_for(ctx):
    return validate_selection(SelectionReply.model_validate(SELECTION), ctx, skills_max=18)


# --- select ----------------------------------------------------------------------


def test_selection_is_checked_against_the_toolbox(ctx):
    plan = plan_for(ctx)
    assert [e.slug for e in plan.experience] == ["experience/acme"]
    assert plan.experience[0].claim_ids == [LATENCY]  # claim from another file dropped
    assert [p.slug for p in plan.projects] == ["projects/tracker"]  # draft and unknown dropped
    assert [e.slug for e in plan.education] == ["education/tu"]  # always included
    assert plan.skills == ["Python", "Redis"]  # case fixed from vocabulary, unknown Kafka dropped
    assert plan.allowed_keywords == ["Redis"] and plan.gaps == ["Kafka"]
    assert len(plan.corrections) == 5


# --- assembly --------------------------------------------------------------------


def content(**changes):
    data = {
        "headline": "Backend engineer",
        "summary": None,
        "entries": [
            {"slug": "experience/acme", "bullets": [{"text": "Cut p95 latency from 800 ms to 120 ms with Redis.", "sources": [LATENCY]}]},
            {"slug": "projects/tracker", "bullets": [{"text": "Built a GTFS pipeline in FastAPI.", "sources": [GTFS]}]},
        ],
        "skills": [{"label": "Languages", "items": ["Python"]}],
    }
    return CVContent.model_validate({**data, **changes})


def test_build_cv_copies_facts_from_the_toolbox(ctx):
    cv = build_cv(ctx, plan_for(ctx), content())
    assert (cv["name"], cv["email"], cv["website"]) == ("Ada Example", "ada@example.com", "https://ada.dev")
    assert cv["social_networks"] == [
        {"network": "GitHub", "username": "ada"},
        {"network": "LinkedIn", "username": "ada-ex"},
    ]
    sections = cv["sections"]
    assert list(sections) == ["experience", "projects", "education", "skills"]
    job = sections["experience"][0]
    assert (job["company"], job["position"], job["start_date"], job["end_date"]) == ("Acme", "Backend Engineer", "2022-01", "present")
    project = sections["projects"][0]
    assert project["name"] == "[Tracker](https://github.com/ada/tracker)" and project["date"] == "2024-03"
    assert sections["education"][0]["highlights"] == ["Grade: 8.1/10"]
    assert sections["skills"] == [{"label": "Languages", "details": "Python"}]


def test_letter_data(ctx):
    letter = LetterContent(greeting="Dear Hiring Team,", paragraphs=[Bullet(text="Hello.", sources=[])], closing="Kind regards,")
    data = letter_data(ctx, letter, today=dt.date(2026, 11, 2))
    assert data["date"] == "2 November 2026"
    assert data["recipient"] == ["Hiring Team", "Initech", "Amsterdam"]
    assert data["subject"] == "Application for Backend Engineer"


# --- deterministic verification ---------------------------------------------------


@pytest.mark.parametrize(
    ("text", "sources", "slug", "expected"),
    [
        ("Cut p95 latency from 800 ms to 120 ms.", [LATENCY], "experience/acme", []),
        ("Cut p95 latency from 900 ms to 120 ms.", [LATENCY], "experience/acme", ["number(s) 900 not in the cited claims"]),
        ("Served 2000 daily users.", [USERS], "projects/tracker", []),
        ("Cut latency.", [GTFS], "experience/acme", ["cites no claim from experience/acme"]),
        ("Cut latency.", [], "experience/acme", ["cites no valid claim"]),
        ("Cut latency.", [LATENCY, "x#1"], "experience/acme", ["cites unknown claim IDs x#1"]),
        ("Mentored 2 new hires.", [MENTOR], "experience/acme", []),
        ("Led the GTFS pipeline team.", [GTFS], "projects/tracker", ["'led' isn't backed by the claims or the role"]),
        ("Built a GTFS pipeline in a 3-person team.", [GTFS], "projects/tracker", []),  # from the role fact
        ("Built a GTFS pipeline in a 4-person team.", [GTFS], "projects/tracker", ["number(s) 4 not in the cited claims"]),
    ],
)
def test_deterministic_issues(ctx, text, sources, slug, expected):
    assert deterministic_issues(Item("i", "bullet", text, sources, slug), ctx) == expected


def test_letter_numbers_may_come_from_the_jd(ctx):
    assert deterministic_issues(Item("l", "paragraph", "You run 40 services.", []), ctx) == []


# --- verify and repair ------------------------------------------------------------


def test_verify_repairs_then_drops(ctx):
    cv = content(
        headline="Staff engineer",
        entries=[
            {
                "slug": "experience/acme",
                "bullets": [
                    {"text": "Cut p95 latency from 800 ms to 120 ms with Redis.", "sources": [LATENCY]},
                    {"text": "Cut latency for 10M users.", "sources": [LATENCY]},
                ],
            },
            {"slug": "projects/tracker", "bullets": [{"text": "Designed the whole platform alone.", "sources": [GTFS]}]},
        ],
        skills=[{"label": "Tools", "items": ["Python", "Kubernetes"]}],
    )
    letter = LetterContent(
        greeting="Dear Hiring Team,",
        paragraphs=[Bullet(text="I cut p95 latency from 800 ms to 120 ms.", sources=[LATENCY])],
        closing="Kind regards,",
    )

    def responder(request):
        if "fact checker" in request.system:
            # First pass: the headline and both bad bullets fail; second pass: the repairs.
            if "Designed the whole platform alone." in request.prompt:
                verdicts = {"cv:experience/acme:0": "supported", "letter:0": "supported"}
                verdicts |= {"cv:headline": "overstated", "cv:projects/tracker:0": "overstated"}
                return {"verdicts": [{"id": k, "status": v, "reason": "r"} for k, v in verdicts.items()]}
            return {"verdicts": [{"id": "cv:projects/tracker:0", "status": "supported", "reason": "ok"}]}
        assert "You fix CV bullets" in request.system
        return {
            "items": [
                {"id": "cv:headline", "text": "", "sources": []},
                {"id": "cv:experience/acme:1", "text": "", "sources": []},
                {"id": "cv:projects/tracker:0", "text": "Contributed a GTFS pipeline in FastAPI.", "sources": [GTFS]},
            ]
        }

    backend = FakeBackend(responder)
    new_cv, new_letter, report = verify_and_repair(backend, ctx, cv, letter, verifier_model="v", repair_model="g")
    statuses = {i.id: i.status for i in report.items}
    assert statuses == {
        "cv:headline": "dropped",
        "cv:experience/acme:0": "ok",
        "cv:experience/acme:1": "dropped",  # number 10 failed deterministically, repair gave up
        "cv:projects/tracker:0": "repaired",
        "letter:0": "ok",
    }
    assert new_cv.headline == "Backend engineer"  # fallback to the profile headline
    assert [b.text for b in new_cv.entry("experience/acme").bullets] == ["Cut p95 latency from 800 ms to 120 ms with Redis."]
    assert new_cv.entry("projects/tracker").bullets[0].text == "Contributed a GTFS pipeline in FastAPI."
    assert new_cv.skills == [SkillGroup(label="Tools", items=["Python"])] and report.skills_removed == ["Kubernetes"]
    assert len(new_letter.paragraphs) == 1
    assert len(backend.calls) == 3  # verify, repair, re-verify


# --- fit -------------------------------------------------------------------------


def test_trim_order(ctx):
    plan = plan_for(ctx)
    plan.projects.append(plan.projects[0].model_copy(update={"slug": "projects/other"}))
    plan.education.append(plan.education[0].model_copy(update={"slug": "education/school"}))

    def bullets(prefix: str, n: int) -> list[dict]:
        return [{"text": f"{prefix}{i}", "sources": []} for i in range(n)]

    cv = content(
        summary={"text": "Backend engineer.", "sources": [LATENCY]},
        entries=[
            {"slug": "experience/acme", "bullets": bullets("a", 5)},
            {"slug": "projects/tracker", "bullets": bullets("b", 5)},
            {"slug": "projects/other", "bullets": bullets("c", 3)},
            {"slug": "education/tu", "bullets": bullets("t", 2)},
            {"slug": "education/school", "bullets": bullets("s", 1)},
        ],
    )
    removed = []
    while (step := trim_once(cv, plan)) is not None:
        removed.append(step)
    assert removed == [
        "bullet from education/school: s0",  # education below the latest degree goes first
        "bullet from projects/tracker: b4",  # nothing over 4; tie → the lower entry goes first
        "bullet from experience/acme: a4",
        "bullet from projects/other: c2",
        "summary",
        "bullet from projects/other: c1",
        "bullet from projects/tracker: b3",  # the top project and latest job keep 3 until the rest is gone
        "bullet from experience/acme: a3",
        "project projects/other",
        "bullet from projects/tracker: b2",
        "bullet from experience/acme: a2",
        "bullet from education/tu: t1",
        "bullet from projects/tracker: b1",
        "bullet from experience/acme: a1",
    ]
    assert [e.slug for e in plan.education] == ["education/tu", "education/school"]  # education is never dropped


def test_page_limit_reaches_the_prompts(ctx):
    assert "Page limit: 2" in select_prompt(ctx, 18, 2)
    assert "to fit 2 page(s)" in cv_prompt(ctx, plan_for(ctx), page_limit=2)


def test_fit_to_pages_stops_when_it_fits(ctx):
    plan, cv = plan_for(ctx), content()
    cv.entries[0].bullets *= 4
    pages = iter([2, 2, 1])
    trims = fit_to_pages(cv, plan, lambda c, p: next(pages), page_limit=1)
    assert len(trims) == 2 and len(cv.entries[0].bullets) == 2


# --- rendering -------------------------------------------------------------------


def test_letter_renders_text_literally(tmp_path, ctx):
    letter = LetterContent(
        greeting="Dear Hiring Team,",
        paragraphs=[Bullet(text="I like *stars*, #hashes, $dollars and @mentions.", sources=[])],
        closing="Kind regards,",
    )
    rendered = render_letter(letter_data(ctx, letter), tmp_path)
    assert rendered.pages == 1
    assert "*stars*, #hashes, $dollars and @mentions" in rendered.text
    assert "Ada Example" in rendered.text


# --- end to end -------------------------------------------------------------------


def pipeline_responder(request):
    system = request.system
    if "You plan a CV" in system:
        return SELECTION
    if "content of a CV" in system:
        return content(summary={"text": "Backend engineer who cuts latency.", "sources": [LATENCY]}).model_dump()
    if "body of a cover letter" in system:
        return {
            "greeting": "Dear Hiring Team,",
            "paragraphs": [{"text": "I cut p95 latency from 800 ms to 120 ms with a Redis cache.", "sources": [LATENCY]}] * 3,
            "closing": "Kind regards,",
        }
    if "senior technical recruiter" in system:
        criterion = {"evidence": "e", "score": 7.0}
        return {
            "must_haves": [{"id": "M1", "quote": "", "status": "shown"}, {"id": "M2", "quote": "", "status": "shown"}],
            "cv": {k: criterion for k in ("must_have_coverage", "relevance", "impact", "keywords", "seniority", "clarity", "overall")},
            "letter": {k: criterion for k in ("specificity", "evidence", "tone", "concision", "no_cliches")},
            "stuffing_evidence": "", "stuffing": "none", "strengths": [], "weaknesses": [], "verdict": "advance",
        }
    if "fact checker" in system:
        ids = [line.split(" ")[1] for line in request.prompt.splitlines() if line.startswith("### ")]
        return {"verdicts": [{"id": i, "status": "supported", "reason": "ok"} for i in ids]}
    raise AssertionError(system[:60])


def test_run_apply_writes_pdfs_and_trace(ctx, tmp_path):
    config = Config(root=tmp_path)
    folder = tmp_path / "applications" / "x"
    steps = []
    out = run_apply(FakeBackend(pipeline_responder), ctx, folder, config, today=dt.date(2026, 11, 2), on_step=steps.append)
    assert out.final_cv.name == "Ada_Example_CV_Initech.pdf" and out.final_cv.exists()
    assert out.final_letter.name == "Ada_Example_Cover_Letter_Initech.pdf"
    best = out.best
    assert best.cv_pdf.pages == 1 and "Cut p95 latency" in best.cv_pdf.text and "Acme" in best.cv_pdf.text
    assert "Secret" not in best.cv_pdf.text  # drafts never reach the page
    iteration = folder / "iterations" / "01"
    for name in ("draft.json", "verify.json", "cv.json", "letter.json", "cv.pdf", "letter.pdf", "trace.md", "ats.json", "judge.json"):
        assert (iteration / name).exists(), name
    trace = (iteration / "trace.md").read_text()
    assert f"`{LATENCY}` Cut p95 latency" in trace and "## Gaps (not claimed)\n- Kafka" in trace
    assert (folder / "selection.json").exists() and len(steps) == 5
    # 7.0 is below the threshold, but the judge found nothing fixable: one iteration, then stop.
    assert len(out.iterations) == 1 and out.stop == "NO_FIXABLE" and best.total == 7.0
    assert out.recommendation == "STRETCH"
    assert (folder / "result.json").exists() and "**STRETCH**" in out.report_path.read_text()


def test_cli_apply_stops_at_the_gate_without_force(tmp_path, monkeypatch):
    for name, text in FILES.items():
        (tmp_path / "toolbox" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "toolbox" / name).write_text(text)
    (tmp_path / "jd.md").write_text(JD * 5)

    def responder(request):
        if "extract a structured specification" in request.system:
            return JOB
        return {"assessments": [], "summary": "Nothing matches."}  # every requirement → missing

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_backend", lambda config, cache=True: FakeBackend(responder))
    result = CliRunner().invoke(cli.app, ["apply", "jd.md"])
    assert result.exit_code == 1, result.output
    assert "Use --force" in result.output
    assert not list(Path(tmp_path / "applications").glob("*/final"))
    [row] = Tracker.from_config(Config(root=tmp_path)).rows()
    assert row.run.verdict == "GATED"  # stopped jobs are tracked too


def test_cli_apply_runs_the_loop_and_tracks_it(tmp_path, monkeypatch):
    for name, text in FILES.items():
        (tmp_path / "toolbox" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "toolbox" / name).write_text(text)
    (tmp_path / "jd.md").write_text(JD * 5)
    judged, _ = scripted([judge_reply(6.8, fixes=("Lead with latency",)), judge_reply(7.2, fixes=("More",))])

    def responder(request):
        if "extract a structured specification" in request.system:
            return JOB
        if "assessments" in str(request.schema):
            evidence = {"M1": [LATENCY], "M2": [LATENCY], "N1": []}
            return {
                "assessments": [
                    {"requirement_id": r, "status": "covered" if ids else "missing", "claim_ids": ids, "reason": "r"}
                    for r, ids in evidence.items()
                ],
                "summary": "Good match.",
            }
        return judged(request)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_backend", lambda config, cache=True: FakeBackend(responder))
    result = CliRunner().invoke(cli.app, ["apply", "jd.md", "--max-iter", "2", "--threshold", "8"])
    assert result.exit_code == 0, result.output
    assert "Iteration 1: 6.80 (reject)" in result.output and "Iteration 2: 7.20" in result.output
    assert "Best: iteration 2" in result.output and "MAX_ITERATIONS" in result.output
    assert "STRETCH" in result.output and "report.md" in result.output
    assert "shortlist track applied 1" in result.output
    [row] = Tracker.from_config(Config(root=tmp_path)).rows()
    assert (row.run.verdict, row.run.score, row.run.history, row.status) == ("STRETCH", 7.2, [6.8, 7.2], "generated")
    assert row.run.settings["threshold"] == 8.0  # CLI overrides are recorded


# --- the loop --------------------------------------------------------------------


def judge_reply(score: float, verdict: str = "reject", fixes: tuple[str, ...] = (), gaps: tuple[str, ...] = ()) -> dict:
    criterion = {"evidence": "e", "score": score}
    weaknesses = [{"issue": f"Issue: {f}", "kind": "fixable", "fix": f} for f in fixes]
    weaknesses += [{"issue": g, "kind": "real_gap", "fix": ""} for g in gaps]
    return {
        "must_haves": [{"id": "M1", "quote": "Python", "status": "shown"}, {"id": "M2", "quote": "Redis", "status": "shown"}],
        "cv": {k: criterion for k in ("must_have_coverage", "relevance", "impact", "keywords", "seniority", "clarity", "overall")},
        "letter": {k: criterion for k in ("specificity", "evidence", "tone", "concision", "no_cliches")},
        "stuffing_evidence": "", "stuffing": "none", "strengths": ["Latency work"], "weaknesses": weaknesses, "verdict": verdict,
    }  # fmt: skip


def scripted(judge_replies: list[dict], cv_drafts: list[CVContent] | None = None):
    """The pipeline responder, with the judge (and optionally the CV writer) following a script."""
    judged, written, cv_prompts = iter(judge_replies), iter(cv_drafts or []), []

    def responder(request):
        if "senior technical recruiter" in request.system:
            return next(judged)
        if "content of a CV" in request.system:
            cv_prompts.append(request.prompt)
            draft = next(written, None)
            if draft is not None:
                return draft.model_dump()
        return pipeline_responder(request)

    return responder, cv_prompts


def test_loop_revises_until_it_passes(ctx, tmp_path):
    responder, cv_prompts = scripted(
        [judge_reply(6.0, fixes=("Lead with the latency result",), gaps=("No Kafka",)), judge_reply(7.8, "advance")]
    )
    folder = tmp_path / "app"
    out = run_apply(FakeBackend(responder), ctx, folder, Config(root=tmp_path), today=dt.date(2026, 11, 2))
    assert [i.total for i in out.iterations] == [6.0, 7.8]
    assert out.stop == "PASS" and out.best.number == 2 and out.recommendation == "GO"
    assert out.final_cv.read_bytes() == (folder / "iterations" / "02" / "cv.pdf").read_bytes()

    first, second = cv_prompts
    assert "previous draft" not in first
    assert "Your previous draft" in second and "- Lead with the latency result" in second
    assert "No Kafka" not in second  # real gaps never reach the generator
    assert "6.0" not in second and "score" not in second.lower()  # nor do scores
    assert (folder / "iterations" / "02" / "fixes.json").exists()

    report = out.report_path.read_text()
    assert "| 01 | 6.00 |" in report and "| 02 ★ | 7.80 |" in report
    assert "Stopped (PASS)" in report and "Iteration 02:\n- Lead with the latency result" in report


def test_loop_outputs_the_best_iteration_on_a_plateau(ctx, tmp_path):
    responder, _ = scripted([judge_reply(6.5, fixes=("Tighten bullets",), gaps=("No Kafka",)), judge_reply(6.3, fixes=("x",))])
    folder = tmp_path / "app"
    out = run_apply(FakeBackend(responder), ctx, folder, Config(root=tmp_path))
    assert out.stop == "PLATEAU" and out.best.number == 1 and out.recommendation == "STRETCH"
    assert out.final_cv.read_bytes() == (folder / "iterations" / "01" / "cv.pdf").read_bytes()
    report = out.report_path.read_text()
    assert "## What no rewording can fix\n\n- No Kafka" in report
    assert "## Fixable, but not fixed in time\n\n- Issue: Tighten bullets: Tighten bullets" in report


def test_loop_stops_after_one_draft_when_the_score_is_hopeless(ctx, tmp_path):
    responder, cv_prompts = scripted([judge_reply(5.0, fixes=("Tighten bullets",), gaps=("No Kafka",))])
    backend = FakeBackend(responder)
    out = run_apply(backend, ctx, tmp_path / "app", Config(root=tmp_path))
    assert out.stop == "HOPELESS" and len(out.iterations) == 1 and out.recommendation == "NO-GO" and len(cv_prompts) == 1
    assert "Stopped (HOPELESS)" in out.report_path.read_text()
    writing = [r for r in backend.calls if r.model == "opus"]
    assert writing and all(r.effort == "medium" for r in writing)  # the generator's default effort
    assert all(r.effort == "" for r in backend.calls if r.model != "opus")


def test_keyword_stuffing_is_rewritten_once_before_judging(ctx, tmp_path):
    bullet = {"text": "Used a Redis cache.", "sources": [LATENCY]}
    stuffed = content(entries=[{"slug": "experience/acme", "bullets": [bullet] * 4}])
    still_stuffed = content(entries=[{"slug": "experience/acme", "bullets": [bullet] * 4}], headline="Redis engineer")
    responder, cv_prompts = scripted([judge_reply(7.0)], [stuffed, still_stuffed])
    out = run_apply(FakeBackend(responder), ctx, tmp_path / "app", Config(root=tmp_path))
    assert len(cv_prompts) == 2 and 'Mention "Redis" at most 3 times' in cv_prompts[1]
    it = out.best
    assert it.rewrote_for_stuffing and (it.folder / "redraft.json").exists()
    assert it.stuffing.over_repeated == {"Redis": 5}  # no better (one violation each): the rewrite is kept
    # The judge said "none", but the detector's finding still costs points.
    assert it.judgement.score.penalty == 0.5 and it.total == 6.5
    assert "raised from none to mild by the deterministic detector" in it.judgement.corrections[0]


def test_rerun_starts_a_fresh_history(ctx, tmp_path):
    folder = tmp_path / "app"
    stale = folder / "iterations" / "03"
    stale.mkdir(parents=True)
    run_apply(FakeBackend(pipeline_responder), ctx, folder, Config(root=tmp_path))
    assert not stale.exists() and (folder / "iterations" / "01" / "judge.json").exists()
