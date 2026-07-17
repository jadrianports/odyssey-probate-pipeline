"""In-process token-bucket rate limiter (D-06, D-07).

`RateLimiter` is the Protocol Phase 3's Redis Lua token bucket (QUEUE-06)
implements identically, so no call site changes when the in-process
implementation here is swapped for the cross-worker one. `InProcessTokenBucket`
is polite-by-default from the first request this project ever sends: it uses
a real refill computation (`time.monotonic()` + elapsed-time math), not a
fixed-window counter, so the algorithm — not just the interface — carries
over unchanged to Phase 3.

Rate constant derivation (why `ODYSSEY_RATE_PER_SEC = 4.0`, not the legacy's
implied rate or a naive scale-up of it):

The legacy script sleeps `time.sleep(0.5)` between detail-page fetches
(`montgomery_probate_odyssey_mctx_org.py` line 504) — a proven-safe cadence
of ~2 requests/sec, but measured on a SINGLE sequential session. This project
runs 8 concurrent worker sessions (`spike_sessions.py`'s measured 2.8x
speedup over one session is why one-session-per-worker is non-negotiable).
Naively porting that same per-worker 0.5s sleep across all 8 concurrent
sessions would produce an aggregate ~16 req/s — an 8x increase over the
legacy's only proven-safe rate, with no live-verified basis that the portal
tolerates it.

`4.0` req/s is chosen instead: 2x the legacy's proven-safe sequential
cadence, not 8x it — a deliberately conservative aggregate ceiling within
RESEARCH.md's Assumptions Log A3 (~4-5 req/s range). This is a documented
judgment call, not a measured fact, and PROJECT.md's politeness constraint
makes erring low the correct bias here: a ban mid-screenshare ends the demo.

This is NOT implemented as an increment-plus-timeout fixed-window counter —
CLAUDE.md's "What NOT to Use" table bans that shape even for the future
Redis-backed version (no smooth refill, allows a 2x burst at window edges),
and the ban applies equally to this in-process implementation: if the
algorithm were wrong here, Phase 3 would inherit the bug rather than merely
swapping storage.

The bucket is keyed per `host_key` so `odyssey` and `mcad` throttle
independently — Phase 3's QUEUE-06 requires exactly this separation, and MCAD
is a different operator with a different tolerance.
"""

from __future__ import annotations

import threading
import time
from typing import Protocol

ODYSSEY_RATE_PER_SEC = 4.0
ODYSSEY_BURST = 4
MCAD_RATE_PER_SEC = 4.0
MCAD_BURST = 4


class RateLimiter(Protocol):
    def acquire(self, host_key: str) -> None:
        """Block (sleep) until a token for host_key is available, then consume one."""
        ...


class InProcessTokenBucket:
    """Single-process, per-host_key token bucket.

    Thread-safe: a `threading.Lock` guards the shared token/last-refill state
    across all host keys, but the lock is released before any thread sleeps —
    draining one host_key's burst must never delay a concurrent acquire()
    for a different host_key.
    """

    def __init__(self, rate_per_sec: float, burst: int) -> None:
        self._rate = rate_per_sec
        self._burst = burst
        self._tokens: dict[str, float] = {}
        self._last_refill: dict[str, float] = {}
        self._lock = threading.Lock()

    def acquire(self, host_key: str) -> None:
        with self._lock:
            now = time.monotonic()
            last = self._last_refill.get(host_key, now)
            tokens = min(
                self._burst,
                self._tokens.get(host_key, self._burst) + (now - last) * self._rate,
            )
            tokens -= 1
            self._tokens[host_key] = tokens
            self._last_refill[host_key] = now
            sleep_for = 0.0 if tokens >= 0 else -tokens / self._rate
        if sleep_for > 0:
            time.sleep(sleep_for)
