"""Parse-drift canary -- decision core (D-01, D-04, D-05, CNRY-01/02).

A VPN-gated, operator-invoked CLI that fetches a pinned CaseID set through
the shared rate limiter, runs the existing parser unchanged, and exits
nonzero on drift. This module defines drift nowhere of its own: it reuses
`src/validation/completeness.py`'s structural-anchor check and
`src/sources/odyssey/contract.py`'s five CRM load-bearing fields (D-01) --
the same definition Phase 10's D-03 severity rule and the live worker
pipeline already use. Every portal request the builders below wire up
draws on the same global, per-host-key `RedisTokenBucket` the harvest uses
(`src/throttle/redis_bucket.py`), built from the shipped
`ODYSSEY_RATE_PER_SEC`/`ODYSSEY_BURST` constants -- the canary and the
harvest share one politeness budget, never a tool-local rate limiter
(T-11-08).

**This plan (11-06) builds the canary's decision core only**: the
search-form assertion (D-05), the pinned-detail check that reuses the
parser and completeness guard unchanged (D-01, CNRY-01), and the
three-state verdict function (D-04). The CLI surface, the git-excluded
output file, and the alert XADD are transport around this core, built in a
later plan -- this module deliberately carries no `main()`, no `argparse`,
and no Operator runbook section yet (plan 11-08 owns the runbook, once the
CLI surface it documents exists).

Sits alongside `tools/live_preflight.py` as its direct structural sibling:
same `sys.path` bootstrap, same shared-throttle builder shape, same
`settled`/`reason` result convention -- an expected negative outcome
(inconclusive) is a distinct returned state, never an exception the caller
must catch.

`tools/` sits outside `tests/test_no_silent_except.py`'s AST gate (scoped
to `src/` only) -- this module follows the no-bare-`except Exception`
discipline by convention anyway: every `except` clause below names a
specific narrow exception type or tuple, never a bare `except Exception`.
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    # Allows `python tools/parse_drift_canary.py ...` (a direct script
    # invocation, not `python -m`) to import the `src` package -- mirrors
    # `tools/live_preflight.py`'s own bootstrap exactly.
    sys.path.insert(0, str(_REPO_ROOT))

import redis  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

from src.sources.odyssey import contract  # noqa: E402
from src.sources.odyssey.errors import (  # noqa: E402
    AuthExpiredError,
    BlockedError,
    IncompleteCaseError,
    ParserDriftError,
    SessionUnauthorizedError,
)
from src.sources.odyssey.factory import build_source  # noqa: E402
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC  # noqa: E402
from src.throttle.redis_bucket import RedisTokenBucket  # noqa: E402

# ---------------------------------------------------------------------------
# D-04 -- the three-state exit contract.
# ---------------------------------------------------------------------------

EXIT_CLEAN = 0
"""Checked and clean: every check settled, no drift signal found."""

EXIT_DRIFT = 2
"""Drift confirmed -- a later plan's alert XADD fires on this code."""

EXIT_INCONCLUSIVE = 3
"""Could not check (no VPN, portal down, or the session-authorization stub)
-- deliberately does NOT alert. `1` is deliberately skipped: it is what an
uncaught traceback and an argparse usage error already produce, and reusing
it would make a crash indistinguishable from a confirmed drift."""

# ---------------------------------------------------------------------------
# Narrow exception tuples (mirrors `tools/live_preflight.py`'s `_MCAD_ERRORS`
# pattern) -- never a bare `except Exception` anywhere in this module.
# ---------------------------------------------------------------------------

_INCONCLUSIVE_ERRORS = (SessionUnauthorizedError, AuthExpiredError, BlockedError)
"""D-04's "could not check" signal. `SessionUnauthorizedError` (Phase 11
D-07/D-08) is the reason this tuple exists at all: without it, the
session-authorization stub would masquerade as parser drift and fire a
false alert."""

_DRIFT_ERRORS = (ParserDriftError, IncompleteCaseError)
"""D-01's structural-drift signal, raised by `validate()`/`parse_case_detail`
-- never redefined here, only caught by name. Not yet consumed by this
task's own code (`check_search_form` never raises or catches a parse-level
error); `check_pinned_details` (Task 2) is the first consumer."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Builders -- every check function below takes its dependencies as
# parameters and constructs nothing internally, so a test substitutes a
# fake with zero monkeypatching.
# ---------------------------------------------------------------------------


def build_redis_client():
    """Build the one Redis client the canary's throttle shares -- identical
    construction to `tools/live_preflight.py::build_redis_client` and
    `src/queue/worker.py`'s own, so the canary, the harvest, and preflight
    all agree on the same connection shape and the same underlying Redis
    keys.
    """
    url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    return redis.Redis.from_url(url, decode_responses=True)


def build_odyssey_throttle(redis_client) -> RedisTokenBucket:
    """The only acceptable Odyssey throttle: `RedisTokenBucket` built on the
    shipped `ODYSSEY_RATE_PER_SEC`/`ODYSSEY_BURST` constants -- never a
    tool-local rate or burst number. Mirrors
    `tools/live_preflight.py::build_odyssey_throttle` and
    `src/queue/worker.py`'s own construction exactly, so the canary shares
    one politeness budget with the harvest (T-11-08).
    """
    return RedisTokenBucket(redis_client, ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)


def build_canary_source(throttle):
    """Construct the canary's `HttpxOdysseySource` the way every other
    caller does -- through the engine factory
    (`src/sources/odyssey/factory.py::build_source`), never a bespoke
    constructor call.
    """
    return build_source("httpx", throttle=throttle)


# ---------------------------------------------------------------------------
# D-05 -- the search-form assertion (CNRY-02's offline half).
# ---------------------------------------------------------------------------


def check_search_form(source, *, date_from: str, date_to: str) -> dict:
    """Issue the Date-Filed search over `date_from`..`date_to` through
    `source`'s own method -- the same fetch the warm-up needs regardless,
    so this costs zero extra live requests (D-05) -- and assert
    `contract.check_search_form_fields`'s field-name/element-kind contract
    against the fetched page.

    The `SortBy` kind assertion is made against this fetched page, never
    against a POST body this module constructs: `SortBy` is never set
    explicitly in the search POST
    (`src/sources/odyssey/httpx_source.py::_fetch_search_once`) -- it
    survives only because `serialize_form` echoes the node-select page's
    own `<select name="SortBy">` option, so a constructed-body assertion
    would check nothing (11-RESEARCH.md Common Pitfalls, Pitfall 1).

    Never raises on `_INCONCLUSIVE_ERRORS` -- returns an unsettled result
    naming the error code instead, matching `tools/live_preflight.py`'s
    `settled`/`reason` convention. The function accepts `source` as a
    parameter and constructs nothing internally, so a test substitutes a
    fake with no monkeypatching.
    """
    start = time.monotonic()
    try:
        html = source.fetch_search(date_from, date_to)
    except _INCONCLUSIVE_ERRORS as exc:
        return {
            "name": "search_form",
            "settled": False,
            "reason": f"[{exc.error_code}] {exc.message}".strip(),
            "fields": {},
            "failed_fields": [],
            "duration_s": round(time.monotonic() - start, 3),
        }

    soup = BeautifulSoup(html, "lxml")
    statuses = contract.check_search_form_fields(soup)
    failed_fields = [
        name for name in contract.SEARCH_FORM_REQUIRED_FIELDS if statuses.get(name) != "ok"
    ]
    return {
        "name": "search_form",
        "settled": True,
        "fields": statuses,
        "failed_fields": failed_fields,
        "duration_s": round(time.monotonic() - start, 3),
    }
