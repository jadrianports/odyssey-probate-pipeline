"""Tests for the cross-worker Redis Lua token bucket (QUEUE-06).

Mirrors tests/test_throttle.py's InProcessTokenBucket conventions -- same
elapsed-time refill algorithm, same lower-bound timing assertions against
time.monotonic() so nothing here is flaky on a loaded machine. Uses small
rate/burst values to keep the whole module's runtime in the low seconds.

Requires a running Redis (docker compose up -d redis) -- requires_redis.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.throttle.interface import MCAD_RATE_PER_SEC, ODYSSEY_RATE_PER_SEC
from src.throttle.redis_bucket import RedisTokenBucket

pytestmark = pytest.mark.requires_redis


@pytest.fixture
def clean_ratelimit_keys(redis_client):
    """Flush the ratelimit:* keys this module's tests touch, before and after."""
    keys = ["ratelimit:odyssey", "ratelimit:mcad", "ratelimit:03-03-test"]
    redis_client.delete(*keys)
    yield
    redis_client.delete(*keys)


def test_reuses_shared_rate_constants_not_redefined():
    # Task 1 acceptance: constants come from interface.py, not redefined here.
    assert ODYSSEY_RATE_PER_SEC == 4.0
    assert MCAD_RATE_PER_SEC == 4.0


def test_first_acquire_on_fresh_host_key_succeeds_immediately(redis_client, clean_ratelimit_keys):
    bucket = RedisTokenBucket(redis_client, rate_per_sec=10.0, burst=4)
    start = time.monotonic()
    bucket.acquire("odyssey")
    elapsed = time.monotonic() - start
    assert elapsed < 0.1


def test_acquire_blocks_after_burst_drained(redis_client, clean_ratelimit_keys):
    rate = 20.0
    bucket = RedisTokenBucket(redis_client, rate_per_sec=rate, burst=2)
    bucket.acquire("odyssey")
    bucket.acquire("odyssey")  # burst ceiling: this consumes the last token, zero wait
    start = time.monotonic()
    bucket.acquire("odyssey")  # the immediately-following acquire must wait
    elapsed = time.monotonic() - start
    assert elapsed >= (1 / rate) * 0.8  # lower bound, generous tolerance


def test_aggregate_rate_stays_at_or_under_ceiling(redis_client, clean_ratelimit_keys):
    rate = 10.0
    burst = 2
    n_calls = 10
    bucket = RedisTokenBucket(redis_client, rate_per_sec=rate, burst=burst)

    start = time.monotonic()
    for _ in range(n_calls):
        bucket.acquire("odyssey")
    elapsed = time.monotonic() - start

    # After the burst is spent, the remaining calls are rate-limited -- the
    # aggregate ceiling proof: total time can't be faster than the calls
    # beyond burst divided by rate (with generous tolerance for jitter).
    lower_bound = (n_calls - burst) / rate
    assert elapsed >= lower_bound * 0.8
    observed_rate = n_calls / elapsed
    assert observed_rate <= rate * 1.5  # generous upper tolerance


def test_draining_odyssey_does_not_delay_mcad_acquire(redis_client, clean_ratelimit_keys):
    # Per-host independence (QUEUE-06): ratelimit:odyssey and ratelimit:mcad
    # are separate hashes, so draining one must not delay the other.
    rate = 10.0
    burst = 1
    bucket = RedisTokenBucket(redis_client, rate_per_sec=rate, burst=burst)
    bucket.acquire("odyssey")  # drains the odyssey burst
    start = time.monotonic()
    bucket.acquire("mcad")  # mcad bucket is untouched, full burst available
    elapsed = time.monotonic() - start
    assert elapsed < 0.1


def test_empty_bucket_wait_is_within_tolerance_of_deficit_over_rate(redis_client, clean_ratelimit_keys):
    # Adjacency edge: when tokens reaches exactly 0, the next acquire's
    # internal wait is one token-time (1/rate), not zero or negative.
    # Calls the registered script directly (bypassing acquire()'s sleep) so
    # the wait value itself -- not just elapsed wall time -- is inspected.
    rate = 10.0
    burst = 1
    bucket = RedisTokenBucket(redis_client, rate_per_sec=rate, burst=burst)
    bucket.acquire("03-03-test")  # tokens: burst(1) -> 0

    wait_for = float(bucket._script(keys=["ratelimit:03-03-test"], args=[rate, burst]))
    expected = 1 / rate  # deficit of 1 token / rate
    assert wait_for == pytest.approx(expected, rel=0.1)


def test_concurrent_acquires_against_one_host_hold_the_aggregate_ceiling(
    redis_client, clean_ratelimit_keys
):
    # Ordering edge: Redis's single-threaded script execution serializes
    # concurrent EVAL calls, so aggregate tokens consumed never exceed
    # burst + rate*elapsed even under real thread concurrency.
    rate = 20.0
    burst = 2
    n_threads = 6
    calls_per_thread = 2
    bucket = RedisTokenBucket(redis_client, rate_per_sec=rate, burst=burst)

    def worker():
        for _ in range(calls_per_thread):
            bucket.acquire("odyssey")

    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=n_threads) as executor:
        futures = [executor.submit(worker) for _ in range(n_threads)]
        for f in futures:
            f.result()
    elapsed = time.monotonic() - start

    total_calls = n_threads * calls_per_thread
    lower_bound = (total_calls - burst) / rate
    assert elapsed >= lower_bound * 0.8  # generous tolerance for scheduling jitter
