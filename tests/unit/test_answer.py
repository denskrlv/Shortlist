import re

import pytest
from fastapi.testclient import TestClient
from test_apply import FILES, JD, JOB, LATENCY, cid
from test_tracker import GATE, JD as JD_TEXT, JOB as TRACKED_JOB, apply_output
from typer.testing import CliRunner

from shortlist import cli, prompts
from shortlist.applications import write_jd, write_json
from shortlist.config import Config
from shortlist.job.parse import JobSpec, ParsedJob
from shortlist.llm import FakeBackend
from shortlist.pipeline.answer import Question, answer_context, answer_questions, load_answers, save_answers
from shortlist.toolbox.check import check_toolbox
from shortlist.toolbox.claims import build_claims, situation_claims
from shortlist.toolbox.loader import load_toolbox
from shortlist.tracker import Tracker
from shortlist.web.app import _questions, create_app

SITUATION = """\
---
type: situation
---
## Work authorization
- I hold a Dutch orientation year permit, valid until 2027-08.
- After it ends, I need an IND-recognised sponsor.

## Motivation
- I like small product teams.

## Private notes
- Keep visa answers short.
"""
PERMIT = cid("situation", "situation", "Work authorization: I hold a Dutch orientation year permit, valid until 2027-08.")
SPONSOR = cid("situation", "situation", "Work authorization: After it ends, I need an IND-recognised sponsor.")
TEAMS = cid("situation", "situation", "Motivation: I like small product teams.")


def write_toolbox(root, situation=SITUATION):
    for name, content in FILES.items() | {"situation.md": situation}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content)
    return load_toolbox(root)


@pytest.fixture
def ctx(tmp_path):
    toolbox = write_toolbox(tmp_path)
    assert toolbox.issues == []
    return answer_context(JobSpec.from_parsed(ParsedJob.model_validate(JOB)), JD, toolbox)


def scripted(answers, repairs=None, unsupported=()):
    """Writer returns `answers`, the verifier fails the IDs in `unsupported` (first check only), repair returns `repairs`."""
    checks = []

    def respond(request):
        if request.system == prompts.load("answer"):
            return {"answers": answers}
        if request.system == prompts.load("verify"):
            checks.append(request.prompt)
            ids = re.findall(r"^### (\S+) \(", request.prompt, re.M)
            bad = unsupported if len(checks) == 1 else ()
            return {"verdicts": [{"id": i, "status": "unsupported" if i in bad else "supported", "reason": "x"} for i in ids]}
        if request.system == prompts.load("repair"):
            return {"items": repairs or []}
        raise AssertionError(request.system[:60])

    return FakeBackend(respond)


def test_situation_claims_stay_out_of_the_cv(tmp_path):
    toolbox = write_toolbox(tmp_path)
    assert not any(c.source == "situation" for c in build_claims(toolbox))
    assert [c.id for c in situation_claims(toolbox)] == [PERMIT, SPONSOR, TEAMS]  # private notes aren't claims
    draft = write_toolbox(tmp_path, SITUATION.replace("type: situation", "type: situation\nstatus: draft"))
    assert situation_claims(draft) == [] and len(situation_claims(draft, include_drafts=True)) == 3


def test_toolbox_check_points_at_a_missing_situation(tmp_path):
    toolbox = write_toolbox(tmp_path)
    (tmp_path / "situation.md").unlink()
    issues = check_toolbox(load_toolbox(tmp_path))
    assert any(i.file == "situation" and i.severity == "info" for i in issues)
    assert not any(i.file == "situation" for i in check_toolbox(toolbox))


def test_answers_cite_situation_and_list_what_is_missing(ctx):
    backend = scripted(
        [
            {"id": "q1", "text": "I hold a Dutch orientation year permit until 2027-08; after that I need a sponsor.", "sources": [PERMIT, SPONSOR]},
            {"id": "q2", "text": "", "sources": [], "missing": ["notice period"]},
        ]
    )
    questions = [Question(text="What is your visa situation?", limit=200, unit="chars"), Question(text="What is your notice period?")]
    visa, notice = answer_questions(backend, ctx, questions, model="m", verifier_model="v")
    assert (visa.status, visa.sources, visa.issues) == ("ok", [PERMIT, SPONSOR], [])
    assert visa.cited[0].startswith("Work authorization: I hold")
    assert (notice.status, notice.text, notice.missing) == ("dropped", "", ["notice period"])

    prompt = backend.calls[0].prompt
    assert f"[{PERMIT}]" in prompt and f"[{LATENCY}]" in prompt and "never write it): Keep visa answers short." in prompt
    assert "q1: What is your visa situation? (at most 200 characters)" in prompt and "(at most 150 words)" in prompt
    assert "Job description" in backend.calls[1].prompt  # company facts are checked against it
    assert len(backend.calls) == 2  # nothing failed, so no repair


def test_unbacked_or_long_answers_are_repaired_or_dropped(ctx):
    backend = scripted(
        [
            {"id": "q1", "text": "I can work here until 31 August 2027.", "sources": [PERMIT]},
            {"id": "q2", "text": "Small teams. " * 20, "sources": [TEAMS]},
            {"id": "q3", "text": "I have led a team of 12.", "sources": []},
        ],
        repairs=[
            {"id": "q1", "text": "My orientation year permit is valid until 2027-08.", "sources": [PERMIT]},
            {"id": "q2", "text": "I like small product teams, " * 4, "sources": [TEAMS]},
            {"id": "q3", "text": "", "sources": []},
        ],
    )
    questions = [Question(text="Visa?"), Question(text="Why us?", limit=10), Question(text="Leadership?")]
    visa, why, lead = answer_questions(backend, ctx, questions, model="m", verifier_model="v")
    assert visa.status == "repaired" and "31" in visa.issues[0] and visa.text.endswith("2027-08.")
    assert why.status == "repaired" and why.text.startswith("I like")  # backed, but still over: kept with a note
    assert why.issues[-1].startswith("too long: 20 words")
    assert lead.status == "dropped" and lead.text == "" and "repair dropped it" in lead.issues
    repair_prompt = next(c.prompt for c in backend.calls if c.system == prompts.load("repair"))
    assert "too long: 40 words, the limit is 10" in repair_prompt


def test_asking_again_replaces_the_answer(ctx, tmp_path):
    backend = scripted([{"id": "q1", "text": "I like small product teams.", "sources": [TEAMS]}])
    first = answer_questions(backend, ctx, [Question(text="Why us?")], model="m", verifier_model="v")
    other = first[0].model_copy(update={"question": "Why this role?"})
    save_answers(tmp_path, first + [other], title="Backend Engineer at Initech")
    again = first[0].model_copy(update={"question": "why  US?", "text": "New answer."})
    save_answers(tmp_path, [again], title="Backend Engineer at Initech")
    assert [a.question for a in load_answers(tmp_path)] == ["Why this role?", "why  US?"]
    md = (tmp_path / "answers.md").read_text()
    assert "## why  US?\n\nNew answer." in md and f"`{TEAMS}` Motivation: I like small product teams." in md


# --- tracker, CLI and UI -------------------------------------------------------------


@pytest.fixture
def job_folder(tmp_path):
    write_toolbox(tmp_path / "toolbox")
    folder = tmp_path / "applications" / "a"
    write_jd(folder, JD_TEXT.text, "jd.md")
    write_json(folder / "job.json", TRACKED_JOB)
    Tracker.from_config(Config(root=tmp_path)).record_apply(TRACKED_JOB, JD_TEXT, folder, GATE, apply_output(folder), Config(root=tmp_path))
    return folder


ONE_ANSWER = [{"id": "q1", "text": "I like small product teams.", "sources": [TEAMS]}]


def test_cli_answer_saves_and_marking_applied_freezes_it(job_folder, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_backend", lambda config, cache=True: scripted(ONE_ANSWER))
    result = CliRunner().invoke(cli.app, ["answer", "1", "Why Initech?", "--max-chars", "300"])
    assert result.exit_code == 0, result.output
    assert "I like small product teams." in result.output and "27/300 chars" in result.output
    [saved] = load_answers(job_folder)
    assert (saved.question, saved.limit, saved.unit) == ("Why Initech?", 300, "chars")

    _, docs = Tracker.from_config(Config(root=tmp_path)).mark_applied(1)
    assert [d.kind for d in docs] == ["cv", "letter", "answers"]
    assert (job_folder / "sent" / "answers.md").read_text() == (job_folder / "answers.md").read_text()

    both = CliRunner().invoke(cli.app, ["answer", "1", "Why?", "--max-words", "5", "--max-chars", "5"])
    assert both.exit_code == 2 and "not both" in both.output
    assert "No job with id 9" in CliRunner().invoke(cli.app, ["answer", "9", "Why?"]).output


def test_ui_writes_and_shows_answers(job_folder, tmp_path):
    config = Config(root=tmp_path)
    client = TestClient(create_app(config, backend=lambda: scripted(ONE_ANSWER)), base_url="http://127.0.0.1")
    blocks = {"question": ["Why Initech?", " ", ""], "limit": ["20", "5", ""], "unit": ["words", "chars", "words"]}
    page = client.post("/jobs/1/answers", data=blocks)
    assert "Answered 1 of 1 question(s)." in page.text
    assert "Why Initech?</div>" in page.text and ">I like small product teams.</textarea>" in page.text
    assert "5/20 words" in page.text and "Motivation: I like small product teams.</li>" in page.text
    assert page.text.count('name="question"') == 3
    empty = {"question": ["", ""], "limit": ["", ""], "unit": ["words", "words"]}
    assert "Write at least one question" in client.post("/jobs/1/answers", data=empty).text
    assert "positive whole number" in client.post("/jobs/1/answers", data={"question": "Q?", "limit": "0", "unit": "words"}).text

    client.post("/jobs/1/status", data={"status": "applied"})
    page = client.get("/jobs/1")
    assert "Answers frozen in <code>sent/</code>" in page.text and 'href="/files/applications/a/sent/answers.md"' in page.text
    assert page.text.count('class="pdf"') == 2  # the answers aren't shown as a PDF

    readonly = TestClient(create_app(config), base_url="http://127.0.0.1").get("/jobs/1")
    assert "Write answers" not in readonly.text and "I like small product teams." in readonly.text


def test_form_blocks_take_their_own_limits():
    blocks = _questions(["Why us?", "", "Visa?"], ["", "9", "200"], ["words", "chars", "chars"])
    assert [(q.text, q.limit, q.unit) for q in blocks] == [("Why us?", 150, "words"), ("Visa?", 200, "chars")]
    assert _questions(["Visa?"], [""], ["chars"])[0].limit == 1000
    for limit, unit in (("-3", "words"), ("ten", "words"), ("5", "lines")):
        with pytest.raises(ValueError):
            _questions(["Q?"], [limit], [unit])


def test_new_application_answers_its_questions_after_writing(tmp_path):
    from test_evals import responder

    write_toolbox(tmp_path / "toolbox")

    def respond(request):
        if request.system == prompts.load("answer"):
            return {"answers": ONE_ANSWER}
        if "(answer" in request.prompt and request.system == prompts.load("verify"):
            return {"verdicts": [{"id": "q1", "status": "supported", "reason": "ok"}]}
        return responder(request)

    backend = FakeBackend(respond)
    client = TestClient(create_app(Config(root=tmp_path), backend=lambda: backend), base_url="http://127.0.0.1")
    blocks = {"question": ["Why Initech?", "", ""], "limit": ["600", "", ""], "unit": ["chars", "words", "words"]}
    client.post("/new", data={"jd": JD * 5, **blocks})
    runner = client.app.state.runner
    runner.wait()
    assert "1 application question will be answered after writing." in client.get("/runs/1").text
    assert not any(c.system == prompts.load("answer") for c in backend.calls)  # nothing answered before writing

    client.post("/runs/1/write")
    runner.wait()
    assert runner.get(1).steps[-1] == "Answered 1 of 1 question(s)."
    page = client.get("/runs/1")
    assert "Your answers are under Application questions." in page.text
    assert ">I like small product teams.</textarea>" in page.text and "27/600 characters" in page.text

    assert "positive whole number" in client.post("/new", data={"jd": JD * 5, "question": "Q?", "limit": "x", "unit": "words"}).text
