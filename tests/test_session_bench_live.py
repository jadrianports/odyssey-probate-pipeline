"""VPN-gated live-portal session-topology benchmark (Plan 03-10 Task 2,
QUEUE-05, ROADMAP Success Criterion #4 -- supplementary only).

Requires US/VPN egress to `odyssey.mctx.org`, plus a running Redis and
Postgres. NEVER part of this project's standard automated verification --
excluded by the `live` marker (`pytest -m "not live"`, this repo's own
convention, see `pyproject.toml`'s `markers` block) at the same time as
being excluded by default (`--live` is `store_true`, default `False`) at
the CLI/library level. Both gates are independently tested, network-free,
in `tests/test_session_bench.py`; this file is the thing those gates guard.

**SC#4 does not depend on this file running.** `03-09-SUMMARY.md`'s modeled
artifact closes ROADMAP Success Criterion #4 on its own -- this file exists
so an operator WITH VPN access can, later, optionally reproduce the same
independent-vs-shared session-topology mechanism against the real portal as
supplementary evidence. No number produced here is asserted against a
threshold (`result.passed` is always `None` by construction, see
`LIVE_PASS_CRITERION`) -- the portal is an uncontrolled third party, and a
fixed floor against it would be either meaningless or flaky.

An operator runs this file directly with:

    python -m pytest tests/test_session_bench_live.py -m live -q

(equivalently `pytest -m live` picks it up alongside any other
`live`-marked test in the suite). Do NOT retry a failed/partial run to
obtain a better number -- `run_session_benchmark`'s own abort guard
(`_check_live_abort`) already refuses to publish a ratio from an aborted
run; a repeat attempt is a deliberate operator decision, never automatic.
"""

from __future__ import annotations

import pytest

from src.bench.caseids import load_benchmark_caseids
from src.bench.session_bench import (
    DEFAULT_LIVE_DEADLINE_S,
    DEFAULT_LIVE_ITEMS,
    DEFAULT_LIVE_RUNS,
    DEFAULT_WORKERS,
    LIVE_TARGET,
    build_live_throttle,
    run_session_benchmark,
)

pytestmark = [pytest.mark.live, pytest.mark.requires_postgres, pytest.mark.requires_redis]


def test_live_session_benchmark_completes_both_arms_with_equal_work(pg_pool, redis_client):
    """The full live A/B: independent-vs-shared session topology against
    the real `odyssey.mctx.org` portal, driving `run_session_benchmark`'s
    live branch through the SAME `run_pool`/`source_builder` seam the
    modeled arms use (03-09). Both arms complete the identical, full pinned
    CaseID count with zero failed items on every measured pass, and a
    speedup ratio (`shared_median_s / independent_median_s`) is produced --
    but, per this plan's own prohibition, that ratio is NOT compared
    against any threshold: the live portal is an uncontrolled third party,
    so `result.passed` is always `None` here by construction.
    """
    case_ids = load_benchmark_caseids()[:DEFAULT_LIVE_ITEMS]
    throttle = build_live_throttle(redis_client)

    result = run_session_benchmark(
        pg_pool,
        workers=DEFAULT_WORKERS,
        runs=DEFAULT_LIVE_RUNS,
        case_ids=case_ids,
        live=True,
        throttle=throttle,
        deadline_s=DEFAULT_LIVE_DEADLINE_S,
    )

    assert result.target == LIVE_TARGET
    assert result.passed is None
    assert result.delay_s is None
    assert result.request_budget is not None

    independent = next(a for a in result.arms if a.arm == "independent")
    shared = next(a for a in result.arms if a.arm == "shared")
    assert independent.item_count == shared.item_count == len(case_ids)
    assert all(count == len(case_ids) for count in independent.items_completed)
    assert all(count == len(case_ids) for count in shared.items_completed)

    # A ratio was produced -- its VALUE is deliberately never asserted
    # against a threshold. Recording only that it exists and is positive.
    assert result.speedup > 0
