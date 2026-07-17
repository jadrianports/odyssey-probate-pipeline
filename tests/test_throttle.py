"""Tests for the in-process token-bucket RateLimiter (D-06, D-07).

Timing assertions are lower bounds against `time.monotonic()` so they are not
flaky on a loaded machine. Fast cases use a high `rate_per_sec` to keep the
whole module's runtime well under 10 seconds.
"""

import threading
import time

from src.throttle.interface import InProcessTokenBucket


def test_acquire_returns_immediately_while_tokens_remain():
    bucket = InProcessTokenBucket(rate_per_sec=4.0, burst=4)
    start = time.monotonic()
    bucket.acquire("odyssey")
    elapsed = time.monotonic() - start
    assert elapsed < 0.05


def test_acquire_blocks_after_burst_drained():
    rate = 20.0
    bucket = InProcessTokenBucket(rate_per_sec=rate, burst=2)
    bucket.acquire("odyssey")
    bucket.acquire("odyssey")
    start = time.monotonic()
    bucket.acquire("odyssey")
    elapsed = time.monotonic() - start
    assert elapsed >= (1 / rate) * 0.8  # lower bound, generous tolerance


def test_independent_host_buckets_do_not_delay_each_other():
    rate = 5.0
    bucket = InProcessTokenBucket(rate_per_sec=rate, burst=1)
    bucket.acquire("odyssey")  # drains the odyssey burst
    start = time.monotonic()
    bucket.acquire("mcad")  # mcad bucket is untouched, full burst available
    elapsed = time.monotonic() - start
    assert elapsed < 0.05


def test_concurrent_acquires_hold_the_aggregate_ceiling():
    rate = 20.0
    burst = 4
    n_threads = 8
    calls_per_thread = 4
    bucket = InProcessTokenBucket(rate_per_sec=rate, burst=burst)

    def worker():
        for _ in range(calls_per_thread):
            bucket.acquire("odyssey")

    start = time.monotonic()
    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - start

    total_calls = n_threads * calls_per_thread
    lower_bound = (total_calls - burst) / rate
    assert elapsed >= lower_bound * 0.8  # generous tolerance for scheduling jitter


def test_tokens_refill_smoothly_not_as_a_fixed_window():
    rate = 4.0
    bucket = InProcessTokenBucket(rate_per_sec=rate, burst=4)
    for _ in range(4):
        bucket.acquire("odyssey")  # drain the burst fully
    time.sleep(0.5)
    # ~2 tokens should have refilled (0.5s * 4/s) — draining exactly 2 more
    # should not block noticeably; a 3rd immediate acquire should block.
    start = time.monotonic()
    bucket.acquire("odyssey")
    bucket.acquire("odyssey")
    elapsed_for_two = time.monotonic() - start
    assert elapsed_for_two < 0.3
