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

Auth rides a header-carried, `sse`-scoped ticket (`Authorization: Bearer
...`), minted by `POST /sse-token` and consumed here via
`Depends(get_current_user_sse)` (D-22, Phase 09/SSEH-01/SSEH-02) -- the
retired query-parameter auth path no longer exists. The ticket is decoded
via the exact same pinned-algorithm `decode_access_token` path the general
bearer flow uses (T-04-01), differing only by `required_scope=SSE_SCOPE`
-- no separate, weaker decode. The route logs only the plain events path;
no credential ever appears in a URL or in this log line (T-04-03).

Reconnect is stateless (D-12): every (re)connect re-emits a fresh snapshot,
so a dropped connection self-heals with no `Last-Event-ID` bookkeeping.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import anyio
import redis.asyncio as aioredis
from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from fastapi.sse import EventSourceResponse, ServerSentEvent

from src.api.deps import get_current_user_sse, get_pool, get_redis_url
from src.common.logging import get_logger
from src.queue.finalize import count_by_status

logger = get_logger(__name__)
router = APIRouter()

# ~30s: comfortably inside EventSourceResponse's own ~15s ping cadence, so a
# None (timeout) return from get_message just loops back -- the native
# keepalive comment is what actually holds the connection open (D-09).
_PUBSUB_POLL_TIMEOUT = 30.0

# migrations/0005_create_jobs.sql CHECKs status IN
# ('queued', 'running', 'completed', 'degraded'); finalize.py sets the last
# two, and consumer.py sets 'degraded' on a failed discovery.
_TERMINAL_JOB_STATUSES = frozenset({"completed", "degraded"})

_JOB_STATUS_SQL = "SELECT status FROM jobs WHERE id = %(job_id)s"


def _read_state(pool, job_id: int) -> tuple[dict[str, int], str | None]:
    """One trip for both halves of the terminal decision: the work_item
    counts and the job's own lifecycle status."""
    counts = count_by_status(pool, job_id)
    with pool.connection() as conn:
        row = conn.execute(_JOB_STATUS_SQL, {"job_id": job_id}).fetchone()
    return counts, (row[0] if row else None)


def _snapshot_event(counts: dict[str, int], job_status: str | None) -> tuple[ServerSentEvent, bool]:
    """Build the D-10 status-count-bucket payload + a Postgres-derived
    terminal flag (D-11) for one `count_by_status()` snapshot.

    Terminal-ness cannot be read off the counts alone. A just-submitted job
    has no `work_items` yet -- the consumer seeds them asynchronously -- so
    all four counts are 0 and a bare `pending == 0 and claimed == 0` test
    reports "finished" before the job has done anything, closing the stream
    ~1s before the first real item appears (UAT G-05-2: the live progress bar
    never rendered for any new job). So terminal requires EITHER the job's own
    authoritative lifecycle status -- which `finalize()` sets, and which also
    covers a legitimate zero-case run -- OR settled counts that actually
    account for at least one item. Both signals are Postgres-derived, so D-11
    ("never asserted by a Redis message") still holds.
    """
    settled = counts["pending"] == 0 and counts["claimed"] == 0
    seeded = (counts["done"] + counts["failed"]) > 0
    terminal = job_status in _TERMINAL_JOB_STATUSES or (settled and seeded)
    return ServerSentEvent(data={**counts, "terminal": terminal}, event="progress"), terminal


async def _job_progress_events(job_id: int, pool, redis_url: str) -> AsyncIterator[ServerSentEvent]:
    # One try/finally spans the WHOLE body, including the connect snapshot and
    # the terminal-on-first-snapshot exit below. An earlier shape returned from
    # the terminal path before the `try:` was entered, so a stream that was
    # already finished when the browser opened it logged a connect and could
    # never log a disconnect -- nothing leaked, but the connect/disconnect pair
    # D-30 is graded on silently stopped balancing, which is indistinguishable
    # from a real leak when you are grepping logs.
    #
    # Both resources start as None and are created inside the try, so the
    # cleanup below is correct at every point the generator can be torn down --
    # including before either object exists.
    redis_client: aioredis.Redis | None = None
    pubsub = None
    try:
        counts, job_status = await run_in_threadpool(_read_state, pool, job_id)
        event, terminal = _snapshot_event(counts, job_status)
        yield event
        if terminal:
            return

        # Per-request client (Pitfall #2 fallback -- no shared app.state async
        # redis client exists yet). Held in the enclosing scope, not an
        # `async with`, so exactly ONE cleanup site owns its release.
        redis_client = aioredis.from_url(redis_url)
        pubsub = redis_client.pubsub()
        await pubsub.subscribe(f"progress:{job_id}")
        while True:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=_PUBSUB_POLL_TIMEOUT
            )
            if message is None:
                # No nudge within the poll window -- EventSourceResponse's
                # own ~15s ping keeps the connection alive; just re-poll.
                continue
            counts, job_status = await run_in_threadpool(_read_state, pool, job_id)
            event, terminal = _snapshot_event(counts, job_status)
            yield event
            if terminal:
                return
    finally:
        # SHIELDED, and that shield is load-bearing -- do not remove it.
        #
        # When the browser goes away, this generator is not closed politely: it
        # is CANCELLED. FastAPI's SSE routing runs it as a task inside an anyio
        # task group and tears that group down with `cancel_scope.cancel()`
        # (fastapi/routing.py). anyio then re-delivers cancellation at EVERY
        # checkpoint for as long as the scope stays cancelled -- so an
        # unshielded `await` in here does not clean anything up, it just raises
        # `CancelledError` again. That is exactly what shipped: this block was
        # entered on every real disconnect, its first `await` raised, the Redis
        # client was never actually closed, and the log line below was
        # unreachable -- 7 `SSE connect` records with 0 `SSE disconnect` in the
        # live stack, which is what blocked plan 09-07's walkthrough.
        #
        # `anyio.CancelScope(shield=True)` is the fix. `asyncio.shield()` is NOT
        # a substitute: it keeps the inner coroutine alive as a detached task
        # but the awaiting `finally` still raises, so the release would stop
        # being observable all over again.
        #
        # Both closes are bounded and local: `PubSub.aclose()` disconnects with
        # `nowait=True` on purpose (redis-py #3941) and `Redis.aclose()` ends in
        # `ConnectionPool.disconnect(inuse_connections=True)` -- neither waits on
        # a server round-trip, so shielding them cannot stall request teardown.
        with anyio.CancelScope(shield=True):
            if pubsub is not None:
                await pubsub.aclose()
            if redis_client is not None:
                await redis_client.aclose()
        # D-30 (Phase 09): the only server-side observable proving this
        # generator's redis client was actually released -- paired with
        # the "SSE connect" record below, this is what plan 09-07's
        # blocking walkthrough greps for (every connect has a disconnect).
        # It stays AFTER the closes on purpose: logging first would make the
        # symptom disappear while leaving the leak, and would turn that
        # walkthrough into a false pass.
        logger.info("SSE disconnect", extra={"job_id": job_id})


@router.get("/jobs/{job_id}/events", response_class=EventSourceResponse)
async def job_events(
    job_id: int,
    user: dict = Depends(get_current_user_sse),
    pool=Depends(get_pool),
    redis_url: str = Depends(get_redis_url),
) -> AsyncIterator[ServerSentEvent]:
    logger.info(
        "SSE connect",
        extra={"job_id": job_id, "path": f"/jobs/{job_id}/events", "user": user["sub"]},
    )
    async for event in _job_progress_events(job_id, pool, redis_url):
        yield event
