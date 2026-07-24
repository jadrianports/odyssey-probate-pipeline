"""Webhook delivery consumer (API-08, D-18/D-19/D-20/D-21/D-22/D-23): a
lifespan-managed `asyncio` background task started by `src/api/main.py`'s
`lifespan`.

Reads Plan 06's durable `webhooks:deliver` Stream (`src/realtime/publisher.py
::xadd_webhook_event`) via a dedicated consumer group -- `webhook-delivery`,
separate from `jobs:discover`'s `discoverers` group (D-20) -- POSTs each
completion event to the single env `WEBHOOK_URL` via `httpx.AsyncClient`
wrapped in bounded `tenacity` retries, and `XACK`s only after a successful
2xx response (D-18). An exhausted delivery is left unacked (parked): the
event stays in the group's Pending Entries List for `src/webhook/recovery.py`
's `XAUTOCLAIM` sweep to reclaim later (D-22) -- never retried forever, never
silently dropped.

`WEBHOOK_URL` unset is a deliberate, logged no-op (D-21): there is no
per-job request-supplied destination anywhere in this module (that SSRF
surface is rejected), so an unset URL means no group is created and no
loop runs -- `docker compose up` with no webhook configured still boots
cleanly.

Mirrors `src/queue/reaper.py`'s "sweep, log, never raise, never crash the
loop" discipline (T-04-19): every `except` clause here names a specific
exception type (`httpx.HTTPStatusError`, `httpx.TransportError`,
`redis.exceptions.RedisError`) -- never bare `Exception` -- so a bad
destination or a transient Redis hiccup degrades a single message, not the
whole background task. `asyncio.CancelledError` on shutdown is left to
propagate after the `finally` cleanup runs (normal control flow, not an
error to swallow).

The payload is posted exactly as read off the Stream (D-23's field set,
already stringified by `xadd_webhook_event`) and never mutated here. Each
delivery attempt is HMAC-signed fresh, immediately before that attempt's
POST (D-01/D-02): `_deliver` serializes the payload once, takes a current
timestamp, and builds an `X-Odyssey-Signature` header via
`src.webhook.signing.build_signature_header` -- so a parked entry that
XAUTOCLAIM redelivers minutes-to-hours later still signs with a
currently-valid timestamp, and the signed bytes are always the exact bytes
on the wire (D-03).
"""

from __future__ import annotations

import asyncio
import json
import os
import time

import httpx
import redis as redis_module
import redis.asyncio as aioredis
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.common.logging import get_logger
from src.webhook.signing import build_signature_header

logger = get_logger(__name__)

# Own stream + own consumer group -- deliberately never `jobs:discover` /
# `discoverers` (D-20). One consumer name per API process (mirrors
# `src/queue/consumer.py::CONSUMER_NAME`'s pid-suffixed shape).
STREAM = "webhooks:deliver"
GROUP = "webhook-delivery"
CONSUMER = f"api-{os.getpid()}"

# Per-attempt HTTP timeout ~5-10s (D-22) so a hung destination fails fast
# into the backoff path instead of stalling the whole consumer loop.
_DELIVER_TIMEOUT_SECONDS = 10.0

# XREADGROUP's own blocking window -- also the granularity at which the
# loop notices `stop.is_set()` (RESEARCH.md Pattern 4).
_XREADGROUP_BLOCK_MS = 5000

# redis-py's async `Connection` defaults `socket_timeout` to 5s regardless
# of any command-level `block=` argument -- a blocking XREADGROUP whose
# `block` sits at or above that client-side read timeout races the
# server's own BLOCK deadline and can raise a spurious
# `redis.exceptions.TimeoutError` on a perfectly normal idle poll (proven
# empirically: `block=5000` against the redis-py 8.0.1 default reliably
# timed out client-side before the server's own null reply). Sized with
# margin over `_XREADGROUP_BLOCK_MS` so the server's BLOCK deadline always
# wins.
_SOCKET_TIMEOUT_SECONDS = (_XREADGROUP_BLOCK_MS / 1000) + 5.0

# A periodic XAUTOCLAIM sweep interleaved into the same loop (RESEARCH.md
# Pattern 4 "a second periodic task (or the same loop, interleaved)") --
# roughly every 30s at the default 5s block window.
_SWEEP_EVERY_N_LOOPS = 6
_SWEEP_MIN_IDLE_MS = 60_000


@retry(
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, min=1, max=15),
    retry=retry_if_exception_type((httpx.HTTPStatusError, httpx.TransportError)),
    reraise=True,
)
async def _deliver(client: httpx.AsyncClient, url: str, payload: dict) -> None:
    """POST `payload` to `url`; raise on a non-2xx status or transport
    failure after the bounded retry budget is exhausted (D-22). Never
    swallows -- the caller decides whether to XACK (success) or park
    (exhaustion).

    Signs fresh on every call (D-02): a tenacity retry re-invokes this whole
    function, and a later XAUTOCLAIM redelivery calls it again too, so each
    attempt gets its own currently-valid timestamp rather than reusing one
    computed at enqueue time. The payload is serialized exactly once
    (`body`) and those same bytes are both signed and sent via `content=`
    (D-03) -- never `json=`, which would let httpx re-serialize the payload
    independently of what was signed.
    """
    body = json.dumps(payload).encode()
    timestamp = int(time.time())
    signature_header = build_signature_header(timestamp, body)
    resp = await client.post(
        url,
        content=body,
        headers={"Content-Type": "application/json", "X-Odyssey-Signature": signature_header},
        timeout=httpx.Timeout(_DELIVER_TIMEOUT_SECONDS),
    )
    resp.raise_for_status()


async def _ensure_group(r: "aioredis.Redis") -> None:
    """Create the `webhook-delivery` group on `webhooks:deliver`,
    idempotently. `id="0"` (not the default `"$"`) so a group created after
    events already exist still sees them (mirrors
    `src/queue/consumer.py::ensure_group`). A `BUSYGROUP` response (group
    already exists) is swallowed; any other `ResponseError` propagates.
    """
    try:
        await r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except redis_module.exceptions.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def _handle_message(
    r: "aioredis.Redis",
    client: httpx.AsyncClient,
    webhook_url: str,
    message_id: str,
    fields: dict,
) -> None:
    """Deliver one Stream entry and `XACK` on success; leave it pending on
    an exhausted delivery or a failed `XACK` (D-22) -- never raises out of
    this function. No PII is logged, only `job_id`/`status`/`error_code`.
    """
    payload = dict(fields)
    try:
        await _deliver(client, webhook_url, payload)
    except (httpx.HTTPStatusError, httpx.TransportError) as exc:
        logger.warning(
            "webhook delivery exhausted -- leaving unacked for XAUTOCLAIM recovery (D-22)",
            extra={
                "job_id": payload.get("job_id"),
                "status": payload.get("status"),
                "error_code": type(exc).__name__,
            },
        )
        return

    try:
        await r.xack(STREAM, GROUP, message_id)
    except redis_module.exceptions.RedisError as exc:
        logger.warning(
            "webhook XACK failed after a successful delivery -- entry may redeliver "
            "(at-least-once, D-19)",
            extra={"job_id": payload.get("job_id"), "error_code": type(exc).__name__},
        )


async def consume_webhooks(redis_url: str, webhook_url: str | None, stop: asyncio.Event) -> None:
    """Lifespan-managed background loop (D-18): reads `webhooks:deliver` via
    `XREADGROUP`, delivers via `httpx.AsyncClient`, `XACK`s on success, and
    interleaves a periodic `XAUTOCLAIM` sweep. Returns immediately -- no
    group created, no loop entered -- when `webhook_url` is falsy (D-21).
    """
    if not webhook_url:
        logger.info("WEBHOOK_URL unset -- webhook delivery disabled (D-21 no-op)")
        return

    # Deferred import: `src/webhook/recovery.py` imports STREAM/GROUP/
    # CONSUMER/_deliver from this module at its own module-load time, so
    # importing it back at this module's top level would be circular.
    # Deferring the import to call time (after this module has finished
    # executing, since `consume_webhooks` only runs later) breaks the cycle.
    from src.webhook.recovery import sweep

    r = aioredis.from_url(
        redis_url, decode_responses=True, socket_timeout=_SOCKET_TIMEOUT_SECONDS
    )
    loop_count = 0
    try:
        await _ensure_group(r)
        async with httpx.AsyncClient() as client:
            while not stop.is_set():
                try:
                    entries = await r.xreadgroup(
                        GROUP, CONSUMER, {STREAM: ">"}, count=10, block=_XREADGROUP_BLOCK_MS
                    )
                except redis_module.exceptions.RedisError as exc:
                    logger.warning(
                        "webhook XREADGROUP failed -- retrying next loop",
                        extra={"error_code": type(exc).__name__},
                    )
                    continue

                for _stream_name, messages in entries or []:
                    for message_id, fields in messages:
                        await _handle_message(r, client, webhook_url, message_id, fields)

                loop_count += 1
                if loop_count % _SWEEP_EVERY_N_LOOPS == 0:
                    await sweep(r, client, webhook_url, min_idle_ms=_SWEEP_MIN_IDLE_MS)
    except asyncio.CancelledError:
        logger.info("webhook consumer stopping (cancelled)")
        raise
    finally:
        await r.aclose()
