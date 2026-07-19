"""Operator requeue tests (QUEUE-08, D-11).

Covers 03-02-PLAN.md Task 3 `<behavior>`: `requeue_item` resets a `failed`
row to a fresh retry budget while preserving `last_error`, the item becomes
claimable again, and a claimed/done/absent id is a 0-row no-op.
"""

from __future__ import annotations

import pytest

from src.queue.claims import claim_next, fail_item_terminal, requeue_item
from src.sources.odyssey.errors import ParserDriftError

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


def _seed_failed_item(db, pg_pool, case_id):
    job_id = _seed_job(db)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id) VALUES (%s, %s) RETURNING id",
            (job_id, case_id),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    claimed = claim_next(pg_pool, job_id, worker_id="w1")
    fail_item_terminal(
        pg_pool, item_id, claimed[0].lease_token, ParserDriftError("drift", case_id=case_id)
    )
    return job_id, item_id


def test_requeue_resets_failed_item_to_fresh_budget_and_preserves_error(db, pg_pool):
    _job_id, item_id = _seed_failed_item(db, pg_pool, "CID-1")

    result = requeue_item(pg_pool, item_id)

    assert result is True
    with db.cursor() as cur:
        cur.execute(
            "SELECT status, retry_count, requeue_count, available_at, lease_token, "
            "lease_expires_at, claimed_by, last_error FROM work_items WHERE id = %s",
            (item_id,),
        )
        (
            status,
            retry_count,
            requeue_count,
            available_at,
            lease_token,
            lease_expires_at,
            claimed_by,
            last_error,
        ) = cur.fetchone()
    assert status == "pending"
    assert retry_count == 0
    assert requeue_count == 1
    assert available_at is not None
    assert lease_token is None
    assert lease_expires_at is None
    assert claimed_by is None
    assert "drift" in last_error  # preserved for the operator UI


def test_requeued_item_is_claimable_again(db, pg_pool):
    job_id, item_id = _seed_failed_item(db, pg_pool, "CID-2")
    requeue_item(pg_pool, item_id)

    claimed = claim_next(pg_pool, job_id, worker_id="w2")

    assert len(claimed) == 1
    assert claimed[0].id == item_id


def test_requeue_on_claimed_item_is_zero_row_noop(db, pg_pool):
    job_id = _seed_job(db)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id) VALUES (%s, %s) RETURNING id",
            (job_id, "CID-3"),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    claim_next(pg_pool, job_id, worker_id="w1")  # now status='claimed'

    result = requeue_item(pg_pool, item_id)

    assert result is False
    with db.cursor() as cur:
        cur.execute("SELECT status FROM work_items WHERE id = %s", (item_id,))
        (status,) = cur.fetchone()
    assert status == "claimed"


def test_requeue_on_absent_id_is_zero_row_noop(pg_pool):
    result = requeue_item(pg_pool, 9_999_999)

    assert result is False
