import pytest
from typer.testing import CliRunner

from shortlist import cli
from shortlist.config import JudgeConfig
from shortlist.job.parse import JobSpec, ParsedJob
from shortlist.llm import FakeBackend
from shortlist.pipeline.judge import judge, judge_prompt
from shortlist.pipeline.scoring import CV_WEIGHTS, LETTER_WEIGHTS, combine, weighted
from shortlist.render.cv import render_cv

JOB = JobSpec.from_parsed(
    ParsedJob.model_validate(
        {
            "title": "ML Engineer",
            "company": "Vistaro",
            "location": "Amsterdam",
            "remote": "hybrid",
            "seniority": "mid",
            "employment_type": "full-time",
            "must_haves": [{"text": "PyTorch", "keywords": ["PyTorch"]}, {"text": "Object detection", "keywords": ["YOLO"]}],
            "nice_to_haves": [],
            "responsibilities": [],
            "keywords": ["PyTorch"],
            "stack": [],
            "tone": "",
            "logistics": [],
            "red_flags": [],
            "language": "en",
        }
    )
)
JD = "Vistaro is hiring an ML Engineer. Must have PyTorch and object detection experience. " * 6


def cv_scores(value=6.0, **overrides):
    return {name: overrides.get(name, value) for name in CV_WEIGHTS}


def reply(cv=6.0, letter=None, statuses=("shown", "shown"), stuffing="none", **overrides):
    criterion = lambda s: {"evidence": "e", "score": s}  # noqa: E731
    return {
        "must_haves": [{"id": f"M{i}", "quote": "", "status": s} for i, s in enumerate(statuses, 1)],
        "cv": {name: criterion(s) for name, s in cv_scores(cv, **overrides).items()},
        "letter": {name: criterion(letter) for name in LETTER_WEIGHTS} if letter is not None else None,
        "stuffing_evidence": "",
        "stuffing": stuffing,
        "strengths": ["s"],
        "weaknesses": [
            {"issue": "No metrics", "kind": "fixable", "fix": "Add the latency numbers"},
            {"issue": "No Kubernetes", "kind": "real_gap", "fix": ""},
        ],
        "verdict": "reject",
    }


# --- scoring ---------------------------------------------------------------------


def test_weights_sum_to_100():
    assert sum(CV_WEIGHTS.values()) == 100 and sum(LETTER_WEIGHTS.values()) == 100


def test_weighted_score():
    assert weighted(cv_scores(5.0, must_have_coverage=10.0), CV_WEIGHTS) == pytest.approx(6.5)


def test_letter_blend_and_penalty():
    score = combine(cv_scores(8.0), {n: 4.0 for n in LETTER_WEIGHTS}, letter_weight=0.15, missing_must_haves=0, stuffing="mild")
    assert score.total == pytest.approx(0.85 * 8 + 0.15 * 4 - 0.5)
    assert score.notes == ["−0.5 for mild keyword stuffing"]


def test_letter_weight_ignored_without_a_letter():
    score = combine(cv_scores(7.0), None, letter_weight=0.15, missing_must_haves=0, stuffing="none")
    assert (score.total, score.letter, score.letter_weight) == (7.0, None, 0.0)


@pytest.mark.parametrize(("missing", "total", "cap"), [(0, 9.0, None), (1, 6.0, 6.0), (2, 4.0, 4.0), (3, 4.0, 4.0)])
def test_caps_for_missing_must_haves(missing, total, cap):
    score = combine(cv_scores(9.0), None, letter_weight=0.15, missing_must_haves=missing, stuffing="none")
    assert (score.total, score.cap) == (total, cap)


def test_cap_only_reported_when_it_bites():
    score = combine(cv_scores(3.0), None, letter_weight=0.15, missing_must_haves=2, stuffing="none")
    assert score.total == 3.0 and score.cap is None and score.notes == []


def test_total_never_below_zero():
    assert combine(cv_scores(1.0), None, letter_weight=0, missing_must_haves=0, stuffing="heavy").total == 0.0


# --- judge -----------------------------------------------------------------------


def test_judge_prompt_holds_only_the_jd_and_documents():
    prompt = judge_prompt(JOB, JD, "CV TEXT", None)
    assert "<cv>\nCV TEXT\n</cv>" in prompt and "M2: Object detection" in prompt
    assert "set `letter` to null" in prompt
    assert "#" not in prompt.split("</job_description>")[1]  # no claim IDs, nothing from the toolbox


def test_judge_scores_in_code_and_counts_unchecked_must_haves_as_missing():
    backend = FakeBackend([reply(cv=8.0, statuses=("shown",))])
    judgement = judge(backend, JOB, JD, "cv", model="sonnet", config=JudgeConfig())
    assert judgement.score.missing_must_haves == 1
    assert judgement.total == 6.0  # capped
    assert judgement.corrections == ["M2: not checked by the judge, counted as missing"]
    assert [w.issue for w in judgement.fixable] == ["No metrics"]
    assert [w.issue for w in judgement.real_gaps] == ["No Kubernetes"]
    assert "senior technical recruiter" in backend.calls[0].system


def test_letter_is_blended_when_given():
    judgement = judge(FakeBackend([reply(cv=8.0, letter=4.0)]), JOB, JD, "cv", "letter", model="m", config=JudgeConfig())
    assert judgement.total == pytest.approx(7.4)
    no_letter = judge(FakeBackend([reply(cv=8.0)]), JOB, JD, "cv", "letter", model="m", config=JudgeConfig())
    assert no_letter.total == 8.0 and "didn't score the cover letter" in no_letter.corrections[0]


def test_samples_keep_the_median_and_vary_the_request():
    backend = FakeBackend([reply(cv=5.0), reply(cv=7.0), reply(cv=6.0)])
    judgement = judge(backend, JOB, JD, "cv", model="m", config=JudgeConfig(samples=3))
    assert judgement.sample_totals == [5.0, 7.0, 6.0]
    assert judgement.total == 6.0 and judgement.spread == 2.0
    prompts = [c.prompt for c in backend.calls]
    assert len(set(prompts)) == 3 and "#2" in prompts[1]
    assert "Independent screening" not in prompts[0]  # sample 1 stays cache-compatible


# --- CLI -------------------------------------------------------------------------


def test_cli_judge_scores_any_pdf(tmp_path, monkeypatch):
    cv = render_cv(
        {"name": "Sam", "email": "sam@example.com", "sections": {"experience": [{"company": "A", "position": "ML", "start_date": "2022-01", "highlights": ["Trained PyTorch models."]}]}},
        tmp_path / "cv",
    )
    (tmp_path / "jd.md").write_text(JD)

    def responder(request):
        if "extract a structured specification" in request.system:
            return JOB.model_dump(exclude={"must_haves", "nice_to_haves"}) | {
                "must_haves": [{"text": r.text, "keywords": r.keywords} for r in JOB.must_haves],
                "nice_to_haves": [],
            }
        assert "Trained PyTorch models." in request.prompt  # the judge reads the extracted PDF text
        return reply(cv=7.0, statuses=("shown", "missing"))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_backend", lambda config, cache=True: FakeBackend(responder))
    result = CliRunner().invoke(cli.app, ["judge", str(cv.pdf), "jd.md"])
    assert result.exit_code == 0, result.output
    assert "Score 6.00" in result.output and "capped at 6" in result.output
    assert "real gap" in result.output and "No Kubernetes" in result.output
