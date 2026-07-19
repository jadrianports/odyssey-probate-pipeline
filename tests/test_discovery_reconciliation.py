"""QUEUE-11 reported-vs-collected reconciliation tests (03-06-PLAN.md Task 2).

`reconcile` persists `jobs.reported_count`/`degraded` at detection time
(never merely logs a mismatch -- threat T-03-02), redefining "reported vs.
collected" operationally per RESEARCH.md Open Question 1 (there is no
portal-reported total to compare against): `reported_count` = rows rendered
across every completed discovery chunk; `collected_count` = rows that
actually survived Postgres seeding.

Per this plan's own must_haves, a *full reseed* (every rendered row already
existed under this job_id, so `ON CONFLICT DO NOTHING` inserted 0 new rows)
is deliberately excluded from the mismatch check -- it is the deterministic
signature of an idempotent re-run (an overlapping trailing window re-scan,
or a redelivered/reclaimed discovery message), not row-extraction or
seeding loss. Only a *partial* shortfall trips `degraded`.

Count edges are driven directly against `reconcile` (`Prefer driving
reconcile directly for the count edges` per the plan's action text); the
`PaginationLoopError` edge is driven through `run_discovery` with a small
stubbed `source_builder`, since that is the actual call site the plan wires
the catch into.

No Redis needed -- `requires_postgres` only.
"""

from __future__ import annotations

import pytest

from src.queue.consumer import DiscoveryResult, reconcile, run_discovery
from src.sources.odyssey.pager import PaginationLoopError

pytestmark = pytest.mark.requires_postgres


def _seed_job(db, *, date_from="2026-01-01", date_to="2026-01-31") -> int:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to) VALUES (%s, %s, %s) RETURNING id",
            ("odyssey", date_from, date_to),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _job_row(db, job_id):
    with db.cursor() as cur:
        cur.execute(
            "SELECT status, reported_count, degraded FROM jobs WHERE id = %s", (job_id,)
        )
        return cur.fetchone()


# -- boundary -----------------------------------------------------------


def test_reconcile_equal_counts_leaves_degraded_false(db, pg_pool):
    job_id = _seed_job(db)

    reconcile(pg_pool, job_id, DiscoveryResult(reported_count=5, collected_count=5))

    status, reported_count, degraded = _job_row(db, job_id)
    assert reported_count == 5
    assert degraded is False


def test_reconcile_difference_of_one_sets_degraded_true_and_persists_reported_count(db, pg_pool):
    job_id = _seed_job(db)

    reconcile(pg_pool, job_id, DiscoveryResult(reported_count=5, collected_count=4))

    status, reported_count, degraded = _job_row(db, job_id)
    assert reported_count == 5
    assert degraded is True


# -- empty ----------------------------------------------------------------


def test_reconcile_zero_reported_zero_collected_is_not_degraded(db, pg_pool):
    job_id = _seed_job(db)

    reconcile(pg_pool, job_id, DiscoveryResult(reported_count=0, collected_count=0))

    status, reported_count, degraded = _job_row(db, job_id)
    assert reported_count == 0
    assert degraded is False


# -- adjacency: overlap re-scan / full reseed inserts 0 new rows ----------


def test_reconcile_full_reseed_zero_new_rows_does_not_set_degraded(db, pg_pool):
    """An overlapping trailing window re-scan (or a redelivered/reclaimed
    discovery message for the same job) that finds every rendered row
    already seeded is ON CONFLICT DO NOTHING's expected 0-new-rows outcome,
    not a mismatch -- it must not by itself flip degraded.
    """
    job_id = _seed_job(db)

    reconcile(pg_pool, job_id, DiscoveryResult(reported_count=5, collected_count=0))

    status, reported_count, degraded = _job_row(db, job_id)
    assert reported_count == 5
    assert degraded is False


# -- precision: PaginationLoopError sets degraded even at 0 reported/0 collected --


class _PaginationLoopSource:
    """Minimal OdysseySource stand-in whose collect_all_pages always raises
    PaginationLoopError -- an unsplittable single day still over the
    portal's 200-row display cap (RESEARCH.md Open Question 1).
    """

    def collect_all_pages(self, date_from: str, date_to: str) -> list[str]:
        raise PaginationLoopError(
            f"cannot narrow further: {date_from} alone exceeds the display cap"
        )


def _pagination_loop_source_builder(*, throttle=None, transport=None):
    del throttle, transport
    return _PaginationLoopSource()


def test_run_discovery_pagination_loop_error_sets_degraded_even_at_zero_zero(db, pg_pool):
    job_id = _seed_job(db, date_from="2026-02-01", date_to="2026-02-01")
    fields = {
        "job_id": str(job_id),
        "source": "odyssey",
        "date_from": "2026-02-01",
        "date_to": "2026-02-01",
        "overlap_days": "0",
    }

    result = run_discovery(
        None, pg_pool, fields, source_builder=_pagination_loop_source_builder
    )

    # The chunk contributed 0 to reported_count -- a 0/0 no-mismatch reading
    # would otherwise mask this exact gap (RESEARCH.md Open Question 1).
    assert result.reported_count == 0
    assert result.collected_count == 0

    status, reported_count, degraded = _job_row(db, job_id)
    assert status == "degraded"
    assert degraded is True

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM work_items WHERE job_id = %s", (job_id,))
        assert cur.fetchone()[0] == 0
