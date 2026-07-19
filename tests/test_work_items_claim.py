"""Fenced claim/complete cycle tests (QUEUE-02, QUEUE-04).

Covers 03-02-PLAN.md Task 1 `<behavior>`: `claim_next` marks a row claimed
and stamps a monotonic `lease_token`, two sequential claims release the row
lock across the (simulated) HTTP gap, `available_at` adjacency, the empty
case, and the fencing token blocking a resurrected zombie's completion at
0 rows (`test_fencing_token_blocks_zombie_completion`).
"""

from __future__ import annotations

import pytest

from src.queue.claims import claim_next, complete_item

pytestmark = pytest.mark.requires_postgres


def _seed_job(db, source="odyssey", date_from="2026-01-01", date_to="2026-01-31"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to) VALUES (%s, %s, %s) RETURNING id",
            (source, date_from, date_to),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id, available_at_sql="now()"):
    with db.cursor() as cur:
        cur.execute(
            f"INSERT INTO work_items (job_id, case_id, available_at) "
            f"VALUES (%s, %s, {available_at_sql}) RETURNING id",
            (job_id, case_id),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    return item_id


def test_claim_marks_claimed_and_stamps_monotonic_lease_token(db, pg_pool):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "CID-1")

    items = claim_next(pg_pool, job_id, worker_id="w1")

    assert len(items) == 1
    item = items[0]
    assert item.case_id == "CID-1"
    assert item.job_id == job_id
    assert item.lease_token is not None

    with db.cursor() as cur:
        cur.execute(
            "SELECT status, lease_token, lease_expires_at FROM work_items WHERE id = %s",
            (item.id,),
        )
        status, lease_token, lease_expires_at = cur.fetchone()
    assert status == "claimed"
    assert lease_token == item.lease_token
    assert lease_expires_at is not None


def test_two_sequential_claims_return_distinct_items_lock_released(db, pg_pool):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "CID-A")
    _seed_work_item(db, job_id, "CID-B")

    first = claim_next(pg_pool, job_id, worker_id="w1")
    second = claim_next(pg_pool, job_id, worker_id="w2")

    assert len(first) == 1
    assert len(second) == 1
    assert first[0].id != second[0].id


def test_available_at_exactly_now_is_claimable_future_is_not(db, pg_pool):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "CID-READY", available_at_sql="now()")
    _seed_work_item(db, job_id, "CID-FUTURE", available_at_sql="now() + interval '1 hour'")

    items = claim_next(pg_pool, job_id, worker_id="w1", batch_size=10)

    assert [i.case_id for i in items] == ["CID-READY"]


def test_claim_against_job_with_no_pending_rows_returns_empty(db, pg_pool):
    job_id = _seed_job(db)

    items = claim_next(pg_pool, job_id, worker_id="w1")

    assert items == []


def test_claim_never_reclaims_an_already_claimed_row(db, pg_pool):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "CID-ONCE")

    first = claim_next(pg_pool, job_id, worker_id="w1", batch_size=10)
    second = claim_next(pg_pool, job_id, worker_id="w2", batch_size=10)

    assert len(first) == 1
    assert second == []


def test_fencing_token_blocks_zombie_completion(db, pg_pool):
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-ZOMBIE")

    first_claim = claim_next(pg_pool, job_id, worker_id="worker-a")
    token_a = first_claim[0].lease_token

    # Force a re-claim (simulating the reaper requeuing item_id after the
    # lease expired, then a second worker claiming it) -- mints a fresh,
    # strictly higher lease_token.
    with db.cursor() as cur:
        cur.execute(
            "UPDATE work_items SET status='pending', lease_token=NULL, "
            "lease_expires_at=NULL, claimed_by=NULL WHERE id = %s",
            (item_id,),
        )
    db.commit()
    second_claim = claim_next(pg_pool, job_id, worker_id="worker-b")
    token_b = second_claim[0].lease_token

    assert token_b > token_a

    # The zombie (worker-a) finally finishes its slow fetch and tries to
    # complete with its now-stale token A.
    result = complete_item(pg_pool, item_id, token_a)

    assert result is False
    with db.cursor() as cur:
        cur.execute("SELECT status, lease_token FROM work_items WHERE id = %s", (item_id,))
        status, current_token = cur.fetchone()
    assert status == "claimed"  # worker-b's claim is untouched
    assert current_token == token_b


def test_complete_item_with_current_token_marks_done(db, pg_pool):
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "CID-DONE")
    claimed = claim_next(pg_pool, job_id, worker_id="w1")

    result = complete_item(pg_pool, item_id, claimed[0].lease_token)

    assert result is True
    with db.cursor() as cur:
        cur.execute("SELECT status, completed_at FROM work_items WHERE id = %s", (item_id,))
        status, completed_at = cur.fetchone()
    assert status == "done"
    assert completed_at is not None
