"""Advisory-lock-guarded `REFRESH MATERIALIZED VIEW CONCURRENTLY crm_export` (DATA-07).

`REFRESH MATERIALIZED VIEW CONCURRENTLY` cannot run inside a transaction
block [PostgreSQL docs, sql-refreshmaterializedview.html] -- it must run on
an autocommit connection. Phase 3 introduces a worker pool where multiple
job completions could plausibly race to refresh the same MV, so the refresh
is guarded by a non-blocking `pg_try_advisory_lock`: if another refresh is
already running, this call returns `False` immediately (skip-and-log) rather
than piling up blocked backends (RESEARCH.md Pattern 3, threat T-02-04).

Lock-acquire, `REFRESH`, and lock-release all execute on the SAME pooled
connection (`with pool.connection() as conn:` spans all three) -- calling
`pg_advisory_unlock` from a different connection than the one that acquired
the lock silently no-ops, leaving the lock held until that other connection's
session ends (RESEARCH.md Pitfall 3). The unlock runs in a `finally` so a
`REFRESH` failure never leaves the lock stuck.

The MV name is a static literal (never interpolated); the lock key is bound
as a parameter to `hashtext(%s)` (threat T-02-01 -- no dynamic identifier or
user value is ever interpolated into SQL text here).
"""

from __future__ import annotations

from psycopg_pool import ConnectionPool

from src.common.logging import get_logger

logger = get_logger(__name__)

# Any stable string; hashtext() turns it into the bigint key pg_advisory_lock
# family functions require. Not a secret, not user-controlled.
_REFRESH_LOCK_KEY = "crm_export_refresh"


def refresh_crm_export(pool: ConnectionPool) -> bool:
    """Refresh the `crm_export` materialized view behind a session advisory lock.

    Returns `True` if this call performed the refresh, `False` if another
    refresh already held the lock (skipped, non-blocking -- the next caller's
    refresh will catch up).
    """
    with pool.connection() as conn:
        # REFRESH ... CONCURRENTLY cannot run inside a transaction block.
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (_REFRESH_LOCK_KEY,))
            (got_lock,) = cur.fetchone()
            if not got_lock:
                logger.info("crm_export refresh skipped -- another refresh in progress")
                return False
            try:
                cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY crm_export")
            finally:
                # Same connection that acquired the lock -- releasing from a
                # different connection would silently no-op (Pitfall 3).
                cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (_REFRESH_LOCK_KEY,))
    logger.info("crm_export refreshed")
    return True
