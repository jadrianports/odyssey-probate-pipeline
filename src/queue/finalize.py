"""Progress-by-COUNT (QUEUE-09) + advisory-lock-guarded, event-driven finalize (D-04).

`count_by_status` is the whole of QUEUE-09: a fresh
`COUNT(*) FILTER (WHERE status = ...)` against `work_items` every time it is
called, never an independently incremented counter. There is nothing to
drift -- a worker dying mid-transition simply leaves the row in whatever
status it last committed to, and the next `COUNT` reflects that directly
(RESEARCH.md § Don't Hand-Roll: "An `INCR`'d Redis counter... drifts
irrecoverably on any missed decrement").

`maybe_finalize` is called by every worker thread after every terminal
transition (RESEARCH.md § Worker Loop Composition: `maybe_finalize(pool,
item.job_id)` at the bottom of the per-item body) -- there is no separate
"job completion watcher" process. It is cheap to call speculatively on every
item because the guard is itself cheap: a non-blocking
`pg_try_advisory_lock(job_id)` (D-04) means every caller except the one that
happens to win the race for the truly-last item returns immediately without
doing any work. The winner re-checks `all_terminal` and a
not-already-finalized guard (a `job_runs` row for this `job_id` existing)
*after* taking the lock -- both checks are needed: the lock alone only
prevents two finalizes from running concurrently, not a finalize running
before every item has actually landed.

The whole finalize body -- lock, count check, exists check, tally, INSERT,
status update, unlock -- runs on ONE `pool.connection()` with
`conn.autocommit = True` (mirrors `src/data/refresh.py`'s pattern, not a new
convention): a session-scoped advisory lock does not care about
transaction boundaries, but a mid-body error inside a single implicit
transaction would abort every later statement in that same transaction --
including the `finally` block's own unlock -- so each statement here commits
independently instead.

Unlike `src/data/ingest.py`'s fixture-loop tally (which classifies every
upsert's inserted/updated/unchanged outcome as it happens), `work_items`
stores no per-item upsert-result breakdown -- only a single terminal
status (`done`/`failed`). `cases_found`/`parse_failures` are therefore
accurate aggregate counts (`done`/`failed` respectively); `cases_new`/
`cases_changed`/`cases_unchanged` are zeroed rather than guessed, a
documented simplification of the `job_runs` shape this event-driven path
reuses from `ingest.py` (D-14 template) rather than a claim this module
cannot support.

`jobs.reported_count`/`jobs.degraded` (set by Plan 06's `reconcile`) are
copied verbatim into the frozen `job_runs` row at finalize time (Q6) -- the
live, mutable `jobs` row and the point-in-time `job_runs` snapshot agree by
construction, not by a second independent computation.

All SQL is bound via `%(name)s` parameters -- no f-string or `.format()`-built
SQL anywhere in this module (threat T-03-05, V5). Every table/column
identifier is static.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable

from src.common.logging import get_logger
from src.data.refresh import refresh_crm_export
from src.sources.odyssey.factory import DEFAULT_ENGINE

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# SQL constants
# ---------------------------------------------------------------------------

_COUNT_SQL = """
SELECT
    COUNT(*) FILTER (WHERE status = 'pending') AS pending,
    COUNT(*) FILTER (WHERE status = 'claimed') AS claimed,
    COUNT(*) FILTER (WHERE status = 'done')    AS done,
    COUNT(*) FILTER (WHERE status = 'failed')  AS failed
FROM work_items
WHERE job_id = %(job_id)s
"""

_JOB_RUN_EXISTS_SQL = "SELECT 1 FROM job_runs WHERE job_id = %(job_id)s LIMIT 1"

_JOB_LOOKUP_SQL = "SELECT submitted_at, reported_count, degraded FROM jobs WHERE id = %(job_id)s"

# ingest.py's _JOB_RUN_INSERT_SQL shape (D-14 template), extended with the
# job_id/reported_count/degraded columns Plan 01 added (0007_alter_job_runs.sql).
_JOB_RUN_INSERT_SQL = """
INSERT INTO job_runs (engine, started_at, finished_at, duration_seconds,
                       cases_found, cases_new, cases_changed, cases_unchanged,
                       parse_failures, parse_failure_rate,
                       job_id, reported_count, degraded)
VALUES (%(engine)s, %(started_at)s, %(finished_at)s, %(duration_seconds)s,
        %(cases_found)s, %(cases_new)s, %(cases_changed)s, %(cases_unchanged)s,
        %(parse_failures)s, %(parse_failure_rate)s,
        %(job_id)s, %(reported_count)s, %(degraded)s)
"""

_SET_JOB_STATUS_SQL = "UPDATE jobs SET status = %(status)s WHERE id = %(job_id)s"


def count_by_status(pool: "ConnectionPool", job_id: int) -> dict[str, int]:
    """Fresh per-status counts for `job_id`'s `work_items` (QUEUE-09).

    Always a `COUNT(*) FILTER` against Postgres -- never a cached or
    incremented value -- so the four figures sum to the job's total
    `work_items` and reflect the current committed state exactly, including
    immediately after a worker death mid-transition.
    """
    with pool.connection() as conn:
        row = conn.execute(_COUNT_SQL, {"job_id": job_id}).fetchone()
    return {"pending": row[0], "claimed": row[1], "done": row[2], "failed": row[3]}


def all_terminal(pool: "ConnectionPool", job_id: int) -> bool:
    """`True` iff `job_id` has zero `pending` and zero `claimed` work_items."""
    counts = count_by_status(pool, job_id)
    return counts["pending"] == 0 and counts["claimed"] == 0


def maybe_finalize(
    pool: "ConnectionPool",
    job_id: int,
    *,
    engine: str = DEFAULT_ENGINE,
    now: Callable[[], datetime] | None = None,
) -> bool:
    """Finalize `job_id` exactly once, iff this call wins the advisory lock
    AND every item is terminal AND no `job_runs` row exists for it yet (D-04).

    Safe to call speculatively after every single item transition -- see
    module docstring. Returns `True` only for the one call that actually
    performed the finalize (wrote the `job_runs` row, set `jobs.status`, and
    refreshed `crm_export`); every other call (lock lost, items still in
    flight, or already finalized) returns `False` having done nothing.
    """
    _now = now or (lambda: datetime.now(timezone.utc))

    with pool.connection() as conn:
        # Session-scoped advisory lock: does not care about transaction
        # boundaries, but a mid-body error inside one implicit transaction
        # would abort every later statement including the unlock -- see
        # module docstring.
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%(key)s)", {"key": job_id})
            (got_lock,) = cur.fetchone()
            if not got_lock:
                return False
            try:
                cur.execute(_COUNT_SQL, {"job_id": job_id})
                pending, claimed, done, failed = cur.fetchone()
                if pending != 0 or claimed != 0:
                    return False

                cur.execute(_JOB_RUN_EXISTS_SQL, {"job_id": job_id})
                if cur.fetchone() is not None:
                    # Already finalized by a prior winner -- idempotent no-op.
                    return False

                cur.execute(_JOB_LOOKUP_SQL, {"job_id": job_id})
                job_row = cur.fetchone()
                if job_row is None:
                    return False
                submitted_at, reported_count, degraded = job_row

                finished_at = _now()
                duration_seconds = (finished_at - submitted_at).total_seconds()
                total_attempts = done + failed
                parse_failure_rate = (failed / total_attempts) if total_attempts else 0.0
                status = "degraded" if degraded else "completed"

                cur.execute(
                    _JOB_RUN_INSERT_SQL,
                    {
                        "engine": engine,
                        "started_at": submitted_at,
                        "finished_at": finished_at,
                        "duration_seconds": duration_seconds,
                        "cases_found": done,
                        "cases_new": 0,
                        "cases_changed": 0,
                        "cases_unchanged": 0,
                        "parse_failures": failed,
                        "parse_failure_rate": parse_failure_rate,
                        "job_id": job_id,
                        "reported_count": reported_count,
                        "degraded": degraded,
                    },
                )
                cur.execute(_SET_JOB_STATUS_SQL, {"status": status, "job_id": job_id})
            finally:
                # Same connection that acquired the lock -- releasing from a
                # different one would silently no-op (refresh.py Pitfall 3).
                cur.execute("SELECT pg_advisory_unlock(%(key)s)", {"key": job_id})

    refresh_crm_export(pool)

    logger.info(
        "job finalized",
        extra={"job_id": job_id, "status": status, "cases_found": done, "parse_failures": failed},
    )
    return True
