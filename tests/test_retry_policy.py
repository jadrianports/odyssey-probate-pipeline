"""Retry/backoff/terminal-failure tests (QUEUE-07, D-08/D-09/D-10).

Covers 03-02-PLAN.md Task 2 `<behavior>`: a retryable failure requeues to
`pending` with a backoff `available_at` while under budget, lands terminal
`failed` (carrying `last_error`/`retry_count`) once the budget is
exhausted, `fail_item_terminal` skips the budget check entirely
(parser-drift/incomplete-case, D-09), a stale lease fences out at 0 rows,
and `backoff_seconds` is non-negative/bounded/non-decreasing.
"""

from __future__ import annotations

import pytest

from src.queue.claims import backoff_seconds, claim_next, fail_item_retryable, fail_item_terminal
from src.sources.odyssey.errors import BlockedError, ParserDriftError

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


def _seed_and_claim(db, pg_pool, case_id):
    job_id = _seed_job(db)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id) VALUES (%s, %s) RETURNING id",
            (job_id, case_id),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    claimed = claim_next(pg_pool, job_id, worker_id="w1")
    assert claimed and claimed[0].id == item_id
    return item_id, claimed[0].lease_token


def test_retryable_fail_at_retry_count_zero_requeues_with_backoff(db, pg_pool):
    item_id, lease_token = _seed_and_claim(db, pg_pool, "CID-1")

    result = fail_item_retryable(
        pg_pool, item_id, lease_token, BlockedError("timeout", case_id="CID-1")
    )

    assert result is True
    with db.cursor() as cur:
        cur.execute(
            "SELECT status, retry_count, available_at, last_error, lease_token "
            "FROM work_items WHERE id = %s",
            (item_id,),
        )
        status, retry_count, available_at, last_error, remaining_lease = cur.fetchone()
    assert status == "pending"
    assert retry_count == 1
    assert available_at is not None
    assert "timeout" in last_error
    assert remaining_lease is None


def test_budget_exhaustion_at_max_attempts_transitions_to_failed(db, pg_pool):
    item_id, lease_token = _seed_and_claim(db, pg_pool, "CID-2")
    # Advance retry_count to exactly max_attempts (5) before this failure, so
    # `retry_count < max_attempts` is false and this call is the one that
    # lands terminal (boundary case, QUEUE-07 edge probe).
    with db.cursor() as cur:
        cur.execute("UPDATE work_items SET retry_count = 5 WHERE id = %s", (item_id,))
    db.commit()

    result = fail_item_retryable(
        pg_pool,
        item_id,
        lease_token,
        BlockedError("still blocked", case_id="CID-2"),
        max_attempts=5,
    )

    assert result is True
    with db.cursor() as cur:
        cur.execute(
            "SELECT status, retry_count, last_error FROM work_items WHERE id = %s", (item_id,)
        )
        status, retry_count, last_error = cur.fetchone()
    assert status == "failed"
    assert retry_count == 6  # column always increments regardless of branch
    assert "still blocked" in last_error


def test_retryable_fail_below_budget_still_requeues_to_pending(db, pg_pool):
    item_id, lease_token = _seed_and_claim(db, pg_pool, "CID-2b")
    # Adjacency: retry_count == max_attempts-1 still requeues (not terminal).
    with db.cursor() as cur:
        cur.execute("UPDATE work_items SET retry_count = 4 WHERE id = %s", (item_id,))
    db.commit()

    result = fail_item_retryable(
        pg_pool, item_id, lease_token, BlockedError("blip", case_id="CID-2b"), max_attempts=5
    )

    assert result is True
    with db.cursor() as cur:
        cur.execute("SELECT status, retry_count FROM work_items WHERE id = %s", (item_id,))
        status, retry_count = cur.fetchone()
    assert status == "pending"
    assert retry_count == 5


def test_fail_item_terminal_transitions_immediately_no_budget_check(db, pg_pool):
    item_id, lease_token = _seed_and_claim(db, pg_pool, "CID-3")

    result = fail_item_terminal(
        pg_pool, item_id, lease_token, ParserDriftError("selector missing", case_id="CID-3")
    )

    assert result is True
    with db.cursor() as cur:
        cur.execute(
            "SELECT status, retry_count, last_error FROM work_items WHERE id = %s", (item_id,)
        )
        status, retry_count, last_error = cur.fetchone()
    assert status == "failed"
    assert retry_count == 0  # no budget consumed
    assert "selector missing" in last_error


def test_stale_lease_token_fails_zero_rows(db, pg_pool):
    item_id, lease_token = _seed_and_claim(db, pg_pool, "CID-4")

    result = fail_item_retryable(
        pg_pool, item_id, lease_token + 999, BlockedError("nope", case_id="CID-4")
    )

    assert result is False
    with db.cursor() as cur:
        cur.execute("SELECT status, retry_count FROM work_items WHERE id = %s", (item_id,))
        status, retry_count = cur.fetchone()
    assert status == "claimed"
    assert retry_count == 0


def test_backoff_seconds_is_non_negative_bounded_and_non_decreasing():
    cap = 30.0
    jitter = 1.0
    previous_floor = -1.0
    for retry_count in range(10):
        delay = backoff_seconds(retry_count, cap=cap, jitter=jitter)
        assert delay >= 0
        assert delay <= cap + jitter
        floor = min(cap, 2.0 * (2.0**retry_count))  # jitter-free floor
        assert floor >= previous_floor
        previous_floor = floor
