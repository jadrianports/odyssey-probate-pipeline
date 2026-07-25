"""SSE live-progress tests (API-05, SC#2): `GET /jobs/{id}/events`.

Proves the two hardest constraints in 04-CONTEXT.md's D-07/D-11: every
streamed count comes from `count_by_status()` (Postgres) -- a Redis nudge
carries no data, only a wakeup -- and terminal-ness is derived from those
counts, never asserted by the nudge itself. Also proves the header-carried
auth gate (Phase 09/D-22: a missing/malformed/wrong-scope credential --
including a valid ticket presented as a URL query parameter -- never
streams) and the D-09 close-on-terminal lifecycle.

Mirrors `tests/test_api_jobs.py`'s `requires_postgres`/`requires_redis`
shape (04-PATTERNS.md Test Patterns) -- `_seed_job`/`_seed_work_item` via
`db.cursor()`/`db.commit()`, a hand-minted JWT (no need to exercise
`POST /token` itself here). Drives every transition + nudge explicitly
(`publish_progress` from the real `src/realtime/publisher.py` Plan 06
shipped) rather than a live worker, so the test is deterministic.

`test_sse_counts_never_diverge_from_postgres` exercises
`src.api.sse._job_progress_events` directly (the handler's actual generator,
sans the auth/logging wrapper) instead of driving it through
`fastapi.testclient.TestClient`: this version's `starlette.testclient`
`_TestClientTransport.handle_request` fully drains the ASGI app coroutine
into an in-memory buffer (`portal.call(self.app, scope, receive, send)`)
before constructing an `httpx.Response` at all, for both `.get()` and
`.stream()` -- there is no partial-body delivery while the app is still
running. A long-lived SSE connection that stays open across several
externally-driven nudges therefore can never return control to the test
before the whole exchange completes, which deadlocks against this test's
own need to mutate Postgres and publish nudges *while the connection is
open*. Calling the generator directly (via `pytest-asyncio`, already
installed) sidesteps the transport entirely and asserts the exact same
handler behavior. The auth-gate and already-terminal tests below complete
within a single request/response cycle, so the normal `TestClient.get()`
path (which fully exercises the real HTTP route, auth dependency, and
response building) is unaffected by this limitation and is used as-is.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import jwt
import pytest

import src.api.sse as sse_module
from src.api.deps import JWT_ALGORITHM, JWT_SECRET, SSE_SCOPE, get_pool, get_redis_url
from src.api.main import app as fastapi_app
from src.api.sse import _job_progress_events
from src.queue.finalize import count_by_status
from src.realtime.publisher import publish_progress

pytestmark = [pytest.mark.requires_postgres, pytest.mark.requires_redis]

_ANEXT_TIMEOUT = 5.0
# Mirrors tests/conftest.py's `_TEST_REDIS_URL_DEFAULT` (D-12) -- this file
# opens its own Redis connection independent of the `redis_client` fixture
# (`_job_progress_events` takes a URL, not a client), so it must resolve to
# the exact same instance/DB `redis_client` does, or `publish_progress`
# writes never reach `_job_progress_events`'s reader.
_REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6380/15")


def _viewer_token() -> str:
    payload = {
        "sub": "viewer",
        "role": "viewer",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=60),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _sse_ticket(*, expires_delta: timedelta = timedelta(seconds=60)) -> str:
    payload = {
        "sub": "viewer",
        "role": "viewer",
        "scope": SSE_SCOPE,
        "exp": datetime.now(timezone.utc) + expires_delta,
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _seed_job(db, source="odyssey", date_from="01/01/2026", date_to="01/31/2026"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to) VALUES (%s, %s, %s) RETURNING id",
            (source, date_from, date_to),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id, status="pending"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id, status) VALUES (%s, %s, %s) RETURNING id",
            (job_id, case_id, status),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    return item_id


def _set_status(db, case_id, status):
    with db.cursor() as cur:
        cur.execute("UPDATE work_items SET status = %s WHERE case_id = %s", (status, case_id))
    db.commit()


def _read_event(lines_iter) -> dict | None:
    """Read one SSE event block from `iter_lines()`, skipping `: ping`
    keepalive comments (D-09's native heartbeat). Returns the parsed
    `data:` JSON payload, or `None` once the stream has closed."""
    data_line = None
    for line in lines_iter:
        if line == "":
            if data_line is not None:
                return json.loads(data_line)
            continue
        if line.startswith(":"):
            continue  # keepalive comment (`: ping`)
        if line.startswith("data: "):
            data_line = line[len("data: ") :]
    return None


# -- Divergence + terminal-close (D-07, D-10, D-11) --------------------------


@pytest.mark.asyncio
async def test_sse_counts_never_diverge_from_postgres(db, pg_pool, redis_client):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "A1", status="pending")
    _seed_work_item(db, job_id, "A2", status="pending")
    _seed_work_item(db, job_id, "A3", status="done")

    gen = _job_progress_events(job_id, pg_pool, _REDIS_URL)
    try:
        # Connect snapshot -- emitted before any nudge, from Postgres alone.
        first = await asyncio.wait_for(gen.__anext__(), timeout=_ANEXT_TIMEOUT)
        assert first.data == {**count_by_status(pg_pool, job_id), "terminal": False}
        assert first.data == {"pending": 2, "claimed": 0, "done": 1, "failed": 0, "terminal": False}

        # The `progress:{job_id}` SUBSCRIBE only happens inside *this* next
        # `__anext__()` call -- start it as a task and give it a moment to
        # reach `get_message()` before publishing, or the nudge (pub/sub has
        # no replay/history) would be published to nobody and lost.
        next_task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.2)
        _set_status(db, "A1", "claimed")
        publish_progress(redis_client, job_id)
        second = await asyncio.wait_for(next_task, timeout=_ANEXT_TIMEOUT)
        assert second.data == {**count_by_status(pg_pool, job_id), "terminal": False}
        assert second.data == {
            "pending": 1,
            "claimed": 1,
            "done": 1,
            "failed": 0,
            "terminal": False,
        }

        # Already subscribed now -- publish-then-await is safe (no race).
        _set_status(db, "A1", "done")
        _set_status(db, "A2", "claimed")
        publish_progress(redis_client, job_id)
        third = await asyncio.wait_for(gen.__anext__(), timeout=_ANEXT_TIMEOUT)
        assert third.data == {**count_by_status(pg_pool, job_id), "terminal": False}
        assert third.data == {"pending": 0, "claimed": 1, "done": 2, "failed": 0, "terminal": False}

        # A2 claimed -> failed: every item now terminal -- final event + close.
        _set_status(db, "A2", "failed")
        publish_progress(redis_client, job_id)
        fourth = await asyncio.wait_for(gen.__anext__(), timeout=_ANEXT_TIMEOUT)
        assert fourth.data == {**count_by_status(pg_pool, job_id), "terminal": True}
        assert fourth.data == {"pending": 0, "claimed": 0, "done": 2, "failed": 1, "terminal": True}

        # Generator closes itself (returns) once terminal -- no further event.
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(gen.__anext__(), timeout=_ANEXT_TIMEOUT)
    finally:
        await gen.aclose()


def test_sse_snapshot_on_connect_for_already_terminal_job(api_client, db, pg_pool):
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "B1", status="done")
    _seed_work_item(db, job_id, "B2", status="failed")
    # Phase 07 (SEC-02): the stream route now accepts only an sse-scoped
    # ticket, not a general bearer -- _viewer_token() would 401 here.
    # Phase 09 (D-22): the ticket rides an Authorization header, never a
    # URL query parameter.
    token = _sse_ticket()

    response = api_client.get(
        f"/jobs/{job_id}/events", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200
    lines_iter = iter(response.text.splitlines())

    only_event = _read_event(lines_iter)
    assert only_event == {**count_by_status(pg_pool, job_id), "terminal": True}
    assert only_event == {"pending": 0, "claimed": 0, "done": 1, "failed": 1, "terminal": True}

    # One snapshot, then close -- no pubsub subscription was ever opened.
    assert _read_event(lines_iter) is None


# -- Unseeded job must not read as terminal (UAT G-05-2) ----------------------


@pytest.mark.asyncio
async def test_sse_new_job_without_work_items_is_not_terminal(db, pg_pool, redis_client):
    """A just-submitted job has no `work_items` yet -- the consumer seeds them
    asynchronously, ~1s later. The old `pending == 0 and claimed == 0` predicate
    called that state terminal and closed the stream before the first item ever
    appeared, so the dashboard's live progress bar never rendered for ANY new
    job (UAT G-05-2). Every other test in this file seeds work_items first,
    which is exactly why 120 green tests missed it.
    """
    job_id = _seed_job(db)  # status 'queued', zero work_items

    gen = _job_progress_events(job_id, pg_pool, _REDIS_URL)
    try:
        first = await asyncio.wait_for(gen.__anext__(), timeout=_ANEXT_TIMEOUT)
        assert first.data == {
            "pending": 0,
            "claimed": 0,
            "done": 0,
            "failed": 0,
            "terminal": False,
        }

        # The stream must stay open: once discovery seeds work_items, the very
        # next nudge has to be delivered rather than landing on a closed
        # generator.
        next_task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.2)
        _seed_work_item(db, job_id, "N1", status="pending")
        publish_progress(redis_client, job_id)
        second = await asyncio.wait_for(next_task, timeout=_ANEXT_TIMEOUT)
        assert second.data == {
            "pending": 1,
            "claimed": 0,
            "done": 0,
            "failed": 0,
            "terminal": False,
        }
    finally:
        await gen.aclose()


@pytest.mark.asyncio
async def test_sse_zero_case_job_is_terminal_once_finalized(db, pg_pool):
    """The flip side of the fix: a run that legitimately discovers zero cases
    still has all-zero counts, so it must reach terminal via the job's own
    finalized status rather than hanging open forever.
    """
    job_id = _seed_job(db)
    with db.cursor() as cur:
        cur.execute("UPDATE jobs SET status = 'completed' WHERE id = %s", (job_id,))
    db.commit()

    gen = _job_progress_events(job_id, pg_pool, _REDIS_URL)
    try:
        only = await asyncio.wait_for(gen.__anext__(), timeout=_ANEXT_TIMEOUT)
        assert only.data == {
            "pending": 0,
            "claimed": 0,
            "done": 0,
            "failed": 0,
            "terminal": True,
        }

        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(gen.__anext__(), timeout=_ANEXT_TIMEOUT)
    finally:
        await gen.aclose()


# -- Real ASGI client disconnect (D-30, SSEH-04, T-09-12) --------------------


async def _drive_until_disconnect(path: str, headers: dict[str, str], ready: asyncio.Event):
    """Drive the REAL app through one streaming request, then report the
    client as gone the moment `ready` is set.

    This is deliberately NOT `TestClient` and NOT `gen.aclose()`. The app is
    invoked as a raw ASGI callable with a `receive()` that returns
    `{"type": "http.disconnect"}` -- the exact message uvicorn synthesizes
    when the client's TCP connection goes away, and the one signal that makes
    Starlette cancel the response task and FastAPI's SSE routing layer cancel
    the anyio task group running the endpoint generator
    (`fastapi/routing.py`'s `tg.cancel_scope.cancel()`).

    Every other test in this file closes the generator from the outside, which
    unwinds it via `GeneratorExit` on an UNCANCELLED task -- a fundamentally
    easier teardown that cannot observe this failure mode. That asymmetry is
    exactly why 09-07's walkthrough found a leak the suite was green over.
    """
    chunks: list[bytes] = []

    async def receive():
        await ready.wait()
        # One turn of slack so the endpoint is parked in its await rather than
        # mid-statement when the cancellation lands.
        await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            chunks.append(message["body"])

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    await asyncio.wait_for(fastapi_app(scope, receive, send), timeout=_ANEXT_TIMEOUT * 2)
    return chunks


@pytest.mark.asyncio
async def test_sse_real_client_disconnect_releases_redis_client_and_logs(
    db, pg_pool, monkeypatch, caplog
):
    """D-30/T-09-12: a client that vanishes mid-stream must leave NO server-side
    reader running -- the per-request Redis client is actually released, and the
    `SSE disconnect` record that is the only server-side observable of that
    release is actually emitted.

    Regression test for the defect 09-07's walkthrough surfaced: seven
    `SSE connect` records with zero `SSE disconnect` records. The generator's
    `finally` block WAS reached on the real cancellation path, but its first
    statement was an unshielded `await`. FastAPI's SSE routing runs the endpoint
    inside an anyio task group and tears it down with `cancel_scope.cancel()`,
    and anyio re-delivers cancellation at every checkpoint for as long as the
    scope stays cancelled -- so that `await` raised `CancelledError` instead of
    completing. The client was never closed and the log line after it was
    unreachable.

    The two assertions are deliberately independent. `aclose_completed` is the
    one that matters operationally: it is appended only if the real
    `Redis.aclose()` RAN TO COMPLETION, so it cannot be satisfied by merely
    entering the `finally` or by reordering the log line ahead of the close.
    """
    job_id = _seed_job(db)
    # A pending item keeps the first snapshot non-terminal, so the generator
    # provably passes the terminal early-return and builds a real Redis client.
    _seed_work_item(db, job_id, "D1", status="pending")

    subscribed = asyncio.Event()
    aclose_completed: list[bool] = []
    real_from_url = sse_module.aioredis.from_url

    def _tracking_from_url(*args, **kwargs):
        client = real_from_url(*args, **kwargs)
        real_pubsub, real_aclose = client.pubsub, client.aclose

        def _pubsub(*pa, **pkw):
            pubsub = real_pubsub(*pa, **pkw)
            real_subscribe = pubsub.subscribe

            async def _subscribe(*sa, **skw):
                result = await real_subscribe(*sa, **skw)
                subscribed.set()  # generator is now parked in get_message()
                return result

            pubsub.subscribe = _subscribe
            return pubsub

        async def _aclose(*ca, **ckw):
            await real_aclose(*ca, **ckw)
            aclose_completed.append(True)

        client.pubsub, client.aclose = _pubsub, _aclose
        return client

    monkeypatch.setattr(sse_module.aioredis, "from_url", _tracking_from_url)
    fastapi_app.dependency_overrides[get_pool] = lambda: pg_pool
    fastapi_app.dependency_overrides[get_redis_url] = lambda: _REDIS_URL
    try:
        with caplog.at_level(logging.INFO, logger="src.api.sse"):
            chunks = await _drive_until_disconnect(
                f"/jobs/{job_id}/events",
                {"Authorization": f"Bearer {_sse_ticket()}", "Accept": "text/event-stream"},
                subscribed,
            )
    finally:
        fastapi_app.dependency_overrides.clear()

    # The stream really did open and really did stay open (non-terminal).
    assert chunks, "no SSE body was ever streamed"
    assert b'"terminal": false' in b"".join(chunks).replace(
        b'"terminal":false', b'"terminal": false'
    )
    assert subscribed.is_set(), "the generator never reached the pub/sub loop"

    assert aclose_completed == [True], (
        "the per-request Redis client was NOT released on client disconnect -- "
        "its aclose() never ran to completion"
    )
    disconnects = [
        record
        for record in caplog.records
        if record.getMessage() == "SSE disconnect" and getattr(record, "job_id", None) == job_id
    ]
    assert len(disconnects) == 1, (
        f"expected exactly one 'SSE disconnect' record for job {job_id}, got {len(disconnects)}"
    )


def test_sse_terminal_on_connect_still_logs_disconnect(api_client, db, caplog):
    """The other half of D-30's "every connect has a disconnect": a stream that
    is terminal on its FIRST snapshot never opens a Redis client at all, but it
    still opened a connection and still logged an `SSE connect`. The old
    terminal-path `return` sat before the try/finally that owns the disconnect
    record, so those streams logged a connect and never a disconnect -- four of
    the seven unmatched records in the 09-07 walkthrough were this shape.

    An unmatched pair is indistinguishable from a real leak when you are
    grepping logs, which makes it a monitoring defect even though nothing leaks.
    """
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "E1", status="done")

    with caplog.at_level(logging.INFO, logger="src.api.sse"):
        response = api_client.get(
            f"/jobs/{job_id}/events", headers={"Authorization": f"Bearer {_sse_ticket()}"}
        )
    assert response.status_code == 200

    for message in ("SSE connect", "SSE disconnect"):
        matching = [
            record
            for record in caplog.records
            if record.getMessage() == message and getattr(record, "job_id", None) == job_id
        ]
        assert len(matching) == 1, f"expected exactly one {message!r} for job {job_id}"


# -- Auth gate: header-carried sse ticket only (D-18/D-22/D-26) --------------


def test_sse_accepts_sse_ticket(api_client, db, pg_pool):
    """SEC-02: a valid, unexpired `sse`-scoped ticket is accepted (200 +
    snapshot), mirroring test_sse_snapshot_on_connect_for_already_terminal_job's
    read pattern. Phase 09 (D-22/D-26): the ticket rides an Authorization
    header, never a URL query parameter."""
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "C1", status="done")

    response = api_client.get(
        f"/jobs/{job_id}/events", headers={"Authorization": f"Bearer {_sse_ticket()}"}
    )

    assert response.status_code == 200
    lines_iter = iter(response.text.splitlines())
    only_event = _read_event(lines_iter)
    assert only_event == {**count_by_status(pg_pool, job_id), "terminal": True}


# D-18: 401 is load-bearing here, not cosmetic -- the dashboard's client-side
# classification table (frontend/src/hooks/useJobEvents.ts) treats 401 as
# retryable (re-mint + reconnect) and every other 4xx as immediately fatal.
# A future "tidy-up" to 403 on any of these branches would silently convert
# a recoverable failure into a permanent give-up, so this sweep asserts 401
# explicitly on every branch -- never a loose `>= 400` check.
_AUTH_401_CASES = [
    pytest.param(lambda: {}, id="no-credential-at-all"),
    pytest.param(
        lambda: {"headers": {"Authorization": "Bearer not-a-real-token"}},
        id="malformed-credential-in-header",
    ),
    pytest.param(
        lambda: {"headers": {"Authorization": f"Bearer {_viewer_token()}"}},
        id="general-scope-less-bearer-in-header-SEC-02-T-07-03",
    ),
    pytest.param(
        lambda: {
            "headers": {
                "Authorization": f"Bearer {_sse_ticket(expires_delta=timedelta(seconds=-5))}"
            }
        },
        id="expired-sse-ticket-in-header-SEC-02-T-07-05",
    ),
    pytest.param(
        # Server-side half of Success Criterion 2 (D-26): the static gate in
        # plan 09-06 proves the app never SENDS a credential this way; this
        # case proves the server REFUSES it if anything ever does, even a
        # ticket that is otherwise valid and unexpired.
        lambda: {"params": {"token": _sse_ticket()}},
        id="valid-sse-ticket-as-url-query-parameter-refused-D-26",
    ),
]


@pytest.mark.parametrize("make_request_kwargs", _AUTH_401_CASES)
def test_sse_auth_failures_always_return_401(api_client, db, make_request_kwargs):
    job_id = _seed_job(db)

    response = api_client.get(f"/jobs/{job_id}/events", **make_request_kwargs())

    assert response.status_code == 401
    assert "detail" in response.json()
