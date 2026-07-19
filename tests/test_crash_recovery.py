"""Deterministic crash-recovery proof (QUEUE-10): kill a worker mid-run and
lose nothing, prove it in CI without a real `docker kill` or a real sleep.

Composes `claims.claim_next` + `reaper.reap_stale_claims` +
`claims.complete_item` (RESEARCH.md Crash Simulation Strategy, option 1):
claim an item (token A), abandon it (never call `complete_item`), force its
`lease_expires_at` into the past via a direct `UPDATE` (simulating "the
worker died right here", no real sleep), run the reaper, re-claim (token B),
then prove the dead worker's stale token A cannot double-complete the item
while the live worker's token B can -- exactly once, never lost, never
duplicated. The live, `docker kill`-based demo is the separate Manual-Only
artifact documented in the phase's `verification` block / 03-08-PLAN.md.
"""

from __future__ import annotations

import pytest

from src.queue import reaper as reaper_module
from src.queue.claims import claim_next, complete_item
from src.queue.reaper import reap_stale_claims

pytestmark = pytest.mark.requires_postgres


def _seed_job(db):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to) VALUES (%s, %s, %s) RETURNING id",
            ("odyssey", "2026-01-01", "2026-01-31"),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id) VALUES (%s, %s) RETURNING id",
            (job_id, case_id),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    return item_id


def _simulate_death(db, item_id, seconds_ago=1):
    """Force `lease_expires_at` into the past -- "the worker died right here",
    no real sleep, no docker kill (RESEARCH.md Crash Simulation Strategy).
    """
    with db.cursor() as cur:
        cur.execute(
            "UPDATE work_items SET lease_expires_at = now() - (%s || ' seconds')::interval "
            "WHERE id = %s",
            (seconds_ago, item_id),
        )
    db.commit()


def test_killed_worker_loses_nothing_and_cannot_double_complete(db, pg_pool):
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-CRASH")

    # Worker A claims the item, then dies before completing it.
    first_claim = claim_next(pg_pool, job_id, worker_id="worker-a")
    assert len(first_claim) == 1
    token_a = first_claim[0].lease_token

    _simulate_death(db, item_id)

    # The reaper recovers the abandoned claim.
    reaped = reap_stale_claims(pg_pool)
    assert len(reaped) == 1
    assert reaped[0].id == item_id
    assert reaped[0].claimed_by == "worker-a"

    with db.cursor() as cur:
        cur.execute(
            "SELECT status, lease_token, lease_expires_at FROM work_items WHERE id = %s",
            (item_id,),
        )
        status, lease_token, lease_expires_at = cur.fetchone()
    assert status == "pending"
    assert lease_token is None
    assert lease_expires_at is None

    # Worker B re-claims the recovered item.
    second_claim = claim_next(pg_pool, job_id, worker_id="worker-b")
    assert len(second_claim) == 1
    assert second_claim[0].id == item_id
    token_b = second_claim[0].lease_token

    # Strict monotonicity: the fencing token used for the re-claim is
    # strictly higher than the dead worker's stale token (D-06).
    assert token_b > token_a

    # Worker A finally finishes its slow fetch and tries to complete with
    # its now-stale token A -- fenced out, 0 rows, no exception (QUEUE-04).
    stale_result = complete_item(pg_pool, item_id, token_a)
    assert stale_result is False

    with db.cursor() as cur:
        cur.execute("SELECT status, lease_token FROM work_items WHERE id = %s", (item_id,))
        status, current_token = cur.fetchone()
    assert status == "claimed"  # worker-b's claim is untouched by the zombie
    assert current_token == token_b

    # Worker B completes with the current, valid token B -- affects 1 row.
    live_result = complete_item(pg_pool, item_id, token_b)
    assert live_result is True

    # Final state: exactly one `done` row for this item, zero `claimed` --
    # neither lost (still recoverable forever) nor duplicated (two `done`s).
    with db.cursor() as cur:
        cur.execute(
            "SELECT status, count(*) FROM work_items WHERE id = %s GROUP BY status", (item_id,)
        )
        rows = cur.fetchall()
    assert rows == [("done", 1)]


def test_lease_expires_at_exactly_now_is_not_yet_reaped_in_crash_flow(db, pg_pool):
    """Adjacency edge, in the same crash-recovery composition: a claim whose
    lease has not yet strictly expired survives a reaper sweep untouched --
    only a lease that has *strictly* passed is recovered.
    """
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-NOT-YET")

    claim_next(pg_pool, job_id, worker_id="worker-a")

    # Same-transaction technique (see tests/test_reaper.py for why): two
    # separate transactions can never truly tie on `now()`, so pin both the
    # lease-expiry write and the reaper's own comparison to one transaction's
    # stable `now()` to prove the boundary is strict `<`, not `<=`.
    with pg_pool.connection() as conn:
        conn.autocommit = False
        conn.execute("UPDATE work_items SET lease_expires_at = now() WHERE id = %s", (item_id,))
        rows = conn.execute(reaper_module._REAP_SQL, {"max_attempts": 5}).fetchall()

    assert rows == []
    with db.cursor() as cur:
        cur.execute("SELECT status FROM work_items WHERE id = %s", (item_id,))
        (status,) = cur.fetchone()
    assert status == "claimed"


def test_no_in_flight_claims_reaper_sweep_changes_nothing(db, pg_pool):
    """Empty case: with nothing claimed, a reaper sweep is a clean no-op and
    the job's terminal count is unaffected (QUEUE-10 empty probe).
    """
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-UNTOUCHED")

    reaped = reap_stale_claims(pg_pool)

    assert reaped == []
    with db.cursor() as cur:
        cur.execute("SELECT status FROM work_items WHERE id = %s", (item_id,))
        (status,) = cur.fetchone()
    assert status == "pending"
