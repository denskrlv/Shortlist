"""Turn the judge's per-criterion scores into one number (PLAN.md §7).

The judge never produces a total: weights, caps and penalties live here, so a
lenient narrative can't talk its way past a missing must-have.
"""

from __future__ import annotations

import pydantic

CV_WEIGHTS = {
    "must_have_coverage": 30,
    "relevance": 20,
    "impact": 15,
    "keywords": 10,
    "seniority": 10,
    "clarity": 5,
    "overall": 10,
}
LETTER_WEIGHTS = {"specificity": 30, "evidence": 30, "tone": 15, "concision": 15, "no_cliches": 10}
STUFFING_PENALTY = {"none": 0.0, "mild": 0.5, "moderate": 1.0, "heavy": 2.0}
# (missing must-haves at least, cap on the total)
CAPS = ((2, 4.0), (1, 6.0))


class Score(pydantic.BaseModel):
    cv: float
    letter: float | None
    letter_weight: float
    penalty: float
    cap: float | None  # None when no cap applied
    missing_must_haves: int
    total: float
    notes: list[str] = []


def weighted(scores: dict[str, float], weights: dict[str, int]) -> float:
    return sum(weights[name] * scores[name] for name in weights) / sum(weights.values())


def combine(
    cv_scores: dict[str, float],
    letter_scores: dict[str, float] | None,
    *,
    letter_weight: float,
    missing_must_haves: int,
    stuffing: str,
) -> Score:
    cv = weighted(cv_scores, CV_WEIGHTS)
    letter = weighted(letter_scores, LETTER_WEIGHTS) if letter_scores else None
    lw = letter_weight if letter is not None else 0.0
    total = (1 - lw) * cv + lw * (letter or 0.0)
    notes = []

    penalty = STUFFING_PENALTY[stuffing]
    if penalty:
        notes.append(f"−{penalty:g} for {stuffing} keyword stuffing")
    total -= penalty

    cap = next((limit for count, limit in CAPS if missing_must_haves >= count), None)
    if cap is not None and total > cap:
        notes.append(f"capped at {cap:g}: {missing_must_haves} must-have(s) missing")
    else:
        cap = None
    if cap is not None:
        total = cap
    return Score(
        cv=round(cv, 2),
        letter=round(letter, 2) if letter is not None else None,
        letter_weight=lw,
        penalty=penalty,
        cap=cap,
        missing_must_haves=missing_must_haves,
        total=round(min(10.0, max(0.0, total)), 2),
        notes=notes,
    )
