"""Checks against the real `claude` CLI. Run with: uv run pytest -m live"""

import pytest

from shortlist import doctor
from shortlist.llm import ClaudeCLIBackend

pytestmark = pytest.mark.live


def test_structured_output_round_trip():
    assert doctor.check_structured_output(ClaudeCLIBackend(), "sonnet").ok


def test_judge_call_has_no_project_context():
    check = doctor.check_isolation(ClaudeCLIBackend(), "sonnet")
    assert check.ok, check.detail
