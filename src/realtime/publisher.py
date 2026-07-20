"""Thin Redis-transport seam (API-05/API-08, D-07/D-11/D-18/D-19/D-23) --
the ONLY module that talks Redis on behalf of `src/queue/worker.py` and
`src/queue/reaper.py`'s call sites.

`src/queue/claims.py`/`src/queue/finalize.py` stay Redis-agnostic (RESEARCH.md
Anti-Pattern) -- this module is imported by their *callers*, never by them.

Two guarantees, deliberately different (D-19):

- `publish_progress` is an ephemeral, content-free wakeup (SC#2/D-07): a
  `PUBLISH` of the literal `"1"` to `progress:{job_id}`, carrying no count
  and no job state -- every count is recomputed from Postgres by the SSE
  handler (Plan 07). A dropped `PUBLISH` self-heals via re-snapshot (D-12),
  so a raised redis error here is caught, logged, and never propagated --
  never a reason to crash the worker/reaper loop (T-04-19).
- `xadd_webhook_event` is durable (D-19): an `XADD` to `webhooks:deliver`.
  Unlike `publish_progress`, a genuine `XADD` failure is NOT swallowed here
  -- the caller (worker.py's finalize call site) decides how to log/handle
  it, since losing a completion event silently is a worse failure mode than
  losing a progress tick.

`build_webhook_payload` is the D-23 payload builder: `count_by_status()`
(the same function every SSE snapshot and `GET /jobs/{id}` reads, so the
webhook agrees with both by construction) plus one bound-parameter
`job_runs` read for `engine`/`duration`/`reported_count`/`degraded`. The
payload is unsigned in v1 (HMAC is v2, DEL-01).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import redis

from src.common.logging import get_logger
from src.queue.finalize import count_by_status

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

logger = get_logger(__name__)

_JOB_RUN_LOOKUP_SQL = """
SELECT engine, duration_seconds, reported_count, degraded
FROM job_runs
WHERE job_id = %(job_id)s
"""


def publish_progress(redis_client, job_id: int) -> None:
    """Fire-and-forget content-free wakeup nudge (SC#2 -- no count travels
    through Redis). A raised redis error is caught, logged, and swallowed
    -- the SSE handler self-heals on its next (re)connect snapshot (D-12),
    so a dropped nudge is never a correctness bug, only a slightly stale UI.
    """
    try:
        redis_client.publish(f"progress:{job_id}", "1")
    except redis.RedisError as exc:
        logger.warning(
            "progress nudge publish failed -- SSE self-heals via re-snapshot (D-12)",
            extra={"job_id": job_id, "error_code": type(exc).__name__},
        )


def xadd_webhook_event(redis_client, payload: dict) -> None:
    """Durable completion event (D-19) -- an `XADD` to `webhooks:deliver`.

    All values are stringified (`redis-py` Stream fields are flat
    `str -> str`). Deliberately does NOT swallow its own error the same way
    `publish_progress` does -- a lost completion event is worse than a lost
    progress tick; the caller (worker.py's finalize call site) decides how
    to log/handle a genuine `XADD` failure without crashing the worker loop.
    """
    redis_client.xadd("webhooks:deliver", {k: str(v) for k, v in payload.items()})


def build_webhook_payload(pool: "ConnectionPool", job_id: int) -> dict:
    """The D-23 completion-event shape: `count_by_status()` (the same
    counts every SSE snapshot and `GET /jobs/{id}` read) plus one bound
    `job_runs` read for the run summary. Payload is unsigned in v1 (DEL-01).
    """
    counts = count_by_status(pool, job_id)
    with pool.connection() as conn:
        row = conn.execute(_JOB_RUN_LOOKUP_SQL, {"job_id": job_id}).fetchone()
    engine, duration_seconds, reported_count, degraded = row
    return {
        "job_id": job_id,
        "status": "degraded" if degraded else "completed",
        "counts": counts,
        "reported_vs_collected": {"reported": reported_count, "collected": counts["done"]},
        "engine": engine,
        "duration": duration_seconds,
    }
