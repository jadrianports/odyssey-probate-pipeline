"""Redis-transport seam tests (API-05/API-08, D-07/D-19/D-23).

Covers 04-06-PLAN.md Task 1's `<behavior>` block: `publish_progress`
publishes the content-free literal `"1"` to `progress:{job_id}` and swallows
a raised redis error rather than propagating it (SC#2/D-12);
`xadd_webhook_event` targets the durable `webhooks:deliver` stream with
stringified fields (D-19); `build_webhook_payload`'s counts equal
`count_by_status()` for a finalized job -- the same function every SSE
snapshot and `GET /jobs/{id}` read (D-23/D-27), so the webhook agrees with
both by construction.
"""

from __future__ import annotations

import pytest
import redis

from src.queue.finalize import count_by_status, maybe_finalize
from src.realtime.publisher import build_webhook_payload, publish_progress, xadd_webhook_event


class _RecordingRedis:
    """Fake redis client -- records every `publish()` call, never touches
    the network."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def publish(self, channel: str, message: str) -> None:
        self.calls.append((channel, message))


class _RaisingRedis:
    """Fake redis client whose `publish()` always raises a `redis.RedisError`."""

    def publish(self, channel: str, message: str) -> None:
        raise redis.ConnectionError("simulated connection drop")


def test_publish_progress_publishes_content_free_nudge():
    fake = _RecordingRedis()

    publish_progress(fake, 7)

    assert fake.calls == [("progress:7", "1")]


def test_publish_progress_never_raises_on_a_redis_error():
    """A dropped PUBLISH is a non-bug (SSE self-heals via re-snapshot,
    D-12) -- publish_progress never raises up to the worker/reaper loop."""
    raising = _RaisingRedis()

    publish_progress(raising, 7)  # must not raise


def test_publish_progress_carries_no_count():
    """SC#2: the pub/sub message is a pure wakeup literal -- never a
    serialized count or job state that could travel through Redis."""
    fake = _RecordingRedis()

    publish_progress(fake, 42)

    _channel, message = fake.calls[0]
    assert message == "1"
    assert "pending" not in message and "claimed" not in message and "done" not in message


@pytest.mark.requires_redis
def test_xadd_webhook_event_targets_webhooks_deliver(redis_client):
    redis_client.delete("webhooks:deliver")
    payload = {"job_id": 99, "status": "completed", "engine": "httpx", "duration": 12.5}

    xadd_webhook_event(redis_client, payload)

    try:
        entries = redis_client.xrange("webhooks:deliver")
        assert len(entries) == 1
        _msg_id, fields = entries[0]
        assert fields == {
            "job_id": "99",
            "status": "completed",
            "engine": "httpx",
            "duration": "12.5",
        }
    finally:
        redis_client.delete("webhooks:deliver")


def _seed_job(db, *, reported_count=2, degraded=False):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to, reported_count, degraded) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            ("odyssey", "2026-01-01", "2026-01-31", reported_count, degraded),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id, status="done"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id, status) VALUES (%s, %s, %s) RETURNING id",
            (job_id, case_id, status),
        )
    db.commit()


@pytest.mark.requires_postgres
def test_build_webhook_payload_matches_d23_shape(db, pg_pool):
    job_id = _seed_job(db, reported_count=2, degraded=False)
    _seed_work_item(db, job_id, "1001", status="done")
    _seed_work_item(db, job_id, "1002", status="done")

    assert maybe_finalize(pg_pool, job_id) is True

    payload = build_webhook_payload(pg_pool, job_id)

    assert payload["job_id"] == job_id
    assert payload["status"] == "completed"
    assert payload["counts"] == count_by_status(pg_pool, job_id)
    assert payload["reported_vs_collected"] == {"reported": 2, "collected": 2}
    assert payload["engine"] is not None
    assert payload["duration"] is not None


@pytest.mark.requires_postgres
def test_build_webhook_payload_degraded_status(db, pg_pool):
    job_id = _seed_job(db, reported_count=3, degraded=True)
    _seed_work_item(db, job_id, "2001", status="done")
    _seed_work_item(db, job_id, "2002", status="failed")

    assert maybe_finalize(pg_pool, job_id) is True

    payload = build_webhook_payload(pg_pool, job_id)

    assert payload["status"] == "degraded"
    assert payload["counts"] == count_by_status(pg_pool, job_id)
