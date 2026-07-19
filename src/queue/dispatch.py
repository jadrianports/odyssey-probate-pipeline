"""XADD job dispatch CLI + SETNX submission dedup (QUEUE-01, D-02/D-14/D-15).

`dispatch(...)` is the two-phase topology's entry point (D-02): it writes a
`jobs` row (status `queued`, `submitted_at`) BEFORE `XADD`ing a message onto
`jobs:discover`, so a discoverer reclaimed from the Stream's PEL after a
crash (Plan 06) always has a `jobs` row to seed against -- the row can never
be "created after the fact" by a delayed XADD.

Submission idempotency (D-15) is a Redis `SET key value NX` reservation, not
a `GET`-then-`SET` check (RESEARCH.md's Don't Hand-Roll table explicitly
bans that two-round-trip race for exactly this problem): the FIRST caller to
race on `idem:{source}:{date_from}:{date_to}:{overlap_days}` atomically wins
an empty-string placeholder via `SET ... NX`, then inserts the `jobs` row,
`XADD`s, and overwrites the placeholder with the real `job_id` via
`SET ... XX` (only-if-exists, so it never resurrects an expired key). Every
other caller's `SET ... NX` returns `None` (key already reserved) and reads
back whatever value is currently stored -- the real `job_id` in the normal
case, since this CLI has no concurrent-submitter scenario in practice.

The Stream message and the idempotency key carry ONLY `job_id`/`source`/
`date_from`/`date_to`/`overlap_days` -- never case-level data (threat
T-03-04, V7). All Postgres SQL is bound via `%(name)s` placeholders, never
f-string-built (threat T-03-05, V5).
"""

from __future__ import annotations

import argparse
import os
from typing import TYPE_CHECKING

import redis

from src.common.logging import get_logger
from src.data.migrate import run_migrations
from src.data.pool import build_pool

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

logger = get_logger(__name__)

STREAM = "jobs:discover"

# 24h dedup window -- long enough to catch an operator's accidental
# double-submit or a retried CLI invocation, short enough that a genuinely
# new run of the same date range next month is never blocked by it.
_IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60

_JOB_INSERT_SQL = """
INSERT INTO jobs (source, date_from, date_to, overlap_days)
VALUES (%(source)s, %(date_from)s, %(date_to)s, %(overlap_days)s)
RETURNING id
"""


def _idempotency_key(source: str, date_from: str, date_to: str, overlap_days: int) -> str:
    return f"idem:{source}:{date_from}:{date_to}:{overlap_days}"


def dispatch(
    redis_client: "redis.Redis",
    pool: "ConnectionPool",
    source: str,
    date_from: str,
    date_to: str,
    overlap_days: int = 0,
) -> int:
    """Dispatch a discovery job: SETNX idempotency reservation, jobs row, XADD.

    Returns the `job_id` -- either a freshly-inserted one, or the existing
    one from a duplicate (source, date_from, date_to, overlap_days) submitted
    within the dedup window (D-15). A duplicate call issues no second `jobs`
    row and no second Stream entry.
    """
    key = _idempotency_key(source, date_from, date_to, overlap_days)

    reserved = redis_client.set(key, "", nx=True, ex=_IDEMPOTENCY_TTL_SECONDS)
    if not reserved:
        existing = redis_client.get(key)
        logger.info(
            "duplicate job submission, reusing existing job",
            extra={"source": source, "job_id": existing},
        )
        return int(existing)

    with pool.connection() as conn:
        row = conn.execute(
            _JOB_INSERT_SQL,
            {
                "source": source,
                "date_from": date_from,
                "date_to": date_to,
                "overlap_days": overlap_days,
            },
        ).fetchone()
    job_id = row[0]

    redis_client.xadd(
        STREAM,
        {
            "job_id": str(job_id),
            "source": source,
            "date_from": date_from,
            "date_to": date_to,
            "overlap_days": str(overlap_days),
        },
    )
    redis_client.set(key, str(job_id), xx=True, ex=_IDEMPOTENCY_TTL_SECONDS)

    logger.info("job dispatched", extra={"job_id": job_id, "source": source})
    return job_id


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: apply pending migrations, build the pool + Redis
    client, dispatch, print the job_id.

    Runnable as `python -m src.queue.dispatch --source odyssey --date-from
    01/01/2026 --date-to 01/31/2026 [--overlap-days 0]`. This is a Wave-0-gap
    stand-in for the real `POST /jobs` endpoint (Phase 4) -- see
    03-RESEARCH.md's Wave 0 Gaps.
    """
    arg_parser = argparse.ArgumentParser(
        description="Dispatch a discovery job onto jobs:discover (QUEUE-01)."
    )
    arg_parser.add_argument("--source", required=True, help="Source engine name, e.g. odyssey.")
    arg_parser.add_argument("--date-from", required=True, dest="date_from", help="MM/DD/YYYY.")
    arg_parser.add_argument("--date-to", required=True, dest="date_to", help="MM/DD/YYYY.")
    arg_parser.add_argument(
        "--overlap-days",
        type=int,
        default=0,
        dest="overlap_days",
        help="Operator-owned trailing re-scan overlap (D-12, default 0).",
    )
    args = arg_parser.parse_args(argv)

    dsn = os.environ.get("DATABASE_URL")
    run_migrations(dsn=dsn)

    pool = build_pool(dsn=dsn)
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    redis_client = redis.Redis.from_url(redis_url, decode_responses=True)
    try:
        job_id = dispatch(
            redis_client, pool, args.source, args.date_from, args.date_to, args.overlap_days
        )
    finally:
        pool.close()
        redis_client.close()

    print(f"job_id={job_id}")
    return job_id


if __name__ == "__main__":
    main()
