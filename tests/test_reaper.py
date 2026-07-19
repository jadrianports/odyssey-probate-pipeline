"""Reaper sweep tests (QUEUE-03).

Covers 03-05-PLAN.md Task 1 `<behavior>`: `reap_stale_claims` requeues a
`claimed` row whose lease has expired back to `pending` (or straight to
`failed` at the shared retry budget), is idempotent, and a sweep with no
stale rows is a clean 0-row no-op. Also covers the adjacency edge:
`lease_expires_at == now()` is NOT yet reaped (strict `<`).
"""

from __future__ import annotations

import pytest

from src.queue import reaper
from src.queue.claims import claim_next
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


def _force_lease_expired(db, item_id, seconds_ago=1):
    with db.cursor() as cur:
        cur.execute(
            "UPDATE work_items SET lease_expires_at = now() - (%s || ' seconds')::interval "
            "WHERE id = %s",
            (seconds_ago, item_id),
        )
    db.commit()


def test_reap_requeues_past_lease_claim_to_pending(db, pg_pool):
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-STALE")
    claim_next(pg_pool, job_id, worker_id="w1")
    _force_lease_expired(db, item_id)

    reaped = reap_stale_claims(pg_pool)

    assert len(reaped) == 1
    assert reaped[0].id == item_id
    assert reaped[0].case_id == "CID-STALE"
    assert reaped[0].claimed_by == "w1"  # prior claimed_by
    assert reaped[0].retry_count == 1  # new retry_count

    with db.cursor() as cur:
        cur.execute(
            "SELECT status, claimed_by, lease_token, lease_expires_at, retry_count "
            "FROM work_items WHERE id = %s",
            (item_id,),
        )
        status, claimed_by, lease_token, lease_expires_at, retry_count = cur.fetchone()
    assert status == "pending"
    assert claimed_by is None
    assert lease_token is None
    assert lease_expires_at is None
    assert retry_count == 1


def test_reap_is_idempotent_second_sweep_reaps_nothing(db, pg_pool):
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-ONCE")
    claim_next(pg_pool, job_id, worker_id="w1")
    _force_lease_expired(db, item_id)

    first = reap_stale_claims(pg_pool)
    second = reap_stale_claims(pg_pool)

    assert len(first) == 1
    assert second == []


def test_reap_with_no_stale_claims_is_clean_noop(db, pg_pool):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "CID-FRESH")
    claim_next(pg_pool, job_id, worker_id="w1")  # lease not yet expired

    reaped = reap_stale_claims(pg_pool)

    assert reaped == []


def test_reap_at_max_attempts_budget_goes_straight_to_failed(db, pg_pool):
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-EXHAUSTED")
    with db.cursor() as cur:
        cur.execute("UPDATE work_items SET retry_count = %s WHERE id = %s", (5, item_id))
    db.commit()
    claim_next(pg_pool, job_id, worker_id="w1")
    _force_lease_expired(db, item_id)

    reaped = reap_stale_claims(pg_pool, max_attempts=5)

    assert len(reaped) == 1
    with db.cursor() as cur:
        cur.execute("SELECT status, retry_count FROM work_items WHERE id = %s", (item_id,))
        status, retry_count = cur.fetchone()
    assert status == "failed"
    assert retry_count == 6


def test_reap_preserves_existing_last_error_default_when_absent(db, pg_pool):
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-NOERR")
    claim_next(pg_pool, job_id, worker_id="w1")
    _force_lease_expired(db, item_id)

    reap_stale_claims(pg_pool)

    with db.cursor() as cur:
        cur.execute("SELECT last_error FROM work_items WHERE id = %s", (item_id,))
        (last_error,) = cur.fetchone()
    assert last_error == "reaped: lease expired"


def test_lease_expires_at_exactly_now_is_not_yet_reaped(db, pg_pool):
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-ADJACENT")
    claim_next(pg_pool, job_id, worker_id="w1")

    # Two separate transactions can never truly tie on `now()` -- real time
    # always advances between them, which is exactly why calling the public
    # `reap_stale_claims(pg_pool)` here would flakily reap the row (its own
    # transaction's `now()` is always a few ms *later* than a prior
    # transaction's). Postgres's `now()` is stable for an entire
    # transaction, so setting `lease_expires_at = now()` and running the
    # reaper's own SQL back-to-back on ONE connection/transaction is the
    # only way to pin both sides of the boundary to the identical instant
    # and prove strict `<` (not `<=`).
    with pg_pool.connection() as conn:
        # Force explicit-transaction mode: a connection previously borrowed
        # by `refresh_crm_export` (src/data/refresh.py) sets `autocommit =
        # True` and never resets it before returning to the pool, so a
        # connection this test draws could otherwise silently run each
        # statement as its own committed transaction -- breaking the
        # same-transaction assumption this adjacency probe depends on.
        conn.autocommit = False
        conn.execute("UPDATE work_items SET lease_expires_at = now() WHERE id = %s", (item_id,))
        rows = conn.execute(reaper._REAP_SQL, {"max_attempts": 5}).fetchall()

    assert rows == []
    with db.cursor() as cur:
        cur.execute("SELECT status FROM work_items WHERE id = %s", (item_id,))
        (status,) = cur.fetchone()
    assert status == "claimed"
