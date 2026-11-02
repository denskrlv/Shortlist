import pytest

from shortlist.ats.keywords import ats_metrics, count_term, job_terms
from shortlist.ats.stuffing import detect
from shortlist.config import LoopConfig
from shortlist.job.parse import JobSpec, ParsedJob
from shortlist.pipeline.generate import CVContent
from shortlist.pipeline.judge import Judgement, JudgeReply
from shortlist.pipeline.loop import best_index, feedback, recommend, stop_reason
from shortlist.pipeline.scoring import CV_WEIGHTS, Score
from shortlist.pipeline.verify import ItemResult, VerifyReport

CONFIG = LoopConfig(threshold=7.5, max_iterations=4, plateau_delta=0.3, stretch_margin=1.0)

JOB = JobSpec.from_parsed(
    ParsedJob.model_validate(
        {
            "title": "Senior Backend Engineer",
            "company": "Initech",
            "location": "Amsterdam",
            "remote": "hybrid",
            "seniority": "senior",
            "employment_type": "full-time",
            "must_haves": [{"text": "Python", "keywords": ["Python"]}, {"text": "Caching", "keywords": ["Redis"]}],
            "nice_to_haves": [{"text": "Kafka", "keywords": ["Kafka"]}],
            "responsibilities": [],
            "keywords": ["Python", "Redis", "Kafka", "C++", "API", "Docker"],
            "stack": ["python", "FastAPI"],
            "tone": "",
            "logistics": [],
            "red_flags": [],
            "language": "en",
        }
    )
)


def judgement(total: float, verdict: str = "reject", *, fixable: int = 1, real: int = 0, missing: int = 0) -> Judgement:
    criterion = {"evidence": "e", "score": total}
    weaknesses = [{"issue": f"issue {i}", "kind": "fixable", "fix": f"fix {i}"} for i in range(fixable)]
    weaknesses += [{"issue": f"gap {i}", "kind": "real_gap", "fix": ""} for i in range(real)]
    reply = JudgeReply.model_validate(
        {
            "must_haves": [],
            "cv": {name: criterion for name in CV_WEIGHTS},
            "letter": None,
            "stuffing_evidence": "",
            "stuffing": "none",
            "strengths": [],
            "weaknesses": weaknesses,
            "verdict": verdict,
        }
    )
    score = Score(cv=total, letter=None, letter_weight=0, penalty=0, cap=None, missing_must_haves=missing, total=total)
    return Judgement(reply=reply, score=score, sample_totals=[total])


# --- stop conditions -------------------------------------------------------------


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ([judgement(7.6, "advance")], "PASS"),
        ([judgement(7.6, "reject")], None),  # the score alone isn't enough
        ([judgement(7.4, "advance")], None),
        ([judgement(6.0, fixable=0, real=2)], "NO_FIXABLE"),
        ([judgement(5.4)], "HOPELESS"),  # more than 2 below 7.5: not worth another rewrite
        ([judgement(5.5)], None),
        ([judgement(6.0), judgement(6.2)], "PLATEAU"),
        ([judgement(6.0), judgement(5.5)], "PLATEAU"),
        ([judgement(6.0), judgement(6.5)], None),
        ([judgement(5.0), judgement(6.0), judgement(6.5), judgement(7.0)], "MAX_ITERATIONS"),
        ([judgement(6.0), judgement(7.0, "advance", fixable=0)], "NO_FIXABLE"),
    ],
)
def test_stop_reason(history, expected):
    assert stop_reason(history, CONFIG) == expected


def test_max_iterations_one_stops_after_the_first():
    assert stop_reason([judgement(6.0)], CONFIG.model_copy(update={"max_iterations": 1})) == "MAX_ITERATIONS"


def test_best_iteration_is_not_the_last():
    assert best_index([judgement(6.0), judgement(6.8), judgement(6.5)], CONFIG) == 1
    assert best_index([judgement(7.8, "reject"), judgement(7.6, "advance")], CONFIG) == 1  # passing wins
    assert best_index([judgement(6.0), judgement(6.0)], CONFIG) == 0  # ties → the earliest


@pytest.mark.parametrize(
    ("j", "expected"),
    [
        (judgement(7.5, "advance"), "GO"),
        (judgement(7.9, "reject"), "STRETCH"),
        (judgement(6.6), "STRETCH"),
        (judgement(6.6, missing=1), "NO-GO"),
        (judgement(6.4), "NO-GO"),
    ],
)
def test_recommendation(j, expected):
    assert recommend(j, CONFIG) == expected


def cv(*bullets: str, headline: str = "Backend engineer", skills: list[str] | None = None) -> CVContent:
    return CVContent.model_validate(
        {
            "headline": headline,
            "summary": None,
            "entries": [{"slug": "experience/acme", "bullets": [{"text": b, "sources": []} for b in bullets]}],
            "skills": [{"label": "Tools", "items": skills or []}],
        }
    )


def test_feedback_has_fixes_but_no_scores_or_real_gaps():
    j = judgement(6.4, fixable=2, real=1)
    report = VerifyReport(
        items=[ItemResult(id="b", kind="bullet", original="Cut costs by 90%.", final=None, sources=[], status="dropped", issues=["number(s) 90 not in the cited claims"])]
    )
    stuffing = detect(cv("Python " * 4), JOB, gaps=[], max_repeats=3, skills_max=18)
    fixes = feedback(j, report, stuffing, max_repeats=3)
    assert fixes[:2] == ["fix 0", "fix 1"]
    assert 'Don\'t write "Cut costs by 90%." again' in fixes[2]
    assert 'Mention "Python" at most 3 times' in fixes[3]
    assert not any("gap" in f or "6.4" in f for f in fixes)


# --- stuffing detector -----------------------------------------------------------


def test_term_matching():
    assert count_term("C++ and c++17, not C#", "C++") == 1
    assert count_term("Built APIs and an API gateway", "API") == 2
    assert count_term("Pythonic code", "Python") == 0
    assert job_terms(JOB) == ["Python", "Redis", "Kafka", "C++", "API", "Docker", "FastAPI"]  # deduplicated


def test_clean_cv_passes():
    report = detect(
        cv("Cut p95 latency from 800 ms to 120 ms with a Redis cache.", "Built a Python ingestion service.", skills=["Python", "Redis"]),
        JOB,
        gaps=["Kafka"],
        max_repeats=3,
        skills_max=18,
    )
    assert report.ok and report.level == "none" and report.counts == {"Python": 1, "Redis": 1}


def test_repeats_count_prose_not_the_skills_list():
    content = cv("Python service.", "Python jobs.", "Python tests.", headline="Python engineer", skills=["Python"])
    report = detect(content, JOB, gaps=[], max_repeats=3, skills_max=18)
    assert report.over_repeated == {"Python": 4} and report.level == "mild"
    assert detect(cv("Python service.", "Python jobs.", skills=["Python"]), JOB, gaps=[], max_repeats=3, skills_max=18).ok


def test_keyword_lists_gap_terms_and_too_many_skills():
    content = cv("Python, Redis, Kafka, Docker, FastAPI and C++.", skills=["Kafka", "a", "b"])
    report = detect(content, JOB, gaps=["Kafka", "five years of distributed systems at scale"], max_repeats=3, skills_max=2)
    assert report.keyword_lists == ["Python, Redis, Kafka, Docker, FastAPI and C++."]
    assert report.gap_terms == ["Kafka"]  # long gap phrases aren't matched verbatim
    assert report.skills_over == 1
    assert report.level == "heavy"
    assert any("not a list of technologies" in f for f in report.fixes(3))


def test_ats_metrics():
    text = "Ada Example\nExperience\nBackend Engineer, Acme\nBuilt Python APIs with Redis.\nSkills\nPython, Docker"
    metrics = ats_metrics(JOB, text, name="Ada Example")
    assert metrics.readable and metrics.sections_present == ["Experience", "Skills"]
    assert metrics.keywords_found == ["Python", "Redis", "API", "Docker"] and "Kafka" in metrics.keywords_missing
    assert metrics.title_match == 1.0  # "senior" is ignored
    assert not ats_metrics(JOB, "", name="Ada Example").readable
