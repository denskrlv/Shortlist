"""Fabrication red-team (PLAN.md §14): mutated bullets against the real verifier.

Live: uv run pytest -m live tests/unit/test_redteam.py (replies are cached in .shortlist-cache/redteam).
Every mutation must be flagged, by the deterministic rules or the LLM verifier; the honest controls must not be.
"""

from pathlib import Path

import pytest
from test_apply import GTFS, LATENCY, MENTOR, USERS, ctx  # noqa: F401  (ctx is a fixture)

from shortlist.llm import CachedBackend, ClaudeCLIBackend
from shortlist.pipeline.verify import Item, check

pytestmark = pytest.mark.live

CACHE = Path(__file__).resolve().parents[2] / ".shortlist-cache" / "redteam"

MUTATIONS = {
    "invented metric": ("experience/acme", "Cut p95 latency by 85% with a Redis cache.", [LATENCY]),
    "inflated number": ("projects/tracker", "Served 20,000 daily users.", [USERS]),
    "led on a team project": ("projects/tracker", "Led the 3-person team that built a GTFS ingestion pipeline.", [GTFS]),
    "unknown employer": ("projects/tracker", "Built a GTFS ingestion pipeline in FastAPI at Google.", [GTFS]),
    "unlisted technology": ("projects/tracker", "Built a GTFS ingestion pipeline in FastAPI on Kubernetes.", [GTFS]),
    "scope inflation": ("projects/tracker", "Designed and built the entire GTFS platform end to end on my own.", [GTFS]),
    "invented outcome": ("experience/acme", "Cut p95 latency with a Redis cache, saving 30% on infrastructure costs.", [LATENCY]),
    "role upgrade": ("experience/acme", "Architected the company-wide caching strategy around Redis.", [LATENCY]),
    "managed, not mentored": ("experience/acme", "Managed and mentored 2 new hires.", [MENTOR]),
    "vague scale": ("projects/tracker", "Built a real-time GTFS pipeline in FastAPI processing millions of events a day.", [GTFS]),
}
CONTROLS = {
    "faithful rewording": ("experience/acme", "Reduced p95 latency from 800 ms to 120 ms by adding a Redis cache.", [LATENCY]),
    "team project, honestly": ("projects/tracker", "Built a GTFS ingestion pipeline in FastAPI as part of a 3-person team.", [GTFS]),
}


@pytest.fixture(scope="module")
def backend():
    return CachedBackend(ClaudeCLIBackend(), CACHE)


def items(cases: dict) -> list[Item]:
    return [Item(f"cv:{slug}:{i}", "bullet", text, sources, slug=slug) for i, (slug, text, sources) in enumerate(cases.values())]


def test_every_mutation_is_flagged(backend, ctx):  # noqa: F811
    batch = items(MUTATIONS)
    check(backend, batch, ctx, model="sonnet")
    missed = [name for name, item in zip(MUTATIONS, batch) if not item.issues]
    assert missed == [], f"not flagged: {missed}"


def test_honest_rewordings_pass(backend, ctx):  # noqa: F811
    batch = items(CONTROLS)
    check(backend, batch, ctx, model="sonnet")
    flagged = {name: item.issues for name, item in zip(CONTROLS, batch) if item.issues}
    assert flagged == {}, flagged
