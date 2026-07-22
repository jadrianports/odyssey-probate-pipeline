"""Advisory-lock-guarded `REFRESH MATERIALIZED VIEW CONCURRENTLY` proof (DATA-07).

Covers 02-05-PLAN.md Task 2's three behaviors against the running Postgres:

- a normal call refreshes the MV (proving `CONCURRENTLY` actually worked,
  which requires the plain unique index on `crm_export(case_number)` from
  Plan 03 -- asserted directly via `pg_indexes`);
- a lock already held by another session makes `refresh_crm_export` return
  `False` without blocking (skip-and-log, non-blocking `pg_try_advisory_lock`)
  -- and a later call, after release, returns `True`;
- after a successful refresh the advisory lock is not left held (released in
  `finally`, same connection that acquired it -- RESEARCH.md Pitfall 3).
"""

from __future__ import annotations

import os

import psycopg
import pytest

from src.data.refresh import _REFRESH_LOCK_KEY, refresh_crm_export

pytestmark = pytest.mark.requires_postgres

# Mirrors tests/conftest.py's own `_TEST_DATABASE_URL_DEFAULT` (D-12) -- this
# file connects independently of the `pg_pool` fixture (it needs a second,
# concurrent session to hold the advisory lock), so it must resolve to the
# exact same database `pg_pool` does, or the lock and the refresh call land
# in two different databases and the non-blocking-skip assertion goes stale.
_TEST_DATABASE_URL_DEFAULT = "postgresql://odyssey:odyssey@localhost:5433/odyssey_test"


def _dsn() -> str:
    return os.environ.get("TEST_DATABASE_URL", _TEST_DATABASE_URL_DEFAULT)


def _insert_case(db, case_number: str) -> None:
    db.execute(
        "INSERT INTO cases (case_number, case_id, filing_date, case_type, case_status) "
        "VALUES (%s, %s, %s, %s, %s)",
        (case_number, f"CID-{case_number}", "01/01/2026", "Probate", "Open"),
    )
    db.commit()


def test_unique_index_on_case_number_exists(db):
    row = db.execute(
        "SELECT indexdef FROM pg_indexes "
        "WHERE tablename = 'crm_export' AND indexname = 'crm_export_case_number_idx'"
    ).fetchone()
    assert row is not None
    assert "UNIQUE" in row[0]


def test_refresh_runs_and_mv_reflects_new_data(pg_pool, db):
    _insert_case(db, "26-90001-P")

    result = refresh_crm_export(pg_pool)

    assert result is True
    row = db.execute(
        "SELECT case_number FROM crm_export WHERE case_number = %s", ("26-90001-P",)
    ).fetchone()
    assert row is not None


def test_held_lock_causes_skip_not_block_then_later_call_succeeds(pg_pool):
    holder = psycopg.connect(_dsn())
    holder.autocommit = True
    try:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (_REFRESH_LOCK_KEY,))
            (got,) = cur.fetchone()
            assert got is True  # sanity: this test's own lock acquisition succeeded

        # refresh_crm_export must return False immediately, not block waiting
        # for the lock this connection is holding.
        result = refresh_crm_export(pg_pool)
        assert result is False
    finally:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (_REFRESH_LOCK_KEY,))
        holder.close()

    # lock released -- a subsequent call now succeeds.
    result_after_release = refresh_crm_export(pg_pool)
    assert result_after_release is True


def test_lock_not_left_held_after_successful_refresh(pg_pool):
    result = refresh_crm_export(pg_pool)
    assert result is True

    # refresh_crm_export returns its connection to the pool only after the
    # unlock has executed on it (both inside the same `with pool.connection()`
    # block), so no advisory lock of ANY key should remain held anywhere by
    # the time this assertion runs -- this test suite is the only thing
    # taking advisory locks in this database.
    with psycopg.connect(_dsn()) as conn:
        row = conn.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'").fetchone()
    assert row[0] == 0
