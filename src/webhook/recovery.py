"""`XAUTOCLAIM` stale-pending recovery sweep for the webhook consumer
(D-22): reclaims `webhooks:deliver` entries that were delivered to a
consumer (this process on a prior loop, or a crashed sibling) but never
`XACK`'d within `min_idle_ms`, and re-attempts delivery.

Mirrors `src/queue/reaper.py`'s bounded-call + never-raise sweep shape and
reuses `src/webhook/consumer.py`'s `STREAM`/`GROUP`/`CONSUMER`/
`_handle_message` -- delivery success/failure logging and the XACK-only-
on-success rule live in exactly one place (`_handle_message`), not
duplicated here.

Called periodically from `consume_webhooks`'s own loop (RESEARCH.md
Pattern 4: "a second periodic task (or the same loop, interleaved)") --
one `XAUTOCLAIM` call per invocation, not a full cursor sweep to
exhaustion, since the caller re-invokes this on its own cadence.
"""

from __future__ import annotations

import httpx
import redis.asyncio as aioredis

from src.common.logging import get_logger
from src.webhook.consumer import CONSUMER, GROUP, STREAM, _handle_message

logger = get_logger(__name__)

_SWEEP_CLAIM_COUNT = 10


async def sweep(
    r: "aioredis.Redis",
    client: httpx.AsyncClient,
    webhook_url: str,
    min_idle_ms: int = 60_000,
) -> None:
    """Reclaim entries idle longer than `min_idle_ms` and re-attempt
    delivery via `_handle_message` (deliver -> `XACK` on success, leave
    pending again on exhaustion -- D-22). Never raises: a failed reclaim
    attempt is logged and the next scheduled sweep tries again.
    """
    _next_start, claimed_entries, _deleted_ids = await r.xautoclaim(
        name=STREAM,
        groupname=GROUP,
        consumername=CONSUMER,
        min_idle_time=min_idle_ms,
        start_id="0-0",
        count=_SWEEP_CLAIM_COUNT,
    )
    if not claimed_entries:
        return

    logger.info(
        "webhook XAUTOCLAIM sweep reclaimed stale-pending entries",
        extra={"count": len(claimed_entries)},
    )
    for message_id, fields in claimed_entries:
        await _handle_message(r, client, webhook_url, message_id, fields)
