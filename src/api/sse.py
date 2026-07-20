"""Owns `GET /jobs/{job_id}/events` (API-05, SC#2).

Snapshot-then-live over native `fastapi.sse` (`EventSourceResponse`/
`ServerSentEvent` -- no third-party SSE package, no hand-rolled
`text/event-stream` framing or heartbeat timer; `EventSourceResponse`'s own
~15s keepalive comment satisfies D-09 for free).

Every emitted count comes from `count_by_status()` (Postgres) -- on connect,
and again on every nudge from the per-job `progress:{job_id}` channel Plan 06
already publishes to. The Redis pub/sub message itself carries no data (D-07):
it is only a wakeup signal to re-read Postgres. Terminal-ness is likewise
derived from the Postgres counts (`pending == 0 and claimed == 0`), never
asserted by a Redis message (D-11) -- a nudge only ever triggers a recompute.

Auth rides a redacted query-param token (`?token=...`) since the browser's
native `EventSource` cannot set an `Authorization` header (D-05); the token
is decoded via the exact same pinned-algorithm `decode_access_token` path
the bearer-header flow uses (T-04-01) -- no separate, weaker decode. The
route logs only a redacted path, never the raw token (T-04-03).

Reconnect is stateless (D-12): every (re)connect re-emits a fresh snapshot,
so a dropped connection self-heals with no `Last-Event-ID` bookkeeping.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from fastapi.sse import EventSourceResponse, ServerSentEvent

from src.api.deps import get_current_user_from_query, get_pool, get_redis_url
from src.common.logging import get_logger
from src.queue.finalize import count_by_status

logger = get_logger(__name__)
router = APIRouter()

# ~30s: comfortably inside EventSourceResponse's own ~15s ping cadence, so a
# None (timeout) return from get_message just loops back -- the native
# keepalive comment is what actually holds the connection open (D-09).
_PUBSUB_POLL_TIMEOUT = 30.0


def _snapshot_event(counts: dict[str, int]) -> tuple[ServerSentEvent, bool]:
    """Build the D-10 status-count-bucket payload + a Postgres-derived
    terminal flag (D-11) for one `count_by_status()` snapshot."""
    terminal = counts["pending"] == 0 and counts["claimed"] == 0
    return ServerSentEvent(data={**counts, "terminal": terminal}, event="progress"), terminal


async def _job_progress_events(job_id: int, pool, redis_url: str) -> AsyncIterator[ServerSentEvent]:
    counts = await run_in_threadpool(count_by_status, pool, job_id)
    event, terminal = _snapshot_event(counts)
    yield event
    if terminal:
        return

    redis_client = aioredis.from_url(redis_url)
    try:
        async with redis_client.pubsub() as pubsub:
            await pubsub.subscribe(f"progress:{job_id}")
            while True:
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=_PUBSUB_POLL_TIMEOUT
                )
                if message is None:
                    # No nudge within the poll window -- EventSourceResponse's
                    # own ~15s ping keeps the connection alive; just re-poll.
                    continue
                counts = await run_in_threadpool(count_by_status, pool, job_id)
                event, terminal = _snapshot_event(counts)
                yield event
                if terminal:
                    return
    finally:
        # Per-request client (Pitfall #2 fallback -- no shared app.state
        # async redis client exists yet) -- always closed, including on
        # client-disconnect cancellation, so no connection ever leaks.
        await redis_client.aclose()


@router.get("/jobs/{job_id}/events", response_class=EventSourceResponse)
async def job_events(
    job_id: int,
    user: dict = Depends(get_current_user_from_query),
    pool=Depends(get_pool),
    redis_url: str = Depends(get_redis_url),
) -> AsyncIterator[ServerSentEvent]:
    logger.info(
        "SSE connect (path redacted, D-05)",
        extra={"job_id": job_id, "path": f"/jobs/{job_id}/events?token=[REDACTED]", "user": user["sub"]},
    )
    async for event in _job_progress_events(job_id, pool, redis_url):
        yield event
