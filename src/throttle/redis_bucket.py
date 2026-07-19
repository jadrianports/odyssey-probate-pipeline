"""Cross-worker Redis Lua token-bucket rate limiter (D-07, QUEUE-06).

Implements the exact `RateLimiter` Protocol from `src/throttle/interface.py`
(`def acquire(self, host_key: str) -> None`), so worker call sites need no
change when swapping `InProcessTokenBucket` for this Redis-backed version --
only the storage moves, not the algorithm or the interface.

The refill algorithm is the same elapsed-time computation
`InProcessTokenBucket.acquire` uses (capped-at-burst refill, then decrement),
re-expressed as a single atomic Lua script so all 8 worker
threads/processes share one aggregate ceiling per host_key instead of each
maintaining an independent, uncoordinated bucket. This is NOT an
INCR+EXPIRE fixed-window counter -- CLAUDE.md's "What NOT to Use" table
bans that shape for exactly this rate limiter (no smooth refill, allows a
2x burst at window edges), and Redis's single-threaded script execution is
what makes the atomic read-compute-write safe across concurrent callers
without a separate lock.

Redis key shape: a hash at `ratelimit:{host_key}` with fields `tokens` and
`last_refill`, so `odyssey` and `mcad` throttle independently (QUEUE-06).
The key self-expires when idle (no PII, no case-level data ever enters a
Redis key or value -- see 03-03-PLAN.md's threat register, T-03-04).
"""

from __future__ import annotations

import time

from src.throttle.interface import (  # noqa: F401 -- re-exported for callers that build_source(throttle=...) with these
    MCAD_BURST,
    MCAD_RATE_PER_SEC,
    ODYSSEY_BURST,
    ODYSSEY_RATE_PER_SEC,
)

# KEYS[1] = "ratelimit:{host_key}"   e.g. "ratelimit:odyssey" / "ratelimit:mcad"
# ARGV[1] = rate_per_sec (float)
# ARGV[2] = burst (integer, as float)
#
# Uses redis.call('TIME') for the clock -- authoritative, not any single
# caller's wall clock, so every worker agrees on "now" without a Python
# timestamp round trip. Static string, parameterized only via KEYS/ARGV
# (never built from request data -- V5).
_TOKEN_BUCKET_LUA = """
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])

local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000.0

local bucket = redis.call('HMGET', KEYS[1], 'tokens', 'last_refill')
local tokens = tonumber(bucket[1])
local last_refill = tonumber(bucket[2])
if tokens == nil then
    tokens = burst
    last_refill = now
end

local elapsed = math.max(0, now - last_refill)
tokens = math.min(burst, tokens + elapsed * rate)
tokens = tokens - 1

redis.call('HMSET', KEYS[1], 'tokens', tostring(tokens), 'last_refill', tostring(now))
redis.call('EXPIRE', KEYS[1], math.ceil(burst / rate) + 10)

if tokens >= 0 then
    return "0"
else
    return tostring(-tokens / rate)
end
"""


class RedisTokenBucket:
    """Cross-worker, per-host_key token bucket backed by a Redis Lua EVAL.

    Same contract as `InProcessTokenBucket`: `acquire(host_key)` blocks
    (sleeps) until a token is available, consuming one. The atomicity that
    `InProcessTokenBucket` gets from a `threading.Lock` (held only across
    the compute, released before any sleep) comes here from Redis's
    single-threaded script execution instead -- no client-side lock needed,
    and it holds across processes, not just threads.
    """

    def __init__(self, redis_client, rate_per_sec: float, burst: int) -> None:
        self._redis = redis_client
        self._rate = rate_per_sec
        self._burst = burst
        self._script = redis_client.register_script(_TOKEN_BUCKET_LUA)

    def acquire(self, host_key: str) -> None:
        wait_for = float(
            self._script(keys=[f"ratelimit:{host_key}"], args=[self._rate, self._burst])
        )
        if wait_for > 0:
            time.sleep(wait_for)
