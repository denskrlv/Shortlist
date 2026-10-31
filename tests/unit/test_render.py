import copy

import pytest

from shortlist.doctor import SAMPLE_CV
from shortlist.render.cv import RenderError, render_cv


def test_sample_cv_renders_to_one_page_with_extractable_text(tmp_path):
    rendered = render_cv(SAMPLE_CV, tmp_path)
    assert rendered.pdf.exists()
    assert rendered.pages == 1
    assert "Sample Person" in rendered.text
    assert "Reduced p95 API latency" in rendered.text
    assert "Last updated" not in rendered.text  # top note disabled
    assert (tmp_path / "cv.yaml").exists()


def test_long_cv_overflows_the_page_limit(tmp_path):
    cv = copy.deepcopy(SAMPLE_CV)
    cv["sections"]["experience"][0]["highlights"] = [f"Achievement number {i} with some detail." for i in range(80)]
    assert render_cv(cv, tmp_path).pages > 1


def test_invalid_cv_raises_render_error(tmp_path):
    cv = copy.deepcopy(SAMPLE_CV)
    cv["sections"]["experience"][0]["start_date"] = "not a date"
    with pytest.raises(RenderError, match="Invalid CV data"):
        render_cv(cv, tmp_path)
