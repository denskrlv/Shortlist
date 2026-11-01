eval:
	uv run shortlist eval evals

test:
	uv run pytest

calibrate:
	uv run pytest -m live tests/test_calibration.py

.PHONY: eval test calibrate
