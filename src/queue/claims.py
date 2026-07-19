"""Postgres claim/complete/fail/requeue state machine (QUEUE-02, QUEUE-04,
QUEUE-07, QUEUE-08) -- the durable, provable core of the worker pool.

`claim_next` uses `FOR NO KEY UPDATE ... SKIP LOCKED` (D-05) to hand a
`pending`, `available_at <= now()` row to exactly one caller, stamping a
fresh monotonic `lease_token` (`nextval('work_item_lease_seq')`, D-06) and a
`lease_expires_at` TTL, then commits -- the row lock is released the instant
`claim_next` returns, before any HTTP work happens (QUEUE-02). Every
transition *out of* `claimed` (`complete_item`, `fail_item_retryable`,
`fail_item_terminal`) carries `AND lease_token = %(lease_token)s AND
status = 'claimed'` in its `WHERE` clause -- a resurrected zombie worker
racing a reaper-reassigned item is fenced out at 0 rows, never raises
(QUEUE-04, D-06). `fail_item_retryable` requeues to `pending` with an
exponential+jitter `available_at` backoff while under the retry budget,
else lands terminal `failed` carrying `last_error`/`retry_count` (QUEUE-07,
D-08/D-09/D-10). `fail_item_terminal` skips the budget check entirely for
parser-drift/incomplete-case failures (D-09). `requeue_item` (QUEUE-08,
D-11) resets a `failed` row to a fresh retry budget while preserving
`last_error` for the operator UI.

All values are bound via psycopg parameters (`%(name)s`) -- no f-string or
`.format()`-built SQL anywhere in this module (threat T-03-05, V5). Every
table/column identifier is static.
"""

from __future__ import annotations

import random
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

_FAIL_RETRYABLE_SQL = """
UPDATE work_items
SET status = CASE WHEN retry_count < %(max_attempts)s THEN 'pending' ELSE 'failed' END,
    claimed_by = NULL,
    lease_token = NULL,
    lease_expires_at = NULL,
    available_at = CASE
        WHEN retry_count < %(max_attempts)s
        THEN now() + (%(backoff_seconds)s || ' seconds')::interval
        ELSE available_at
    END,
    retry_count = retry_count + 1,
    last_error = %(error)s
WHERE id = %(id)s AND lease_token = %(lease_token)s AND status = 'claimed'
"""

_FAIL_TERMINAL_SQL = """
UPDATE work_items
SET status = 'failed',
    claimed_by = NULL, lease_token = NULL, lease_expires_at = NULL,
    last_error = %(error)s
WHERE id = %(id)s AND lease_token = %(lease_token)s AND status = 'claimed'
"""

_REQUEUE_SQL = """
UPDATE work_items
SET status = 'pending',
    retry_count = 0,
    requeue_count = requeue_count + 1,
    available_at = now(),
    claimed_by = NULL, lease_token = NULL, lease_expires_at = NULL
WHERE id = %(id)s AND status = 'failed'
"""

# Auxiliary lookup (not one of the fenced state-transition statements above):
# fail_item_retryable needs the item's *current* retry_count in Python before
# it can compute backoff_seconds(current_retry) to bind as %(backoff_seconds)s
# -- the CASE branches inside _FAIL_RETRYABLE_SQL compare against the stored
# column directly, but the Python-side backoff value has to be precomputed.
# Scoped by the same lease_token/status='claimed' fence as every other
# transition, so a stale caller sees no row here either.
_FAIL_LOOKUP_SQL = """
SELECT case_id, job_id, retry_count
FROM work_items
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


def backoff_seconds(
    retry_count: int,
    base: float = 2.0,
    factor: float = 2.0,
    cap: float = 30.0,
    jitter: float = 1.0,
) -> float:
    """D-10 backoff policy: exponential (base=2s, factor=2x per attempt),
    capped at 30s, plus bounded uniform jitter in `[0, jitter]` seconds.

    Non-negative, non-decreasing in `retry_count` (ignoring jitter), and
    never exceeds `cap + jitter`. Constants are planner's discretion within
    D-10's policy envelope (exponential + jitter, capped, ~5 attempts).
    """
    delay = min(cap, base * (factor**retry_count))
    return delay + random.uniform(0.0, jitter)


def fail_item_retryable(
    pool: "ConnectionPool",
    item_id: int,
    lease_token: int,
    error: object,
    max_attempts: int = 5,
) -> bool:
    """Requeue to `pending` with a backoff `available_at` while under the
    retry budget (`retry_count < max_attempts`); at budget exhaustion,
    transitions straight to terminal `failed` carrying `last_error` and the
    final `retry_count` (QUEUE-07, D-08/D-09/D-10). Fenced by
    `lease_token`/`status='claimed'`; a stale token affects 0 rows and is
    logged, never raised.

    `error` is typically a `src.sources.odyssey.errors.OdysseyError`
    (`BlockedError`) carrying `case_id`/`error_code` for the no-PII log
    record; a plain exception or string is also accepted.
    """
    error_code = getattr(error, "error_code", type(error).__name__)
    error_case_id = getattr(error, "case_id", None)

    with pool.connection() as conn:
        row = conn.execute(
            _FAIL_LOOKUP_SQL, {"id": item_id, "lease_token": lease_token}
        ).fetchone()
        if row is None:
            applied = False
            job_id = case_id = retry_count = None
        else:
            case_id, job_id, retry_count = row
            backoff = backoff_seconds(retry_count)
            cur = conn.execute(
                _FAIL_RETRYABLE_SQL,
                {
                    "id": item_id,
                    "lease_token": lease_token,
                    "max_attempts": max_attempts,
                    "backoff_seconds": backoff,
                    "error": str(error),
                },
            )
            applied = cur.rowcount == 1

    if applied:
        terminal = retry_count >= max_attempts
        logger.warning(
            "item failed (retryable)" + (" -- budget exhausted, terminal" if terminal else ""),
            extra={
                "job_id": job_id,
                "case_id": error_case_id or case_id,
                "error_code": error_code,
                "retry_count": retry_count + 1,
            },
        )
    else:
        logger.warning(
            "stale lease, discarding failure report",
            extra={
                "work_item_id": item_id,
                "lease_token": lease_token,
                "error_code": "fenced-out",
            },
        )
    return applied


def requeue_item(pool: "ConnectionPool", item_id: int) -> bool:
    """Operator requeue (QUEUE-08, D-11): resets a `failed` row to a fresh
    retry budget (`retry_count=0`, `available_at=now()`, lease cleared,
    `requeue_count` bumped), preserving `last_error` for the UI. A no-op
    (0 rows, `False`) on a claimed/done/absent id -- never an error.
    """
    with pool.connection() as conn:
        cur = conn.execute(_REQUEUE_SQL, {"id": item_id})
        return cur.rowcount == 1


def fail_item_terminal(
    pool: "ConnectionPool", item_id: int, lease_token: int, error: object
) -> bool:
    """Transition straight to terminal `failed`, no retry-budget check
    (D-09: parser-drift/incomplete-case). Fenced; a stale token affects 0
    rows and is logged, never raised.
    """
    error_code = getattr(error, "error_code", type(error).__name__)
    case_id = getattr(error, "case_id", None)

    with pool.connection() as conn:
        cur = conn.execute(
            _FAIL_TERMINAL_SQL,
            {"id": item_id, "lease_token": lease_token, "error": str(error)},
        )
        applied = cur.rowcount == 1

    if applied:
        logger.warning(
            "item failed (terminal)",
            extra={"case_id": case_id, "error_code": error_code, "work_item_id": item_id},
        )
    else:
        logger.warning(
            "stale lease, discarding failure report",
            extra={
                "work_item_id": item_id,
                "lease_token": lease_token,
                "error_code": "fenced-out",
            },
        )
    return applied
