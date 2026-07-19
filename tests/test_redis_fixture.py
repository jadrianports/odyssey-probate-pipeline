"""Wave-0 smoke test for the `redis_client` fixture (Plan 01 Task 3).

Proves the compose `redis` service (docker-compose.yml) and the
session-scoped `redis_client` fixture (tests/conftest.py) are wired
correctly, before any later Phase 3 plan builds Streams/Lua-bucket logic on
top of it.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.requires_redis


def test_redis_client_pings_and_round_trips_set_get(redis_client):
    assert redis_client.ping() is True

    redis_client.set("03-01-smoke-test-key", "hello")
    try:
        assert redis_client.get("03-01-smoke-test-key") == "hello"
    finally:
        redis_client.delete("03-01-smoke-test-key")
