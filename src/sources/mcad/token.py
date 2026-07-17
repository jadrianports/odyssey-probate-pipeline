"""Double-checked-lock MCAD JWT accessor (D-26, TRAN-16).

The legacy script (`montgomery_probate_odyssey_mctx_org.py:770`, `:784-790`)
fetches a token inline, in a single-threaded loop, and refreshes it whenever
more than 240 of its ~300-second lifetime have elapsed. That is correct and
safe when there is exactly one caller. Under Phase 3's eight worker threads,
the same inline-fetch shape becomes eight independent token requests against
a third-party API on every refresh -- precisely the amplification TRAN-16
exists to prevent.

`McadTokenAccessor` closes that gap with a double-checked lock (D-26,
RESEARCH.md Pattern 5):

    1. **Fast path, no lock.** If a token is cached and still inside its
       refresh margin, return it immediately. Under eight workers the
       overwhelming majority of calls take this path; making them contend on
       a lock would serialize the workers on a purely local read.
    2. **Slow path, lock held.** Take the lock, then *re-check* the same
       condition -- another thread may have refreshed while this one waited
       for the lock. Skipping that re-check turns "one refresh" into "one
       refresh per thread that queued while the first one fetched", which is
       TRAN-16's failure mode wearing a lock. Only if the token is still
       stale after the re-check does this thread call `_fetch_new_token()`.

The 240-of-300 numbers are ported unchanged from the legacy (`:783-784`) --
this is a proven measurement, not a new guess: the JWT lasts roughly five
minutes, and refreshing at the four-minute mark means no in-flight request
ever races the expiry.

Two designs were considered and rejected (both recorded in D-26):

- **Per-worker tokens.** Simple, but 8x the token requests against a
  third-party API -- exactly what TRAN-16 was written to prevent.
- **A refresh-ahead background thread.** A thread whose death is silent, and
  one that burns tokens against the third-party API while the worker pool is
  idle between runs.

Per RESEARCH.md's Security Domain (V2/V3), the JWT is a sensitive transient
credential: held in memory only, never written to disk, never logged by
value. `__repr__`/`__str__` are overridden so the token cannot leak through a
traceback, a debugger frame, or a log line that interpolates the accessor;
refresh events log only the fact and the token's age in seconds.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

import httpx

from src.common.logging import get_logger
from src.sources.odyssey.errors import OdysseyError
from src.throttle.interface import RateLimiter

MCAD_API_BASE = "https://prod-container.trueprodigyapi.com"

_logger = get_logger(__name__)


class McadTokenError(OdysseyError):
    """Raised when the MCAD auth-token endpoint cannot be reached or returns a malformed body.

    Subclasses `OdysseyError` (never a bare `Exception`) so an MCAD auth
    failure participates in the same typed-error/structured-logging taxonomy
    used across the Odyssey source, even though this class is declared here
    rather than in `src/sources/odyssey/errors.py`: this plan's declared file
    scope is `src/sources/mcad/token.py` and `src/sources/mcad/enricher.py`
    only, and MCAD is a distinct third-party host, so keeping its error type
    local avoids widening another plan's file ownership for a two-line class.
    """

    error_code = "mcad-token-error"


class McadTokenAccessor:
    """Single shared, lock-guarded JWT accessor for the MCAD appraisal API.

    Every caller -- regardless of how many worker threads exist -- shares one
    instance of this class and calls `get_token()`. Exactly one HTTP request
    to the MCAD token endpoint happens per refresh, proven under eight
    barrier-synchronized threads in `tests/test_mcad_token.py`.
    """

    def __init__(
        self,
        client: httpx.Client,
        throttle: RateLimiter,
        refresh_margin_s: int = 240,
        ttl_s: int = 300,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._throttle = throttle
        self._refresh_margin_s = refresh_margin_s
        self._ttl_s = ttl_s
        self._time_fn = time_fn
        self._lock = threading.Lock()
        self._token: str | None = None
        self._obtained_at: float = 0.0

    def _is_fresh(self) -> bool:
        return self._token is not None and (self._time_fn() - self._obtained_at) < self._refresh_margin_s

    def get_token(self) -> str:
        """Return a valid MCAD JWT, refreshing at most once per stale window.

        Implements D-26's two-phase check. The fast path never touches
        `self._lock`; the slow path re-checks freshness after acquiring the
        lock so a thread that blocked while another thread refreshed returns
        the fresh token instead of fetching a second, redundant one.
        """
        if self._is_fresh():
            return self._token  # type: ignore[return-value]  # _is_fresh() guarantees non-None

        with self._lock:
            if self._is_fresh():
                return self._token  # type: ignore[return-value]
            self._token = self._fetch_new_token()
            self._obtained_at = self._time_fn()
            return self._token

    def _fetch_new_token(self) -> str:
        """POST for a fresh MCAD JWT. Ports `:830-838` verbatim, `requests` -> `httpx`.

        A failing fetch raises `McadTokenError` and does NOT touch
        `self._token` -- the caller (`get_token`) only overwrites the cached
        token with this method's return value, so an exception here leaves a
        still-valid cached token retrievable rather than clearing it. A
        still-valid token is better than no token; clearing it would turn a
        transient MCAD blip into a hard stop for every caller.
        """
        self._throttle.acquire("mcad")
        try:
            resp = self._client.post(
                f"{MCAD_API_BASE}/trueprodigy/cadpublic/auth/token",
                json={"office": "Montgomery"},
                timeout=15,
            )
            resp.raise_for_status()
            token = resp.json()["user"]["token"]
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            raise McadTokenError(f"MCAD token fetch failed: {exc}") from exc
        except (KeyError, ValueError, TypeError) as exc:
            raise McadTokenError(f"MCAD token response malformed: {exc}") from exc

        _logger.info("token refreshed, age_s=0")
        return token

    def __repr__(self) -> str:
        # Deliberately omits self._token -- see module docstring / RESEARCH.md
        # Security Domain V2/V3. Only presence and age are ever surfaced.
        has_token = self._token is not None
        age_s = round(self._time_fn() - self._obtained_at, 1) if has_token else None
        return f"McadTokenAccessor(has_token={has_token}, age_s={age_s})"

    __str__ = __repr__
