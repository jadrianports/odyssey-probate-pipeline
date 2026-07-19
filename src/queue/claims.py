"""Postgres claim/complete/fail/requeue state machine (QUEUE-02, QUEUE-04,
QUEUE-07, QUEUE-08) -- the durable, provable core of the worker pool.

`claim_next` uses `FOR NO KEY UPDATE ... SKIP LOCKED` (D-05) to hand a
`pending`, `available_at <= now()` row to exactly one caller, stamping a
fresh monotonic `lease_token` (`nextval('work_item_lease_seq')`, D-06) and a
`lease_expires_at` TTL, then commits -- the row lock is released the instant
`claim_next` returns, before any HTTP work happens (QUEUE-02). Every
transition *out of* `claimed` (starting with `complete_item` here) carries
`AND lease_token = %(lease_token)s AND status = 'claimed'` in its `WHERE`
clause -- a resurrected zombie worker racing a reaper-reassigned item is
fenced out at 0 rows, never raises (QUEUE-04, D-06).

All values are bound via psycopg parameters (`%(name)s`) -- no f-string or
`.format()`-built SQL anywhere in this module (threat T-03-05, V5). Every
table/column identifier is static.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.common.logging import get_logger

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

logger = get_logger(__name__)


@dataclass(frozen=True)
class WorkItem:
    """A claimed row: enough to run the item's HTTP work and later fence a
    completion/failure back to Postgres via `lease_token`.
    """

    id: int
    case_id: str
    job_id: int
    lease_token: int


# ---------------------------------------------------------------------------
# SQL constants (RESEARCH.md Code Examples, verbatim)
# ---------------------------------------------------------------------------

_CLAIM_SQL = """
WITH claimed AS (
    SELECT id
    FROM work_items
    WHERE job_id = %(job_id)s
      AND status = 'pending'
      AND available_at <= now()
    ORDER BY id
    LIMIT %(batch_size)s
    FOR NO KEY UPDATE SKIP LOCKED
)
UPDATE work_items wi
SET status = 'claimed',
    claimed_by = %(worker_id)s,
    claimed_at = now(),
    lease_token = nextval('work_item_lease_seq'),
    lease_expires_at = now() + (%(lease_ttl_seconds)s || ' seconds')::interval
FROM claimed
WHERE wi.id = claimed.id
RETURNING wi.id, wi.case_id, wi.job_id, wi.lease_token;
"""

_COMPLETE_SQL = """
UPDATE work_items
SET status = 'done', completed_at = now()
WHERE id = %(id)s AND lease_token = %(lease_token)s AND status = 'claimed'
"""


def claim_next(
    pool: "ConnectionPool",
    job_id: int,
    worker_id: str,
    lease_ttl_seconds: int = 90,
    batch_size: int = 1,
) -> list[WorkItem]:
    """Claim up to `batch_size` pending, ready-to-run rows for `job_id`.

    Own short transaction (`pool.connection()` commits on exit) -- the row
    lock is released the moment this call returns, never held across the
    caller's subsequent HTTP work (QUEUE-02). Returns `[]` when nothing is
    claimable; the caller sleeps and retries rather than erroring.
    """
    with pool.connection() as conn:
        rows = conn.execute(
            _CLAIM_SQL,
            {
                "job_id": job_id,
                "worker_id": worker_id,
                "lease_ttl_seconds": lease_ttl_seconds,
                "batch_size": batch_size,
            },
        ).fetchall()
    return [
        WorkItem(id=row[0], case_id=row[1], job_id=row[2], lease_token=row[3])
        for row in rows
    ]


def complete_item(pool: "ConnectionPool", item_id: int, lease_token: int) -> bool:
    """Fenced completion. `True` (1 row) with the current `lease_token`;
    `False` (0 rows) with a stale one -- never raises (QUEUE-04).
    """
    with pool.connection() as conn:
        cur = conn.execute(_COMPLETE_SQL, {"id": item_id, "lease_token": lease_token})
        completed = cur.rowcount == 1
    if not completed:
        logger.warning(
            "stale lease, discarding result",
            extra={
                "work_item_id": item_id,
                "lease_token": lease_token,
                "error_code": "fenced-out",
            },
        )
    return completed
