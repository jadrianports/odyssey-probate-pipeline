"""Tests for the boot-time demo seeder (D-08/D-10/D-38) against a mocked
HTTP layer -- `httpx.MockTransport` handing the client scripted responses,
same technique `tests/test_mcad_token.py` uses for its no-op client. No
`requires_postgres`/`requires_redis` marker: this module belongs in the
infra-free quick subset.

A `FakeClock` (mirrors `tests/test_mcad_token.py`'s own) is threaded through
as both `sleep_fn` (`clock.advance`) and `time_fn` (`clock`) so the timeout
test advances virtual time instantly instead of actually sleeping -- the
whole module runs in well under a second.
"""

from __future__ import annotations

import httpx

from tools.demo_seed import run


class FakeClock:
    """A mutable, injectable stand-in for `time.monotonic`/`time.sleep`."""

    def __init__(self, start: float = 0.0) -> None:
        self._t = start

    def __call__(self) -> float:
        return self._t

    def advance(self, delta: float) -> None:
        self._t += delta


def _client(handler) -> httpx.Client:
    return httpx.Client(base_url="http://api:8000", transport=httpx.MockTransport(handler))


def test_no_op_when_completed_job_already_exists():
    """D-10: a completed job already present -> zero submissions, exit 0."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "tok"})
        if request.url.path == "/jobs" and request.method == "GET":
            return httpx.Response(
                200,
                json={"items": [{"job_id": 1, "status": "completed"}], "total": 1},
            )
        if request.url.path == "/jobs" and request.method == "POST":
            raise AssertionError("must not submit a job when demo data already exists")
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    clock = FakeClock()
    with _client(handler) as client:
        result = run(
            client,
            admin_username="admin",
            admin_password="admin",
            timeout_seconds=5.0,
            poll_interval_seconds=0.01,
            sleep_fn=clock.advance,
            time_fn=clock,
        )

    assert result == 0
    assert "POST /jobs" not in calls


def test_fresh_stack_submits_exactly_two_jobs_in_order():
    """No completed job -> exactly two submissions, in order, with the two
    committed replay sub-range date literals and overlap_days=0."""
    submitted: list[dict] = []
    next_job_id = {"value": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/token":
            return httpx.Response(200, json={"access_token": "tok"})
        if path == "/jobs" and request.method == "GET":
            return httpx.Response(200, json={"items": [], "total": 0})
        if path == "/jobs" and request.method == "POST":
            import json as _json

            body = _json.loads(request.content)
            job_id = next_job_id["value"]
            next_job_id["value"] += 1
            submitted.append({**body, "job_id": job_id})
            return httpx.Response(200, json={"job_id": job_id})
        if path.startswith("/jobs/") and request.method == "GET":
            return httpx.Response(200, json={"status": "completed"})
        raise AssertionError(f"unexpected request: {request.method} {path}")

    clock = FakeClock()
    with _client(handler) as client:
        result = run(
            client,
            admin_username="admin",
            admin_password="admin",
            timeout_seconds=5.0,
            poll_interval_seconds=0.01,
            sleep_fn=clock.advance,
            time_fn=clock,
        )

    assert result == 0
    assert len(submitted) == 2
    assert submitted[0]["source"] == "odyssey"
    assert submitted[0]["date_from"] == "06/01/2026"
    assert submitted[0]["date_to"] == "06/15/2026"
    assert submitted[0]["overlap_days"] == 0
    assert submitted[1]["date_from"] == "06/16/2026"
    assert submitted[1]["date_to"] == "06/30/2026"
    assert submitted[1]["overlap_days"] == 0


def test_returns_nonzero_when_job_never_reaches_terminal_state():
    """A job stuck at 'running' forever must time out to a non-zero exit,
    never hang and never silently succeed (D-08)."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/token":
            return httpx.Response(200, json={"access_token": "tok"})
        if path == "/jobs" and request.method == "GET":
            return httpx.Response(200, json={"items": [], "total": 0})
        if path == "/jobs" and request.method == "POST":
            return httpx.Response(200, json={"job_id": 1})
        if path == "/jobs/1" and request.method == "GET":
            return httpx.Response(200, json={"status": "running"})
        raise AssertionError(f"unexpected request: {request.method} {path}")

    clock = FakeClock()
    with _client(handler) as client:
        result = run(
            client,
            admin_username="admin",
            admin_password="admin",
            timeout_seconds=5.0,
            poll_interval_seconds=1.0,
            sleep_fn=clock.advance,
            time_fn=clock,
        )

    assert result != 0


def test_returns_nonzero_when_authentication_never_succeeds():
    """A non-2xx /token response, exhausted across the retry budget, must
    return non-zero rather than proceeding unauthenticated."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return httpx.Response(401, json={"detail": "Incorrect username or password"})
        raise AssertionError("must not proceed past authentication")

    clock = FakeClock()
    with _client(handler) as client:
        result = run(
            client,
            admin_username="admin",
            admin_password="wrong",
            timeout_seconds=5.0,
            poll_interval_seconds=0.01,
            sleep_fn=clock.advance,
            time_fn=clock,
        )

    assert result != 0
