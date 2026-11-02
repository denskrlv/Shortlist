"""Stop conditions, best-iteration choice and the recommendation (PLAN.md §8).

Pure functions over judgements, so the loop's decisions are tested without any
LLM. The generator only ever gets `feedback()`: concrete fixes, never scores.
"""

from __future__ import annotations

from typing import Literal

from shortlist.ats.stuffing import StuffingReport
from shortlist.config import LoopConfig

from .judge import Judgement
from .verify import VerifyReport

StopReason = Literal["PASS", "HOPELESS", "NO_FIXABLE", "PLATEAU", "MAX_ITERATIONS"]
Recommendation = Literal["GO", "STRETCH", "NO-GO"]

STOP_EXPLAINED: dict[StopReason, str] = {
    "PASS": "the score reached the threshold and the judge would advance it",
    "HOPELESS": "the score is too far below the threshold for rewording to close the gap",
    "NO_FIXABLE": "the judge found nothing left that rewording could fix",
    "PLATEAU": "the last rewrite didn't improve the best score enough",
    "MAX_ITERATIONS": "the iteration limit was reached",
}


def passes(judgement: Judgement, config: LoopConfig) -> bool:
    return judgement.total >= config.threshold and judgement.reply.verdict == "advance"


def stop_reason(judgements: list[Judgement], config: LoopConfig) -> StopReason | None:
    """Why to stop after the latest judgement, or None to rewrite once more."""
    current = judgements[-1]
    if passes(current, config):
        return "PASS"
    if current.total < config.threshold - config.hopeless_margin:
        return "HOPELESS"  # revisions add about half a point at best; past runs never closed a gap this size
    if not current.fixable:
        return "NO_FIXABLE"
    if len(judgements) >= 2 and current.total - max(j.total for j in judgements[:-1]) < config.plateau_delta:
        return "PLATEAU"
    if len(judgements) >= config.max_iterations:
        return "MAX_ITERATIONS"
    return None


def best_index(judgements: list[Judgement], config: LoopConfig) -> int:
    """The iteration to output: a passing one first, then the highest total, then the earliest."""
    return max(range(len(judgements)), key=lambda i: (passes(judgements[i], config), judgements[i].total, -i))


def recommend(judgement: Judgement, config: LoopConfig) -> Recommendation:
    if passes(judgement, config):
        return "GO"
    if judgement.total >= config.threshold - config.stretch_margin and judgement.score.missing_must_haves == 0:
        return "STRETCH"
    return "NO-GO"


def feedback(judgement: Judgement, report: VerifyReport, stuffing: StuffingReport, *, max_repeats: int) -> list[str]:
    """Fixes for the next rewrite: the judge's fixable weaknesses plus the hard fixes from code.

    Real gaps stay out: no rewording can fix them, and asking would invite invention.
    """
    fixes = [w.fix or w.issue for w in judgement.fixable]
    fixes += [f'Don\'t write "{i.original}" again: {"; ".join(i.issues)}' for i in report.items if i.status == "dropped"]
    return fixes + stuffing.fixes(max_repeats)
