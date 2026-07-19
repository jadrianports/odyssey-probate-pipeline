"""Dispatch CLI tests (Task 1; QUEUE-01, D-02/D-14/D-15).

Extended by Task 2 with `consumer.py`'s discovery loop tests.

Requires a running Redis and Postgres (docker compose up -d redis postgres).
"""

from __future__ import annotations

import os

import pytest

from src.queue.dispatch import STREAM, dispatch, main as dispatch_main

pytestmark = [pytest.mark.requires_redis, pytest.mark.requires_postgres]


@pytest.fixture(autouse=True)
def _clean_redis(redis_client):
    """Stream + idempotency keys this module's tests touch, before and after."""
    redis_client.delete(STREAM)
    idem_keys = redis_client.keys("idem:*")
    if idem_keys:
        redis_client.delete(*idem_keys)
    yield
    redis_client.delete(STREAM)
    idem_keys = redis_client.keys("idem:*")
    if idem_keys:
        redis_client.delete(*idem_keys)


# -- Task 1: dispatch -- jobs row + XADD + SETNX submission dedup -----------


def test_dispatch_creates_jobs_row_and_stream_entry(db, redis_client, pg_pool):
    job_id = dispatch(redis_client, pg_pool, "odyssey", "01/01/2026", "01/02/2026", overlap_days=0)

    with db.cursor() as cur:
        cur.execute(
            "SELECT source, date_from, date_to, overlap_days, status FROM jobs WHERE id = %s",
            (job_id,),
        )
        row = cur.fetchone()
    assert row == ("odyssey", "01/01/2026", "01/02/2026", 0, "queued")

    assert redis_client.xlen(STREAM) == 1
    entries = redis_client.xrange(STREAM)
    _message_id, fields = entries[0]
    assert fields == {
        "job_id": str(job_id),
        "source": "odyssey",
        "date_from": "01/01/2026",
        "date_to": "01/02/2026",
        "overlap_days": "0",
    }


def test_dispatch_duplicate_submission_returns_same_job_id_no_second_xadd(
    db, redis_client, pg_pool
):
    job_id_1 = dispatch(redis_client, pg_pool, "odyssey", "02/01/2026", "02/02/2026")
    job_id_2 = dispatch(redis_client, pg_pool, "odyssey", "02/01/2026", "02/02/2026")

    assert job_id_1 == job_id_2
    assert redis_client.xlen(STREAM) == 1

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM jobs WHERE date_from = %s", ("02/01/2026",))
        assert cur.fetchone()[0] == 1


def test_dispatch_different_params_do_not_dedup(db, redis_client, pg_pool):
    job_id_1 = dispatch(redis_client, pg_pool, "odyssey", "01/10/2026", "01/11/2026")
    job_id_2 = dispatch(redis_client, pg_pool, "odyssey", "01/12/2026", "01/13/2026")

    assert job_id_1 != job_id_2
    assert redis_client.xlen(STREAM) == 2


def test_dispatch_cli_prints_job_id(db, redis_client, pg_pool, monkeypatch, capsys):
    monkeypatch.setenv(
        "DATABASE_URL",
        os.environ.get("TEST_DATABASE_URL", "postgresql://odyssey:odyssey@localhost:5433/odyssey"),
    )
    monkeypatch.setenv("REDIS_URL", os.environ.get("REDIS_URL", "redis://localhost:6379/0"))

    job_id = dispatch_main(
        ["--source", "odyssey", "--date-from", "03/01/2026", "--date-to", "03/02/2026"]
    )

    captured = capsys.readouterr()
    assert f"job_id={job_id}" in captured.out
