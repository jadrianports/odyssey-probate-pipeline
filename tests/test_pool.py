"""Connectivity smoke test for DATA-03: the shared psycopg_pool.ConnectionPool.

Proves the pool path end-to-end against the compose Postgres service, and
that the `db` fixture's teardown truncate is a clean no-op before Plan 03's
tables exist.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.requires_postgres


def test_select_1_roundtrips_through_pool(pg_pool):
    with pg_pool.connection() as conn:
        row = conn.execute("SELECT 1").fetchone()
    assert row == (1,)


def test_db_fixture_truncate_is_noop_before_phase2_tables_exist(db):
    # `db` yields a live connection; the interesting assertion is that the
    # fixture's teardown (run after this test returns) does not raise even
    # though cases/parties/job_runs don't exist yet (Plan 03 creates them).
    row = db.execute("SELECT 1").fetchone()
    assert row == (1,)
