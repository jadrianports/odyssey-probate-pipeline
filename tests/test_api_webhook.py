"""Webhook delivery consumer tests (API-08, D-18..D-23).

Network-free: `httpx.MockTransport` stands in for the real `WEBHOOK_URL`
destination -- no outbound HTTP ever leaves the process. Real Redis backs
`webhooks:deliver` / the `webhook-delivery` consumer group (requires_redis),
mirroring `tests/test_stream_dispatch.py`'s XADD/XREADGROUP/XPENDING idiom.
Every consumer call used here is a single deterministic iteration (one
`XREADGROUP`/`XAUTOCLAIM` call, `block_ms` bounded) rather than driving
`consume_webhooks`'s unbounded loop, so no test can hang.
"""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest
import redis.asyncio as aioredis

from src.webhook.consumer import (
    CONSUMER,
    GROUP,
    STREAM,
    _ensure_group,
    _handle_message,
    consume_webhooks,
)
from src.webhook.recovery import sweep
from src.webhook.signing import verify

pytestmark = pytest.mark.requires_redis

# Mirrors tests/conftest.py's `_TEST_REDIS_URL_DEFAULT` (D-12) -- this file's
# `_xadd_and_read_one` opens its own async Redis connection independent of
# the `redis_client` fixture, so it must resolve to the exact same
# instance/DB `redis_client`'s own `_clean_webhook_stream` cleans.
_REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6380/15")
_WEBHOOK_URL = "http://webhook.test/deliver"

# A D-23-shaped payload as it actually arrives off the Stream: every value
# is already a flat string (xadd_webhook_event stringifies before XADD) --
# the consumer forwards it as-is, never re-parses the nested dict reprs.
_PAYLOAD_FIELDS = {
    "job_id": "42",
    "status": "completed",
    "counts": "{'pending': 0, 'claimed': 0, 'done': 3, 'failed': 0}",
    "reported_vs_collected": "{'reported': 3, 'collected': 3}",
    "engine": "httpx",
    "duration": "12.5",
}


@pytest.fixture(autouse=True)
def _clean_webhook_stream(redis_client):
    """`webhooks:deliver` (and its group, implicitly, since deleting the
    stream key drops any group on it), before and after every test."""
    redis_client.delete(STREAM)
    yield
    redis_client.delete(STREAM)


def _mock_transport(status_code: int, captured: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(status_code, request=request)

    return httpx.MockTransport(handler)


async def _xadd_and_read_one(fields: dict) -> tuple["aioredis.Redis", str, dict]:
    """XADD one event, then `XREADGROUP` it back deterministically -- the
    "one consume iteration" the plan calls for. Returns the still-open
    async client (caller closes it), the message id, and its fields."""
    r = aioredis.from_url(_REDIS_URL, decode_responses=True)
    await r.xadd(STREAM, fields)
    await _ensure_group(r)
    resp = await r.xreadgroup(GROUP, CONSUMER, {STREAM: ">"}, count=1, block=1000)
    assert resp, "expected one pending webhooks:deliver entry"
    [(_stream_name, messages)] = resp
    message_id, read_fields = messages[0]
    return r, message_id, read_fields


@pytest.mark.asyncio
async def test_webhook_delivered_and_acked_on_success(redis_client):
    r, message_id, fields = await _xadd_and_read_one(_PAYLOAD_FIELDS)
    captured: list[httpx.Request] = []
    try:
        async with httpx.AsyncClient(transport=_mock_transport(200, captured)) as client:
            await asyncio.wait_for(
                _handle_message(r, client, _WEBHOOK_URL, message_id, fields), timeout=5.0
            )

        assert len(captured) == 1
        assert captured[0].url == _WEBHOOK_URL
        assert json.loads(captured[0].content) == _PAYLOAD_FIELDS

        pending = redis_client.xpending(STREAM, GROUP)
        assert pending["pending"] == 0
    finally:
        await r.aclose()


def _mock_transport_with_verification(secret: str, captured: list[httpx.Request]) -> httpx.MockTransport:
    """Like `_mock_transport`, but the handler itself re-verifies the
    captured request's `X-Odyssey-Signature` against a SINGLE `secret` --
    proving the real delivery path produces a signature a receiver holding
    only that one secret can verify (D-13)."""

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        header = request.headers["X-Odyssey-Signature"]
        assert verify(header, request.content, [secret]), (
            "delivered signature did not verify against the expected secret"
        )
        return httpx.Response(200, request=request)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_webhook_delivered_carries_valid_signature(redis_client):
    """WBHK-01: the real delivery path (not just src.webhook.signing's unit
    helper) attaches an X-Odyssey-Signature header of shape
    t=<int>,v1=<hex> that independently re-verifies."""
    r, message_id, fields = await _xadd_and_read_one(_PAYLOAD_FIELDS)
    captured: list[httpx.Request] = []
    try:
        async with httpx.AsyncClient(transport=_mock_transport(200, captured)) as client:
            await asyncio.wait_for(
                _handle_message(r, client, _WEBHOOK_URL, message_id, fields), timeout=5.0
            )

        assert len(captured) == 1
        header = captured[0].headers.get("X-Odyssey-Signature")
        assert header is not None
        assert header.startswith("t=")
        assert ",v1=" in header

        configured_secret = os.environ.get("WEBHOOK_SECRET", "dev-only-webhook-secret-change-me")
        assert verify(header, captured[0].content, [configured_secret])
    finally:
        await r.aclose()


@pytest.mark.asyncio
async def test_rotation_old_secret_still_verifies(redis_client, monkeypatch):
    """D-13: proves dual-secret rotation at the real delivery seam -- a
    consumer holding ONLY the previous secret still verifies a delivery
    signed after WEBHOOK_SECRET has already been rotated to a new value."""
    old_secret = "whsec_old_rotated_out"
    new_secret = "whsec_new_rotated_in"
    monkeypatch.setenv("WEBHOOK_SECRET", new_secret)
    monkeypatch.setenv("WEBHOOK_SECRET_PREVIOUS", old_secret)

    r, message_id, fields = await _xadd_and_read_one(_PAYLOAD_FIELDS)
    captured: list[httpx.Request] = []
    try:
        async with httpx.AsyncClient(
            transport=_mock_transport_with_verification(old_secret, captured)
        ) as client:
            await asyncio.wait_for(
                _handle_message(r, client, _WEBHOOK_URL, message_id, fields), timeout=5.0
            )

        # The mock handler's own assert already proved old-secret-only
        # verification passed; a captured request + a clean ack confirms
        # the real delivery path drove that verification, not a mock.
        assert len(captured) == 1

        pending = redis_client.xpending(STREAM, GROUP)
        assert pending["pending"] == 0
    finally:
        await r.aclose()


@pytest.mark.asyncio
async def test_webhook_unset_url_is_noop(redis_client):
    stop = asyncio.Event()

    await asyncio.wait_for(consume_webhooks(_REDIS_URL, None, stop), timeout=2.0)

    # consume_webhooks returned before ever touching the stream -- no XADD
    # happened in this test, so the key still does not exist at all.
    assert redis_client.exists(STREAM) == 0


@pytest.mark.asyncio
async def test_exhausted_delivery_left_unacked(redis_client):
    r, message_id, fields = await _xadd_and_read_one(_PAYLOAD_FIELDS)
    captured: list[httpx.Request] = []
    try:
        async with httpx.AsyncClient(transport=_mock_transport(500, captured)) as client:
            await asyncio.wait_for(
                _handle_message(r, client, _WEBHOOK_URL, message_id, fields), timeout=30.0
            )

        # tenacity stop_after_attempt(4) -- every attempt hit the stub 500.
        assert len(captured) == 4

        pending = redis_client.xpending(STREAM, GROUP)
        assert pending["pending"] == 1
    finally:
        await r.aclose()


@pytest.mark.asyncio
async def test_sweep_reclaims_stale_pending_entry():
    r = aioredis.from_url(_REDIS_URL, decode_responses=True)
    captured: list[httpx.Request] = []
    try:
        await r.xadd(STREAM, _PAYLOAD_FIELDS)
        await _ensure_group(r)

        # Simulate a dead consumer: delivered to a different consumer name,
        # then never XACK'd -- exactly src/queue/consumer.py's own
        # dead-consumer test idiom (test_stream_dispatch.py).
        resp = await r.xreadgroup(GROUP, "dead-consumer", {STREAM: ">"}, count=1, block=1000)
        assert resp

        async with httpx.AsyncClient(transport=_mock_transport(200, captured)) as client:
            # min_idle_ms=0 reclaims immediately -- no real sleep needed.
            await asyncio.wait_for(sweep(r, client, _WEBHOOK_URL, min_idle_ms=0), timeout=5.0)

        assert len(captured) == 1
        pending = await r.xpending(STREAM, GROUP)
        assert pending["pending"] == 0
    finally:
        await r.aclose()
