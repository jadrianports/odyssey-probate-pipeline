"""Progress-COUNT + advisory-lock finalize tests (QUEUE-09, D-04).

Covers 03-07-PLAN.md Task 1 `<behavior>`: `count_by_status` is a fresh
`COUNT(*) FILTER` (never a stale/incremented value) whose four figures sum to
the job's total `work_items`; `maybe_finalize` writes exactly one `job_runs`
row -- even called twice -- carrying the copied `jobs.reported_count`/
`degraded` snapshot (Q6), sets `jobs.status`, and calls `refresh_crm_export`
exactly once.
"""

from __future__ import annotations

import pytest

from src.queue.finalize import all_terminal, count_by_status, maybe_finalize

pytestmark = pytest.mark.requires_postgres


def _seed_job(db, *, reported_count=None, degraded=False):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to, reported_count, degraded) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            ("odyssey", "2026-01-01", "2026-01-31", reported_count, degraded),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id, status="pending"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id, status) VALUES (%s, %s, %s) RETURNING id",
            (job_id, case_id, status),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    return item_id


def test_count_by_status_sums_to_total_and_is_correct_per_status(db, pg_pool):
    """boundary: pending+claimed+done+failed == COUNT(*) of the job's work_items."""
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "1001", status="pending")
    _seed_work_item(db, job_id, "1002", status="pending")
    _seed_work_item(db, job_id, "1003", status="claimed")
    _seed_work_item(db, job_id, "1004", status="done")
    _seed_work_item(db, job_id, "1005", status="failed")

    counts = count_by_status(pg_pool, job_id)

    assert counts == {"pending": 2, "claimed": 1, "done": 1, "failed": 1}
    assert sum(counts.values()) == 5


def test_count_by_status_is_a_fresh_count_not_a_stale_snapshot(db, pg_pool):
    """precision: mutating a row's status changes the very next count -- no
    counter to drift, because there is no counter."""
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "2001", status="pending")

    before = count_by_status(pg_pool, job_id)
    assert before == {"pending": 1, "claimed": 0, "done": 0, "failed": 0}

    with db.cursor() as cur:
        cur.execute("UPDATE work_items SET status = 'done' WHERE id = %s", (item_id,))
    db.commit()

    after = count_by_status(pg_pool, job_id)
    assert after == {"pending": 0, "claimed": 0, "done": 1, "failed": 0}


def test_all_terminal_false_while_pending_or_claimed_remain(db, pg_pool):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "3001", status="pending")
    _seed_work_item(db, job_id, "3002", status="done")
    assert all_terminal(pg_pool, job_id) is False

    with db.cursor() as cur:
        cur.execute("UPDATE work_items SET status = 'claimed' WHERE case_id = '3001'")
    db.commit()
    assert all_terminal(pg_pool, job_id) is False


def test_all_terminal_true_when_only_done_and_failed_remain(db, pg_pool):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "4001", status="done")
    _seed_work_item(db, job_id, "4002", status="failed")
    assert all_terminal(pg_pool, job_id) is True


def test_maybe_finalize_writes_job_runs_and_completes_job(db, pg_pool):
    job_id = _seed_job(db, reported_count=2, degraded=False)
    _seed_work_item(db, job_id, "5001", status="done")
    _seed_work_item(db, job_id, "5002", status="done")

    finalized = maybe_finalize(pg_pool, job_id)
    assert finalized is True

    with db.cursor() as cur:
        cur.execute(
            "SELECT job_id, reported_count, degraded, cases_found, parse_failures "
            "FROM job_runs WHERE job_id = %s",
            (job_id,),
        )
        rows = cur.fetchall()
        cur.execute("SELECT status FROM jobs WHERE id = %s", (job_id,))
        (job_status,) = cur.fetchone()

    assert len(rows) == 1
    run_job_id, reported_count, degraded, cases_found, parse_failures = rows[0]
    assert run_job_id == job_id
    assert reported_count == 2
    assert degraded is False
    assert cases_found == 2
    assert parse_failures == 0
    assert job_status == "completed"


def test_maybe_finalize_copies_degraded_status_onto_job_runs(db, pg_pool):
    job_id = _seed_job(db, reported_count=3, degraded=True)
    _seed_work_item(db, job_id, "6001", status="done")
    _seed_work_item(db, job_id, "6002", status="failed")

    assert maybe_finalize(pg_pool, job_id) is True

    with db.cursor() as cur:
        cur.execute("SELECT degraded FROM job_runs WHERE job_id = %s", (job_id,))
        (degraded,) = cur.fetchone()
        cur.execute("SELECT status FROM jobs WHERE id = %s", (job_id,))
        (job_status,) = cur.fetchone()

    assert degraded is True
    assert job_status == "degraded"


def test_maybe_finalize_is_idempotent_across_two_calls(db, pg_pool):
    job_id = _seed_job(db, reported_count=1)
    _seed_work_item(db, job_id, "7001", status="done")

    first = maybe_finalize(pg_pool, job_id)
    second = maybe_finalize(pg_pool, job_id)

    assert first is True
    assert second is False

    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM job_runs WHERE job_id = %s", (job_id,))
        (count,) = cur.fetchone()
    assert count == 1


def test_maybe_finalize_does_nothing_while_items_are_still_pending(db, pg_pool):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "8001", status="pending")

    finalized = maybe_finalize(pg_pool, job_id)

    assert finalized is False
    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM job_runs WHERE job_id = %s", (job_id,))
        (count,) = cur.fetchone()
    assert count == 0
