"""Judge calibration (PLAN.md §14), against the real model. Run with `pytest -m live tests/test_calibration.py`.

Three fictional CVs of known quality are rendered to PDF and judged against the
same job. Expected: weak ≤ 4, generic 5–6.5, strong ≥ 7.5, in that order, and
repeated judging of one CV spreads by ≤ 0.7.
"""

from pathlib import Path

import pytest
import yaml

from shortlist.config import JudgeConfig, ModelsConfig
from shortlist.job.parse import parse_job
from shortlist.llm import CachedBackend, ClaudeCLIBackend
from shortlist.pipeline.judge import judge
from shortlist.render.cv import render_cv

pytestmark = pytest.mark.live
HERE = Path(__file__).parent / "calibration"
EXPECTED = {"weak": (0.0, 4.0), "generic": (5.0, 6.5), "strong": (7.5, 10.0)}
MODELS = ModelsConfig()


@pytest.fixture(scope="module")
def backend(tmp_path_factory):
    # Cache per test session only: calibration must hit the real model each run.
    return CachedBackend(ClaudeCLIBackend(), tmp_path_factory.mktemp("cache"))


@pytest.fixture(scope="module")
def job(backend):
    return parse_job(backend, (HERE / "jd.md").read_text(), model=MODELS.parser)


@pytest.fixture(scope="module")
def cv_texts(tmp_path_factory):
    out = tmp_path_factory.mktemp("cvs")
    texts = {}
    for name in EXPECTED:
        rendered = render_cv(yaml.safe_load((HERE / f"{name}.yaml").read_text()), out / name)
        assert rendered.pages == 1
        texts[name] = rendered.text
    return texts


def test_judge_ranks_cvs_into_expected_bands(backend, job, cv_texts):
    jd = (HERE / "jd.md").read_text()
    totals = {}
    for name, text in cv_texts.items():
        judgement = judge(backend, job, jd, text, model=MODELS.judge, config=JudgeConfig())
        totals[name] = judgement.total
        print(f"{name}: {judgement.total} (cv {judgement.score.cv}, notes {judgement.score.notes}, verdict {judgement.reply.verdict})")
    for name, (low, high) in EXPECTED.items():
        assert low <= totals[name] <= high, f"{name} scored {totals[name]}, expected {low}–{high}: {totals}"
    assert totals["weak"] < totals["generic"] < totals["strong"]


def test_judge_is_repeatable(backend, job, cv_texts):
    jd = (HERE / "jd.md").read_text()
    judgement = judge(backend, job, jd, cv_texts["generic"], model=MODELS.judge, config=JudgeConfig(samples=3))
    print(f"generic samples: {judgement.sample_totals}")
    assert judgement.spread <= 0.7, judgement.sample_totals
