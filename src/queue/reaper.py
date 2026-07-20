"""Dedicated reaper (QUEUE-03, D-05/D-07): a standalone polling process that
requeues `work_items` whose lease expired, recovering crashed workers.

`reap_stale_claims` runs the idempotent `_REAP_SQL`: any `status='claimed'`
row with `lease_expires_at < now()` is requeued to `pending` (lease
cleared, `retry_count` bumped) -- or, once `retry_count` reaches
`max_attempts`, straight to terminal `failed` -- sharing the same retry
budget `claims.fail_item_retryable` uses (RESEARCH.md Assumptions Log A2),
so a chronically-crashing item still reaches a terminal state instead of
being reaped forever (threat T-03-02). A reaped row's *prior* `claimed_by`
is captured before it is cleared (via a `WITH stale AS (...)` CTE, since a
plain `UPDATE ... RETURNING claimed_by` would return the column's *new*
(NULL) value, not the value being overwritten) -- the reaper's re-claim
mints a strictly higher `lease_token` than the zombie's, fencing its stale
completion out at 0 rows (D-06, proven in `tests/test_crash_recovery.py`).

This module is meant to run as its own OS process/container
(`python -m src.queue.reaper`), never sharing a `psycopg_pool.ConnectionPool`
object across a process boundary with the worker pool (RESEARCH.md Common
Pitfalls) -- `main()` builds its own small pool (`min=1`/`max=2`, RESEARCH.md
Q5) via `build_pool()`'s override parameters, not by changing
`src/data/pool.py`'s defaults.

All values are bound via psycopg parameters (`%(name)s`) -- no f-string or
`.format()`-built SQL anywhere in this module (threat T-03-05, V5). Every
table/column identifier is static. Reap logs carry only `case_id`/prior
`claimed_by`/new `retry_count` -- never PII (threat T-03-04, V7).
"""

from __future__ import annotations

import argparse
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import redis as redis_module

from src.common.logging import get_logger
from src.data.pool import build_pool
from src.realtime.publisher import publish_progress

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

logger = get_logger(__name__)

# The reaper is its own OS process (never the 4/12-sized worker pool's
# object) -- one lightweight sweep per poll cycle, no internal concurrency
# to size for (RESEARCH.md Q5 / Common Pitfalls).
_REAPER_MIN_SIZE = 1
_REAPER_MAX_SIZE = 2

_DEFAULT_POLL_INTERVAL_SECONDS = 7.0

# ---------------------------------------------------------------------------
# SQL constant
# ---------------------------------------------------------------------------

# A `WITH stale AS (...)` CTE, not RESEARCH.md's bare single-statement
# sample -- see module docstring: capturing `claimed_by` *before* the UPDATE
# clears it is required to satisfy "prior claimed_by" (this plan's own
# must_haves and the log call below); a plain `UPDATE ... RETURNING
# claimed_by` would return the post-update NULL, not the zombie worker's id.
_REAP_SQL = """
WITH stale AS (
    SELECT id, case_id, claimed_by AS prior_claimed_by
    FROM work_items
    WHERE status = 'claimed' AND lease_expires_at < now()
)
UPDATE work_items wi
SET status = CASE WHEN wi.retry_count < %(max_attempts)s THEN 'pending' ELSE 'failed' END,
    claimed_by = NULL,
    lease_token = NULL,
    lease_expires_at = NULL,
    retry_count = wi.retry_count + 1,
    last_error = COALESCE(wi.last_error, 'reaped: lease expired')
FROM stale
WHERE wi.id = stale.id
RETURNING wi.id, wi.case_id, stale.prior_claimed_by, wi.retry_count, wi.job_id
"""


@dataclass(frozen=True)
class ReapedItem:
    """One row the reaper just recovered: enough to log without PII.

    `job_id` (Plan 04-06, API-05) targets the per-job progress channel the
    reaper's own `main()` nudges after every sweep -- an additive field, not
    a signature change to any Phase-3 transition/finalize function."""

    id: int
    case_id: str
    claimed_by: str | None
    retry_count: int
    job_id: int


def reap_stale_claims(pool: "ConnectionPool", max_attempts: int = 5) -> list[ReapedItem]:
    """Requeue every `claimed` row whose lease has expired.

    Own short transaction (`pool.connection()` commits on exit) -- idempotent
    (a second immediate call reaps nothing, since a just-requeued row is no
    longer `status='claimed'`). Returns `[]` when nothing is stale. A row at
    `retry_count >= max_attempts` goes straight to terminal `failed` instead
    of being reaped again (A2 shared budget, threat T-03-02).
    """
    with pool.connection() as conn:
        rows = conn.execute(_REAP_SQL, {"max_attempts": max_attempts}).fetchall()

    reaped = [
        ReapedItem(id=row[0], case_id=row[1], claimed_by=row[2], retry_count=row[3], job_id=row[4])
        for row in rows
    ]
    for item in reaped:
        terminal = item.retry_count >= max_attempts
        logger.warning(
            "reaped stale claim" + (" -- budget exhausted, terminal" if terminal else ""),
            extra={
                "case_id": item.case_id,
                "claimed_by": item.claimed_by,
                "retry_count": item.retry_count,
            },
        )
    return reaped


def main(argv: list[str] | None = None) -> None:
    """CLI entry point: build the reaper's own small pool, poll forever.

    Runnable as `python -m src.queue.reaper [--poll-interval 7] [--lease-ttl 90]
    [--max-attempts 5]`. `--lease-ttl` mirrors the worker pool's own
    `claim_next(lease_ttl_seconds=...)` setting for operator visibility
    (documenting what "expired" means at claim time); the reaper's own sweep
    needs no TTL value itself -- it only compares each row's already-stamped
    `lease_expires_at` against `now()`.
    """
    arg_parser = argparse.ArgumentParser(
        description="Poll for and requeue work_items whose lease expired (QUEUE-03)."
    )
    arg_parser.add_argument(
        "--poll-interval",
        type=float,
        default=_DEFAULT_POLL_INTERVAL_SECONDS,
        help=f"Seconds between sweeps (default: {_DEFAULT_POLL_INTERVAL_SECONDS}).",
    )
    arg_parser.add_argument(
        "--lease-ttl",
        type=int,
        default=90,
        help="Informational: the worker pool's lease TTL in seconds (default: 90).",
    )
    arg_parser.add_argument(
        "--max-attempts",
        type=int,
        default=5,
        help="Shared retry budget with claims.fail_item_retryable (default: 5).",
    )
    args = arg_parser.parse_args(argv)

    dsn = os.environ.get("DATABASE_URL")
    pool = build_pool(dsn=dsn, min_size=_REAPER_MIN_SIZE, max_size=_REAPER_MAX_SIZE)
    # Mirrors worker.py::main()'s own redis client construction -- the
    # reaper previously held no Redis client at all (Plan 04-06, API-05).
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    redis_client = redis_module.Redis.from_url(redis_url, decode_responses=True)
    logger.info(
        "reaper starting",
        extra={
            "poll_interval": args.poll_interval,
            "lease_ttl": args.lease_ttl,
            "max_attempts": args.max_attempts,
        },
    )
    try:
        while True:
            reaped = reap_stale_claims(pool, max_attempts=args.max_attempts)
            for item in reaped:
                publish_progress(redis_client, item.job_id)
            time.sleep(args.poll_interval)
    finally:
        redis_client.close()
        pool.close()


if __name__ == "__main__":
    main()
