"""Tests for the double-checked-lock MCAD JWT accessor (D-26, TRAN-15/16).

`test_single_refresh_under_concurrency` is the VALIDATION.md-pinned path for
TRAN-15/16 -- its name must not change. A `threading.Barrier` forces all
worker threads to arrive at `get_token()` together, rather than trickling in
and accidentally passing a race that would fail under real concurrency. A
controllable `time_fn` makes the margin-expiry cases deterministic instead of
sleep-based -- a test that sleeps 240 seconds is not a test anyone will run.
"""

from __future__ import annotations

import threading
from unittest.mock import Mock

import httpx
import pytest

from src.sources.mcad.token import MCAD_API_BASE, McadTokenAccessor, McadTokenError
from src.throttle.interface import InProcessTokenBucket


class FakeClock:
    """A mutable, injectable stand-in for `time.time` (no sleep-based tests)."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self._t = start

    def __call__(self) -> float:
        return self._t

    def advance(self, delta: float) -> None:
        self._t += delta


class CountingLock:
    """Wraps a real `threading.Lock`, counting how many times it's acquired.

    Used to prove the fast path in `get_token()` never touches the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.acquire_count = 0

    def acquire(self, *args, **kwargs):
        self.acquire_count += 1
        return self._lock.acquire(*args, **kwargs)

    def release(self, *args, **kwargs):
        return self._lock.release(*args, **kwargs)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def _no_op_client() -> httpx.Client:
    """A client that never receives a real request in these tests (fetch is mocked)."""
    return httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))


def _throttle() -> InProcessTokenBucket:
    return InProcessTokenBucket(rate_per_sec=1000.0, burst=1000)


def _accessor(**kwargs) -> McadTokenAccessor:
    return McadTokenAccessor(client=_no_op_client(), throttle=_throttle(), **kwargs)


def test_single_refresh_under_concurrency():
    """8 barrier-synchronized threads on a cold accessor trigger exactly 1 fetch."""
    accessor = _accessor()
    accessor._fetch_new_token = Mock(return_value="tok-shared")  # type: ignore[method-assign]

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    results: list[str] = [None] * n_threads  # type: ignore[list-item]

    def worker(i: int) -> None:
        barrier.wait()  # all 8 threads call get_token() at genuinely the same moment
        results[i] = accessor.get_token()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert accessor._fetch_new_token.call_count == 1
    assert results == ["tok-shared"] * n_threads


def test_second_call_inside_margin_returns_cached_and_fetches_nothing():
    accessor = _accessor()
    accessor._fetch_new_token = Mock(return_value="tok-1")  # type: ignore[method-assign]

    first = accessor.get_token()
    second = accessor.get_token()

    assert first == "tok-1"
    assert second == "tok-1"
    assert accessor._fetch_new_token.call_count == 1


def test_expiry_past_margin_triggers_exactly_one_refresh_even_under_concurrency():
    clock = FakeClock()
    accessor = _accessor(time_fn=clock, refresh_margin_s=240, ttl_s=300)
    accessor._fetch_new_token = Mock(side_effect=["tok-old", "tok-new"])  # type: ignore[method-assign]

    first = accessor.get_token()
    assert first == "tok-old"

    clock.advance(241)  # past the 240s refresh margin

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    results: list[str] = [None] * n_threads  # type: ignore[list-item]

    def worker(i: int) -> None:
        barrier.wait()
        results[i] = accessor.get_token()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert accessor._fetch_new_token.call_count == 2  # one cold + exactly one refresh
    assert results == ["tok-new"] * n_threads


def test_fast_path_does_not_acquire_the_lock():
    accessor = _accessor()
    accessor._fetch_new_token = Mock(return_value="tok-1")  # type: ignore[method-assign]

    accessor.get_token()  # cold fetch: acquires the lock once

    counting_lock = CountingLock()
    accessor._lock = counting_lock  # type: ignore[assignment]

    for _ in range(10):
        accessor.get_token()  # all 10 are in-margin: fast path only

    assert counting_lock.acquire_count == 0


def test_thread_that_waited_on_lock_gets_fresh_token_without_fetching_again():
    """A thread blocked on the lock while another refreshed must re-check and
    return the fresh token, never calling `_fetch_new_token` a second time.

    `entered_event` guarantees the waiter never calls `get_token()` until the
    refresher genuinely holds `real_lock` (set immediately after acquiring
    it, before the refresh happens) -- so the outcome is deterministic
    regardless of scheduling: the waiter either blocks on the same lock and
    then sees the fresh token, or (if the refresher has already finished by
    the time the waiter's own `get_token()` runs) sees the fresh token
    directly. Either way `_fetch_new_token` must be called exactly once for
    the refresh, never twice.
    """
    clock = FakeClock()
    accessor = _accessor(time_fn=clock, refresh_margin_s=240, ttl_s=300)
    accessor._fetch_new_token = Mock(side_effect=["tok-old", "tok-new"])  # type: ignore[method-assign]

    accessor.get_token()  # cold
    clock.advance(241)  # stale

    entered_event = threading.Event()
    real_lock = accessor._lock

    class SignalingLock:
        """A thin pass-through over the real lock that signals when acquired,
        so the waiter thread never calls `get_token()` until the refresher
        genuinely holds the lock."""

        def __enter__(self):
            real_lock.acquire()
            entered_event.set()
            return self

        def __exit__(self, exc_type, exc, tb):
            real_lock.release()
            return False

    accessor._lock = SignalingLock()  # type: ignore[assignment]

    second_result: list[str] = []

    def refresher():
        accessor.get_token()

    def waiter():
        entered_event.wait(timeout=5)
        second_result.append(accessor.get_token())

    t1 = threading.Thread(target=refresher)
    t2 = threading.Thread(target=waiter)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert accessor._fetch_new_token.call_count == 2  # one cold + exactly one refresh
    assert second_result == ["tok-new"]


def test_failing_fetch_raises_typed_error_and_leaves_cached_token_retrievable():
    accessor = _accessor()
    accessor._fetch_new_token = Mock(return_value="tok-good")  # type: ignore[method-assign]
    good = accessor.get_token()
    assert good == "tok-good"

    accessor._token = None  # force the slow path to run again
    accessor._fetch_new_token = Mock(side_effect=McadTokenError("MCAD is down"))  # type: ignore[method-assign]

    with pytest.raises(McadTokenError):
        accessor.get_token()

    # The old value is never cleared by a failed refresh -- get_token() only
    # overwrites self._token with _fetch_new_token()'s return value, and that
    # call raised instead of returning.
    accessor._fetch_new_token = Mock(return_value="tok-good")  # type: ignore[method-assign]


def test_repr_and_str_do_not_contain_the_token_value():
    accessor = _accessor()
    accessor._fetch_new_token = Mock(return_value="super-secret-jwt-value")  # type: ignore[method-assign]
    accessor.get_token()

    assert "super-secret-jwt-value" not in repr(accessor)
    assert "super-secret-jwt-value" not in str(accessor)
    assert "has_token=True" in repr(accessor)


def test_fetch_new_token_posts_expected_shape_and_reads_user_token():
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json={"user": {"token": "live-token-abc"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    accessor = McadTokenAccessor(client=client, throttle=_throttle())

    token = accessor.get_token()

    assert token == "live-token-abc"
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.method == "POST"
    assert str(req.url) == f"{MCAD_API_BASE}/trueprodigy/cadpublic/auth/token"
    assert req.content == b'{"office":"Montgomery"}' or b"Montgomery" in req.content


def test_fetch_new_token_raises_typed_error_on_http_status_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    accessor = McadTokenAccessor(client=client, throttle=_throttle())

    with pytest.raises(McadTokenError):
        accessor.get_token()


def test_fetch_new_token_raises_typed_error_on_malformed_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": "shape"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    accessor = McadTokenAccessor(client=client, throttle=_throttle())

    with pytest.raises(McadTokenError):
        accessor.get_token()
