"""Parse-drift canary (D-01, D-04, D-05, D-06, D-11, CNRY-01/02).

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

**Decision core (plan 11-06)**: the search-form assertion (D-05), the
pinned-detail check that reuses the parser and completeness guard
unchanged (D-01, CNRY-01), and the three-state verdict function (D-04).
**Operator surface (plan 11-08, this section)**: `main()`'s argparse CLI,
the offline `--detail-fixture` path, and the git-excluded merge-by-heading
`write_canary_md` result file (D-06). The alert XADD onto
`webhooks:deliver` is wired in a later plan (D-09) -- `--no-alert` is
already accepted and threaded so that change touches only the alert call
site, not this CLI's shape.

Sits alongside `tools/live_preflight.py` as its direct structural sibling:
same `sys.path` bootstrap, same shared-throttle builder shape, same
`settled`/`reason` result convention -- an expected negative outcome
(inconclusive) is a distinct returned state, never an exception the caller
must catch.

`tools/` sits outside `tests/test_no_silent_except.py`'s AST gate (scoped
to `src/` only) -- this module follows the no-bare-`except Exception`
discipline by convention anyway: every `except` clause below names a
specific narrow exception type or tuple, never a bare `except Exception`.

**Operator runbook.**

1. How to run it. With VPN egress up and Redis reachable, the bare
   invocation runs a full live check:

       python tools/parse_drift_canary.py

   This is a HOST-run tool, so it reaches Redis on this project's
   published host port, not the container-internal one: `build_redis_client`
   defaults to `redis://localhost:${REDIS_PORT}/0`, reading the same
   `REDIS_PORT` (default `6380`) `docker-compose.yml` and `.env.example`
   already define -- so the bare invocation above works unmodified against
   a bare `docker compose up`, no `REDIS_URL=` prefix needed (11-12 live
   finding: the old hardcoded `redis://localhost:6379/0` default was
   container-internal-shaped but evaluated on the host, and crashed the
   documented invocation against this project's own stack, whose published
   port is 6380). Set `REDIS_URL` explicitly to override the whole URL
   (host, db index, auth) for a nonstandard setup; it always wins over the
   `REDIS_PORT`-derived default.

   This loads the committed `tools/canary_pins.json`, sets the source's
   warm-up range from that same file, runs both checks against the real
   portal, prints the JSON verdict to stdout, and merges the result into
   `.planning/phases/11-parse-drift-canary-completeness-signal/11-CANARY.md`
   (D-06). To induce drift on demand with no VPN at all -- the
   forced-drift walkthrough D-16 depends on this -- point
   `--detail-fixture` at a committed HTML file instead:

       python tools/parse_drift_canary.py --detail-fixture tests/fixtures/scenarios/parser_drift_detail.html --json-only

   This mode needs no VPN, and for a clean or inconclusive verdict no
   Redis either -- `check_pinned_details` runs entirely off the local
   file. Redis only enters the picture if the verdict comes back drift:
   at that point the run lazily builds a real Redis client and attempts
   the same `webhooks:deliver` `XADD` a live drift run would (D-16). If
   Redis is reachable (e.g. `docker compose up -d redis`), the alert
   really publishes, which is what lets the walkthrough exercise the full
   pipeline with no VPN; if it is not, the run still completes with exit
   code `2` and a WARN naming the failure, exactly as item 5 below
   describes.

   `--limit N` caps how many pinned detail pages a live run fetches
   (default: all pinned). `--pins PATH` loads an alternate pins file
   instead of the committed default -- useful for testing against a
   different CaseID set without editing the committed one. `--no-alert`
   computes and reports the verdict but suppresses the outbound drift
   alert entirely, including the offline path's lazy Redis-client build
   described above. `--json-only` prints the JSON verdict and skips the
   markdown write, for scripted invocations that only want the
   machine-readable result.

2. What each exit code means. `0` (`EXIT_CLEAN`): every check settled and
   no drift signal was found. `2` (`EXIT_DRIFT`): drift confirmed -- the
   alert XADD onto `webhooks:deliver` fires on this code. `3`
   (`EXIT_INCONCLUSIVE`): could not check -- no VPN, the portal is down, the
   session-authorization stub fired, or (11-12 live finding) the shared
   Redis token bucket itself is unreachable in a LIVE run -- and this
   deliberately does NOT alert. `1` is deliberately never used: it is what
   an uncaught traceback or an argparse usage error already produces, and
   reusing it for
   anything this module decides on purpose would make a crash
   indistinguishable from a confirmed drift.

3. How to confirm a drift verdict is real. Read the stdout JSON's
   `pinned_details.absent_by_field` and `search_form.failed_fields` --
   they name exactly which load-bearing fields or search-form fields
   failed, and on which CaseIDs. Open one of the named CaseIDs in a
   browser over the VPN
   (`https://odyssey.mctx.org/County/CaseDetail.aspx?CaseID=<id>`) and
   look for the named structure by eye. Re-run with `--limit 1` against
   that one CaseID to isolate it. Then check whether
   `tests/test_selector_contract.py` also fails offline, with no VPN
   involved at all: if it does, the selector really changed and every
   consumer sees the same failure -- a genuine portal change. If it does
   not, the live page is showing a transient condition (a one-off blank
   field, a slow render) rather than a structural break.

4. How to fix and re-verify. Update the selector in the one contract
   module, `src/sources/odyssey/contract.py` -- never in a second,
   independently-typed copy inside `parser.py` or `completeness.py`, which
   would silently reintroduce the exact duplication Phase 11's D-17/D-18
   removed. Run the contract test against the whole committed fixture
   corpus (`pytest tests/test_selector_contract.py -q`) before touching
   anything else. Re-run this canary and expect exit `0`. If the contract
   test passes but the canary still reports drift, the fixtures
   themselves are stale relative to the live portal -- that mismatch is
   itself the finding, not a bug in either check.

5. What to do when no alert destination is configured. The drift verdict
   still stands on its own: the exit code and the stdout JSON are a
   complete signal for an attended run, and nothing about D-04's
   three-state contract depends on an alert firing. When `WEBHOOK_URL` is
   unset, a drift run still performs the `XADD` onto `webhooks:deliver` --
   the stream is the durable buffer, never the destination -- and logs one
   WARN to stderr naming `WEBHOOK_URL` and stating that the drift verdict
   stands regardless. Configuring `WEBHOOK_URL` later and restarting the
   webhook consumer is enough to deliver every event already queued on the
   stream; nothing about this canary run needs to be repeated. Silence on
   this failure path is never the report -- if the alert genuinely could
   not be queued (no Redis reachable at all, or a live `redis.RedisError`
   mid-publish), that too is a named WARN, never a swallowed exception and
   never a change to the exit code (D-14). There is deliberately no
   deduplication anywhere in this path (D-13): every failing run alerts,
   with no fingerprint or transition state that could suppress a genuine
   alert. This is identical whether the run was live or the offline
   `--detail-fixture` path (item 1 above): the offline path builds its
   Redis client lazily, only once a drift verdict is in hand, and an
   unreachable Redis there WARNs the exact same way a live run's failed
   `XADD` does -- one WARN, exit code `2` unchanged, never a traceback.

6. The inconclusive trap, stated explicitly. A string of exit-`3` runs is
   NOT a string of clean runs -- it is a string of runs that proved
   nothing. If the canary has been inconclusive repeatedly, the first
   thing to check is the warm-up date range in `tools/canary_pins.json`:
   `CaseDetail.aspx` authorizes only cases in a session's
   most-recently-rendered search result, so a stale or too-narrow range
   is the most likely cause, not portal drift.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    # Allows `python tools/parse_drift_canary.py ...` (a direct script
    # invocation, not `python -m`) to import the `src` package -- mirrors
    # `tools/live_preflight.py`'s own bootstrap exactly.
    sys.path.insert(0, str(_REPO_ROOT))

import redis  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

from src.realtime.publisher import build_drift_alert_payload, xadd_webhook_event  # noqa: E402
from src.sources.odyssey import contract, metrics  # noqa: E402
from src.sources.odyssey.errors import (  # noqa: E402
    AuthExpiredError,
    BlockedError,
    IncompleteCaseError,
    ParserDriftError,
    SessionUnauthorizedError,
)
from src.sources.odyssey.factory import build_source  # noqa: E402
from src.sources.odyssey.parser import parse_case_detail  # noqa: E402
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC  # noqa: E402
from src.throttle.redis_bucket import RedisTokenBucket  # noqa: E402
from src.validation.completeness import validate  # noqa: E402
from tools.canary_pins import DEFAULT_PINS_PATH, load_canary_pins  # noqa: E402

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
-- never redefined here, only caught by name."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Builders -- every check function below takes its dependencies as
# parameters and constructs nothing internally, so a test substitutes a
# fake with zero monkeypatching.
# ---------------------------------------------------------------------------


def build_redis_client():
    """Build the one Redis client the canary's throttle shares.

    **11-12 live-finding fix.** This is a HOST-run operator tool, not a
    compose service -- it reaches Redis through the published host port
    (`docker-compose.yml`'s `redis:` service: `"${REDIS_PORT:-6380}:6379"`),
    never the container-internal `redis:6379` every compose service's own
    `REDIS_URL` resolves to. The old default here (`redis://localhost:6379/0`)
    was container-internal-shaped but evaluated on the host, so the runbook's
    own documented bare invocation (`python tools/parse_drift_canary.py`)
    crashed with a raw `redis.exceptions.ConnectionError` against this
    project's own compose stack -- the published port is 6380, not 6379.

    Fixed by reading the SAME `REDIS_PORT` variable `docker-compose.yml` and
    `.env.example` already define as this project's one source of truth for
    the host port (default `6380`), rather than hardcoding a second,
    independently-drifting port number here. `REDIS_URL`, if set, still wins
    outright -- the full-URL escape hatch for a nonstandard host/db/auth
    setup -- exactly like `tools/live_preflight.py::build_redis_client`,
    which shares this same shape but is out of scope for this fix (it is not
    named in the runbook this fix addresses).
    """
    port = os.environ.get("REDIS_PORT", "6380")
    default_url = f"redis://localhost:{port}/0"
    url = os.environ.get("REDIS_URL", default_url)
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
    `source.fetch_search` -- the same fetch the warm-up needs regardless,
    so this costs zero extra live requests (D-05) -- then assert
    `contract.check_search_form_fields`'s field-name/element-kind contract
    against `source.search_form_html()`, the node-select FORM page
    `fetch_search`'s own `_select_node()` step populates as a side effect.

    **11-12 live-finding fix.** This function used to parse
    `fetch_search`'s own return value -- the search RESULTS page -- which
    structurally carries none of `contract.SEARCH_FORM_REQUIRED_FIELDS` at
    all (`tests/test_selector_contract.py`'s module docstring documents
    this distinction from the fixture corpus). That produced a permanent
    false-positive drift verdict on every live run: all eight required
    fields, including `__VIEWSTATE`/`__EVENTVALIDATION`, reported absent
    regardless of portal health. `fetch_search` is still called first,
    unchanged -- it is what performs the session warm-up regardless of
    this check, and `_select_node()` (one of its steps) is what populates
    the page `search_form_html()` reads back -- so the fix costs zero
    additional live requests, exactly as before.

    The `SortBy` kind assertion is made against this fetched form page,
    never against a POST body this module constructs: `SortBy` is never
    set explicitly in the search POST
    (`src/sources/odyssey/httpx_source.py::_fetch_search_once`) -- it
    survives only because `serialize_form` echoes the node-select page's
    own `<select name="SortBy">` option, so a constructed-body assertion
    would check nothing (11-RESEARCH.md Common Pitfalls, Pitfall 1).

    Never raises on `_INCONCLUSIVE_ERRORS` -- returns an unsettled result
    naming the error code instead, matching `tools/live_preflight.py`'s
    `settled`/`reason` convention.

    `ParserDriftError` from `fetch_search` (raised by its own
    `_select_node()` step when the node-select response never lands on the
    Date Filed search form at all) is deliberately NOT bucketed with
    `_INCONCLUSIVE_ERRORS`: a node-select response is available and was
    inspected, and it failed a structural check -- this is D-05's own kind
    of drift, not an inability to check. It is therefore reported as a
    *settled* drift result, with every `SEARCH_FORM_REQUIRED_FIELDS` name
    marked failed (none of them could even be looked for on a page this
    broken), so `decide_verdict` counts it toward `EXIT_DRIFT` exactly as a
    field-level failure would, rather than silently downgrading a genuine
    structural break to "could not check."

    The function accepts `source` as a parameter and constructs nothing
    internally, so a test substitutes a fake with no monkeypatching.
    """
    start = time.monotonic()
    try:
        source.fetch_search(date_from, date_to)
    except _INCONCLUSIVE_ERRORS as exc:
        return {
            "name": "search_form",
            "settled": False,
            "reason": f"[{exc.error_code}] {exc.message}".strip(),
            "fields": {},
            "failed_fields": [],
            "duration_s": round(time.monotonic() - start, 3),
        }
    except ParserDriftError as exc:
        return {
            "name": "search_form",
            "settled": True,
            "reason": str(exc),
            "fields": {},
            "failed_fields": list(contract.SEARCH_FORM_REQUIRED_FIELDS),
            "duration_s": round(time.monotonic() - start, 3),
        }

    form_html = source.search_form_html()
    # Guaranteed non-None: `fetch_search` returned normally, so its own
    # `_select_node()` step already populated the form page this reads --
    # or would have raised `ParserDriftError`, caught above, trying to.
    assert form_html is not None

    soup = BeautifulSoup(form_html, "lxml")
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


# ---------------------------------------------------------------------------
# D-01/CNRY-01 -- the pinned detail-page check.
# ---------------------------------------------------------------------------

# Same header regex as `tools/live_preflight.py::_extract_case_number` /
# `src/data/ingest.py::_extract_case_number` -- this module keeps its own
# copy rather than importing a same-package private helper across an
# unrelated module boundary (the established per-module duplication
# rationale documented in `src/queue/worker.py`'s module docstring).
_CASE_NUMBER_RE = re.compile(r"Case No\.\s*<span[^>]*>([^<]+)</span>")


def _extract_case_number(html: str) -> str:
    match = _CASE_NUMBER_RE.search(html)
    return match.group(1).strip() if match else ""


# D-22: exactly `contract.CRM_LOAD_BEARING_FIELDS`, split into the two
# levels the field lives at -- never the fuller field set
# `tools/live_preflight.py::_field_presence` reports.
_CASE_LEVEL_FIELDS: tuple[str, ...] = ("case_number", "filing_date")
_PARTY_LEVEL_FIELDS: tuple[str, ...] = ("name", "role", "address")


def _crm_field_presence(case: object) -> dict[str, bool]:
    """Field presence over exactly `contract.CRM_LOAD_BEARING_FIELDS`,
    preserving the any-party rule (10-06's live-proven fix, also carried by
    `tools/live_preflight.py::_field_presence`): a party-level field counts
    as present when ANY parsed party carries it, never just the first.
    """
    presence: dict[str, bool] = {
        name: bool(getattr(case, name, None)) for name in _CASE_LEVEL_FIELDS
    }
    parties = getattr(case, "parties", None) or []
    for name in _PARTY_LEVEL_FIELDS:
        presence[name] = any(bool(getattr(party, name, None)) for party in parties)
    return presence


def check_pinned_details(
    source,
    case_ids,
    *,
    parse_fn: Callable[[str, dict], object] = parse_case_detail,
    validate_fn: Callable[[str, dict], object] = validate,
    limit: int | None = None,
) -> dict:
    """D-01/CNRY-01's pinned-detail check: fetch each pinned CaseID's detail
    page through `source`, confirm structural anchors via `validate_fn`
    (the anchor half, D-01), run the unmodified parser via `parse_fn`
    (CNRY-01: the existing parser, imported and called, never
    reimplemented), and compute presence over
    `contract.CRM_LOAD_BEARING_FIELDS` using the any-party rule.

    Iterates `case_ids` in the order given (the pinned file's own order --
    never re-sorted), honouring `limit` when set. Per case, narrow
    exception handling only:

    - a member of `_INCONCLUSIVE_ERRORS` (raised by `source.fetch_detail`)
      records the case as `unchecked`, with the error's own `error_code` as
      the reason -- D-04's "could not check" signal, distinct from both
      clean and drift, and never counted toward `checked`;
    - `ParserDriftError` (structural anchors absent) records the case as
      `anchor_absent` -- drift on its own, regardless of every other case's
      health, and counts toward `checked` (the page WAS fetched and
      inspected; what was found was drift, not "could not check");
    - `IncompleteCaseError` (structure present, but no party carries any
      role -- a rare total parse failure the fallback also could not
      recover) records the case as checked with every CRM load-bearing
      field marked absent, since no `ValidatedCase` exists to read a
      partial presence from.

    The `validate_fn` probe call is made with a minimal `{"case_id": ...}`
    raw dict carrying no parsed parties -- it can only prove anchor
    presence, not field presence, so its own `IncompleteCaseError` branch
    (guaranteed by the empty parties this probe passes) is not a real
    signal and is deliberately swallowed; the meaningful field-presence
    determination comes from `parse_fn` below, over the real parsed
    parties. Never a bare `except Exception`.
    """
    ids = list(case_ids)
    if limit is not None:
        ids = ids[:limit]

    checked = 0
    unchecked = 0
    anchor_absent: list[str] = []
    absent_by_field: dict[str, list[str]] = {}
    fallback_only: list[str] = []
    per_case: list[dict] = []
    start = time.monotonic()

    for case_id in ids:
        try:
            html = source.fetch_detail(case_id)
        except _INCONCLUSIVE_ERRORS as exc:
            unchecked += 1
            per_case.append(
                {
                    "case_id": case_id,
                    "status": "unchecked",
                    "reason": exc.error_code,
                    "absent_fields": [],
                }
            )
            continue

        # The anchor half of the verdict (D-01): see this function's
        # docstring for why IncompleteCaseError from this specific probe
        # call is expected and swallowed.
        try:
            validate_fn(html, {"case_id": case_id})
        except ParserDriftError as exc:
            checked += 1
            anchor_absent.append(case_id)
            per_case.append(
                {
                    "case_id": case_id,
                    "status": "anchor_absent",
                    "reason": str(exc),
                    "absent_fields": list(contract.CRM_LOAD_BEARING_FIELDS),
                }
            )
            continue
        except IncompleteCaseError:
            pass

        fallback_before = metrics.snapshot()["fallback_hits"]
        case_info = {"case_id": case_id, "case_number": _extract_case_number(html)}
        try:
            case = parse_fn(html, case_info)
        except _DRIFT_ERRORS as exc:
            # Defensive: `ParserDriftError` should never recur here (the
            # probe above already confirmed the anchors are present, and
            # `validate()` re-parses the same html deterministically), but
            # is still handled by type rather than assumed impossible.
            checked += 1
            if isinstance(exc, ParserDriftError):
                anchor_absent.append(case_id)
                per_case.append(
                    {
                        "case_id": case_id,
                        "status": "anchor_absent",
                        "reason": str(exc),
                        "absent_fields": list(contract.CRM_LOAD_BEARING_FIELDS),
                    }
                )
            else:
                absent = list(contract.CRM_LOAD_BEARING_FIELDS)
                for field_name in absent:
                    absent_by_field.setdefault(field_name, []).append(case_id)
                per_case.append(
                    {
                        "case_id": case_id,
                        "status": "checked",
                        "reason": str(exc),
                        "absent_fields": absent,
                    }
                )
            continue

        checked += 1
        presence = _crm_field_presence(case)
        case_absent = [
            name for name in contract.CRM_LOAD_BEARING_FIELDS if not presence.get(name, False)
        ]
        for field_name in case_absent:
            absent_by_field.setdefault(field_name, []).append(case_id)
        if metrics.snapshot()["fallback_hits"] > fallback_before:
            fallback_only.append(case_id)
        per_case.append(
            {
                "case_id": case_id,
                "status": "checked",
                "reason": "",
                "absent_fields": case_absent,
            }
        )

    # CRM_LOAD_BEARING_FIELDS order (Edge, CNRY-04) -- never insertion order.
    ordered_absent_by_field = {
        name: absent_by_field[name]
        for name in contract.CRM_LOAD_BEARING_FIELDS
        if name in absent_by_field
    }

    return {
        "name": "pinned_details",
        "pinned": len(ids),
        "checked": checked,
        "unchecked": unchecked,
        "anchor_absent": anchor_absent,
        "absent_by_field": ordered_absent_by_field,
        "fallback_only": fallback_only,
        "per_case": per_case,
        "duration_s": round(time.monotonic() - start, 3),
    }


# ---------------------------------------------------------------------------
# D-04 -- the three-state verdict.
# ---------------------------------------------------------------------------


def decide_verdict(search_result: dict, details_result: dict) -> tuple[int, dict]:
    """Turn `check_search_form`'s and `check_pinned_details`' results into
    exactly one of D-04's three states, applying this precedence exactly:

    1. **Inconclusive** (`EXIT_INCONCLUSIVE`) when the search-form result is
       unsettled, OR when `details_result["checked"] == 0`. Nothing was
       successfully observed, so there is nothing to call clean and
       nothing to alert on.
    2. **Drift** (`EXIT_DRIFT`) when any of: the search-form result has a
       non-empty `failed_fields`; `anchor_absent` is non-empty; or any
       field's absent-case list length equals `checked` (a load-bearing
       field absent across the whole checked set -- D-01's severity rule).
    3. **Clean** (`EXIT_CLEAN`) otherwise.

    The boundary is exact and tested on both sides: absent-count equal to
    `checked` is drift; absent-count one below `checked` is clean and
    still recorded in the verdict.

    When `checked < pinned`, `verdict["evidence"]` reads `"partial"`
    (`"full"` otherwise) -- an equal-but-thin verdict (few cases checked)
    is visible rather than implied; the unchecked count and per-case
    reasons are always readable via `verdict["pinned_details"]`.

    Both check results are always present in the returned verdict dict,
    in a fixed key order, even when one of them short-circuited the
    decision -- the structural guard against the canary silently
    degrading to a search-page-only check.
    """
    checked = details_result.get("checked", 0)
    pinned = details_result.get("pinned", 0)

    if not search_result.get("settled", False):
        verdict = "inconclusive"
        exit_code = EXIT_INCONCLUSIVE
        reason = "search_form result unsettled: " + str(search_result.get("reason", ""))
    elif checked == 0:
        verdict = "inconclusive"
        exit_code = EXIT_INCONCLUSIVE
        reason = "pinned_details checked zero cases"
    elif search_result.get("failed_fields"):
        verdict = "drift"
        exit_code = EXIT_DRIFT
        reason = f"search_form failed fields: {search_result['failed_fields']}"
    elif details_result.get("anchor_absent"):
        verdict = "drift"
        exit_code = EXIT_DRIFT
        reason = f"structural anchors absent on: {details_result['anchor_absent']}"
    else:
        whole_set_absent = [
            name
            for name in contract.CRM_LOAD_BEARING_FIELDS
            if len(details_result.get("absent_by_field", {}).get(name, [])) == checked
        ]
        if whole_set_absent:
            verdict = "drift"
            exit_code = EXIT_DRIFT
            reason = (
                "load-bearing field(s) absent across the whole checked set: "
                f"{whole_set_absent}"
            )
        else:
            verdict = "clean"
            exit_code = EXIT_CLEAN
            reason = "checked clean"

    result: dict = {
        "verdict": verdict,
        "exit_code": exit_code,
        "reason": reason,
        "evidence": "partial" if checked < pinned else "full",
        "run_at": _now_iso(),
        "search_form": search_result,
        "pinned_details": details_result,
    }
    return exit_code, result


# ---------------------------------------------------------------------------
# D-06 -- the git-excluded merge-by-heading markdown result file (Task 2).
# ---------------------------------------------------------------------------

# A git-excluded working artifact (D-06/D-21) -- never committed. `.planning/`
# is already excluded wholesale via `.git/info/exclude`, so no new exclude
# entry is needed. Phase 12 lifts reviewed findings into its own committed
# report; this file itself never becomes evidence. Mirrors
# `tools/live_preflight.py::PREFLIGHT_MD`'s construction and comment exactly.
CANARY_MD = (
    _REPO_ROOT
    / ".planning"
    / "phases"
    / "11-parse-drift-canary-completeness-signal"
    / "11-CANARY.md"
)


def _split_sections(md_text: str) -> dict[str, str]:
    """Split a canary markdown document into `{heading: body}` by its
    `## ` headings, in file order. Copied from
    `tools/live_preflight.py::_split_sections` verbatim -- same shape, only
    this module's own default path differs.
    """
    sections: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in md_text.splitlines():
        if line.startswith("## "):
            if current is not None:
                sections[current] = "\n".join(buf).strip() + "\n"
            current = line[3:].strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip() + "\n"
    return sections


def write_canary_md(new_sections: dict[str, str], path: Path = CANARY_MD) -> None:
    """Merge `new_sections` into `path` (default `CANARY_MD`) by heading.

    A heading this invocation did not touch survives untouched, and two
    runs over identical input produce a byte-identical, diffable file
    (headings re-emitted sorted -- Edge, CNRY-01 ordering) -- mirrors
    `tools/live_preflight.py::write_preflight_md`.
    """
    existing: dict[str, str] = {}
    if path.exists():
        existing = _split_sections(path.read_text(encoding="utf-8"))

    body_by_heading = dict(existing)
    body_by_heading.update(new_sections)

    lines = [
        "# Phase 11: Parse-Drift Canary -- Run History",
        "",
        "Merged across invocations by heading (D-06): an earlier run's findings",
        "survive a later, narrower invocation untouched. Counts, durations,",
        "status codes, exit codes, field names and CaseIDs only -- never a",
        "name, address, case caption, or attorney phone number (Phase 10 D-21,",
        "applied verbatim).",
        "",
    ]
    for heading in sorted(body_by_heading):
        lines.append(f"## {heading}")
        lines.append("")
        lines.append(body_by_heading[heading].rstrip())
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    _log(f"wrote {path}")


def _render_verdict_body(verdict: dict) -> str:
    """Render one markdown section body from a `decide_verdict` result.

    Counts, durations, status/exit codes, field names and CaseIDs only
    (D-06/D-21) -- never a parsed value, never an HTML excerpt. An excerpt
    from a real case page is exactly where a caption or a party name leaks
    (D-10's rejected alternative, restated here for the same reason).
    """
    search_result = verdict.get("search_form", {})
    details_result = verdict.get("pinned_details", {})
    failed_fields = search_result.get("failed_fields") or []
    absent_by_field = details_result.get("absent_by_field", {})

    lines = [f"Run at: {verdict.get('run_at', '')}", ""]
    lines.append(f"Verdict: {verdict.get('verdict')}")
    lines.append(f"Exit code: {verdict.get('exit_code')}")
    lines.append(f"Evidence: {verdict.get('evidence')}")
    lines.append(f"Reason: {verdict.get('reason', '')}")
    lines.append("")
    lines.append(f"Search-form settled: {search_result.get('settled')}")
    if search_result.get("skipped"):
        lines.append(f"Search-form skipped: {search_result['skipped']}")
    lines.append(f"Search-form failed fields: {failed_fields if failed_fields else 'none'}")
    lines.append(f"Search-form duration (s): {search_result.get('duration_s', 'n/a')}")
    lines.append("")
    lines.append(f"Pinned: {details_result.get('pinned', 0)}")
    lines.append(f"Checked: {details_result.get('checked', 0)}")
    lines.append(f"Unchecked: {details_result.get('unchecked', 0)}")
    lines.append(f"Pinned-details duration (s): {details_result.get('duration_s', 'n/a')}")
    lines.append(f"Anchor-absent CaseIDs: {details_result.get('anchor_absent', [])}")
    lines.append("")
    lines.append("Absent-CaseID list per load-bearing field (CRM_LOAD_BEARING_FIELDS order):")
    for name in contract.CRM_LOAD_BEARING_FIELDS:
        lines.append(f"- {name}: {absent_by_field.get(name, [])}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI (Task 1: argparse, dependency construction, warm-up wiring, exit code)
# ---------------------------------------------------------------------------


class _DetailFixtureSource:
    """Offline stand-in for the real `HttpxOdysseySource`, used only by
    `--detail-fixture` (D-16). `fetch_detail` returns the same committed
    HTML regardless of `case_id` -- the single pseudo-case the offline path
    runs `check_pinned_details` against. No network, no session state, and
    -- for a clean or inconclusive verdict -- no Redis either: the parse
    itself never depends on the demo stack being up. A drift verdict is the
    one exception: `main()` lazily builds a real Redis client at that point
    and attempts the same alert `XADD` a live run would, so the
    forced-drift walkthrough can prove the alert fires for real with no
    VPN, whether or not the demo stack happens to be running.
    """

    def __init__(self, html: str) -> None:
        self._html = html

    def fetch_detail(self, case_id: str) -> str:
        return self._html


def _log(msg: str) -> None:
    # stderr, never stdout: main()'s stdout contract is exactly one JSON
    # object (D-06) -- a human-readable log line on stdout would corrupt a
    # wrapper script's `json.loads(subprocess.run(...).stdout)`.
    print(f"[canary] {msg}", file=sys.stderr, flush=True)


def _publish_drift_alert(redis_client, verdict: dict) -> None:
    """D-09's whole alert: build `build_drift_alert_payload(verdict)` and
    `XADD` it onto `webhooks:deliver` via `xadd_webhook_event`. The canary
    opens no HTTP connection, computes no signature and implements no
    retry -- the existing `webhook-delivery` consumer
    (`src/webhook/consumer.py`) owns delivery, fresh-per-attempt signing,
    dual-secret rotation, bounded retry and PEL recovery, unchanged.

    D-13: called only from `main()`'s drift branch, with no deduplication,
    no fingerprint or TTL state and no clean-to-drift transition tracking
    anywhere in this function either. Every failing run alerts -- the canary
    is operator-invoked and scheduled canary infrastructure is out of scope
    (REQUIREMENTS.md), so an alert storm is unreachable, and a suppression
    mechanism's failure mode -- swallowing a genuine alert -- is the worse
    trade.

    D-14: the drift verdict never depends on this call succeeding, and
    exactly one WARN is logged per attempt, never a raised exception past
    `main`:

    - `redis_client` is `None`: no client could even be attempted. As of
      the 11-11 forced-drift-walkthrough fix, `main()` itself no longer
      passes `None` here for the offline `--detail-fixture` path -- that
      path now lazily builds a real client on the drift branch and only
      skips calling this function at all if that build itself fails
      (a malformed `REDIS_URL`), logging its own WARN at that point
      instead. This branch remains as a defensive fallback for any other
      caller that passes `None` directly.
    - The `XADD` itself raises `redis.RedisError` (Redis reachable but the
      publish failed): WARN naming the error, same "not published" family.
      Only `redis.RedisError` is caught by name here -- never a bare
      `except Exception` -- so an unrelated bug is never mistaken for a
      delivery hiccup.
    - The `XADD` succeeds but `WEBHOOK_URL` is unset: the event is durably
      queued regardless -- the stream is the buffer, never the destination
      -- and `WEBHOOK_URL` is read here purely to decide whether to WARN,
      never to gate the `XADD`. WARN naming `WEBHOOK_URL` and stating the
      queued event is still delivered once a destination is configured and
      the consumer restarts; this canary run never needs to be repeated.
      This is deliberately NOT `consume_webhooks`' "unset is a quiet no-op"
      semantic (`src/webhook/consumer.py` D-21): that is a success-path
      no-op on the delivery side, and importing it onto this failure path
      would make silence the report, which is exactly what D-14 forbids.
    """
    if redis_client is None:
        _log("drift alert not published: no Redis client available -- the drift verdict stands")
        return

    payload = build_drift_alert_payload(verdict)
    try:
        xadd_webhook_event(redis_client, payload)
    except redis.RedisError as exc:
        _log(
            f"drift alert not published: XADD failed ({type(exc).__name__}) "
            "-- the drift verdict stands, exit code unchanged"
        )
        return

    if not os.environ.get("WEBHOOK_URL"):
        _log(
            "drift alert queued on webhooks:deliver but WEBHOOK_URL is unset "
            "-- no destination configured yet; the queued event is still "
            "delivered once WEBHOOK_URL is set and the webhook consumer "
            "restarts. The drift verdict stands regardless."
        )


def main(argv: list[str] | None = None) -> int:
    """The canary's operator surface -- see this module's own docstring,
    the "Operator runbook." heading, for the full procedure.

    Builds every dependency exactly once per invocation and threads it into
    the check functions above -- never a module-level singleton, never
    constructed inside a check function -- so a test substitutes a fake by
    monkeypatching only this function's own builder call sites
    (`build_redis_client`/`build_odyssey_throttle`/`build_canary_source`),
    exactly like `tools/live_preflight.py::main`.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Parse-drift canary CLI (D-01/D-04/D-05/D-06, CNRY-01/02): fetches "
            "a pinned CaseID set through the shared Redis token bucket, runs "
            "the existing parser unchanged, and exits 0 (clean) / 2 (drift) / "
            "3 (inconclusive). See this module's own docstring, the "
            "'Operator runbook.' heading, for the full procedure."
        )
    )
    parser.add_argument(
        "--pins",
        type=Path,
        default=DEFAULT_PINS_PATH,
        help="Alternate canary_pins.json path (default: the committed file)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Cap on pinned detail pages fetched this run (default: all pinned)",
    )
    parser.add_argument(
        "--detail-fixture",
        type=Path,
        default=None,
        help="Offline mode: run the detail half against one committed local "
        "HTML file, no network and no Redis; search_form is reported as "
        "skipped rather than fetched",
    )
    parser.add_argument(
        "--no-alert",
        action="store_true",
        help="Compute and report the verdict but suppress the outbound "
        "drift alert (the alert call site itself is wired in a later plan)",
    )
    parser.add_argument(
        "--json-only",
        action="store_true",
        help="Print the JSON verdict and skip the markdown write",
    )
    args = parser.parse_args(argv)

    # The loader's own OdysseyError propagates with its message and the
    # offending file path intact -- never wrapped in a generic handler that
    # would hide which file was malformed (T-11-05).
    pins = load_canary_pins(args.pins)

    if args.detail_fixture is not None:
        html = args.detail_fixture.read_text(encoding="utf-8")
        pseudo_case_id = args.detail_fixture.stem
        fixture_source = _DetailFixtureSource(html)
        search_result: dict = {
            "settled": True,
            "skipped": "detail-fixture mode",
            "failed_fields": [],
        }
        details_result = check_pinned_details(fixture_source, [pseudo_case_id])
        # Offline mode builds no Redis client here -- only lazily, below,
        # and only if the verdict below turns out to be drift (D-16). A
        # clean or inconclusive offline run leaves this `None` for the rest
        # of `main()`, which is exactly what
        # test_main_detail_fixture_never_constructs_redis_client pins down.
        redis_client = None
    else:
        redis_client = build_redis_client()
        throttle = build_odyssey_throttle(redis_client)
        source = build_canary_source(throttle)
        # This is the whole reason tools/canary_pins.json carries the range
        # alongside the CaseIDs (D-02): CaseDetail.aspx authorizes only
        # cases in a session's most-recently-rendered search result.
        source.set_warmup_range(*pins.warmup_date_range)
        try:
            search_result = check_search_form(
                source,
                date_from=pins.warmup_date_range[0],
                date_to=pins.warmup_date_range[1],
            )
            details_result = check_pinned_details(source, pins.case_ids, limit=args.limit)
        except redis.RedisError as exc:
            # 11-12 live finding: a LIVE run's very first Odyssey request
            # goes through `self._throttle.acquire(...)` before either
            # check function's own `_INCONCLUSIVE_ERRORS` handling ever
            # gets a chance to run (`RedisTokenBucket.acquire` ->
            # `self._script(...)`, `src/throttle/redis_bucket.py`) -- an
            # unreachable Redis used to propagate all the way out of
            # `main()` as a raw `redis.exceptions.ConnectionError`
            # traceback with a Python-default exit code, instead of D-04's
            # three-state contract. A run that cannot reach its own shared
            # token bucket is precisely "could not check": settle it the
            # same way `check_search_form`'s own `_INCONCLUSIVE_ERRORS`
            # branch does -- an unsettled `search_result` naming the
            # failure, never a raised exception -- so `decide_verdict`'s
            # existing precedence (unsettled search_form -> inconclusive)
            # routes this to EXIT_INCONCLUSIVE with no new decision logic.
            # This also means the `EXIT_DRIFT`-gated alert branch below
            # structurally cannot fire for this path (D-13/T-11-28 stays
            # intact), and it is never reported as clean or drift (D-04).
            # `redis.RedisError` is the narrow base every redis-py
            # connection/timeout/response error subclasses -- never a bare
            # `except Exception`.
            _log(
                "live run inconclusive: could not reach the shared Redis "
                f"token bucket ({type(exc).__name__}: {exc}) -- the drift "
                "check never ran"
            )
            search_result = {
                "name": "search_form",
                "settled": False,
                "reason": f"[redis_unreachable] {type(exc).__name__}: {exc}",
                "fields": {},
                "failed_fields": [],
                "duration_s": 0.0,
            }
            details_result = {
                "name": "pinned_details",
                "pinned": len(pins.case_ids),
                "checked": 0,
                "unchecked": 0,
                "anchor_absent": [],
                "absent_by_field": {},
                "fallback_only": [],
                "per_case": [],
                "duration_s": 0.0,
            }

    exit_code, verdict = decide_verdict(search_result, details_result)

    print(json.dumps(verdict))
    if not args.json_only:
        write_canary_md({"## Parse-drift canary": _render_verdict_body(verdict)})

    # D-13, recorded here as well as in `_publish_drift_alert`'s own
    # docstring: every failing run alerts, deliberately with no
    # deduplication, no fingerprint/TTL state and no clean-to-drift
    # transition tracking anywhere in this call site. `--no-alert` computes
    # and reports the verdict exactly as above and suppresses only this call.
    if exit_code == EXIT_DRIFT and not args.no_alert:
        skip_alert = False
        if args.detail_fixture is not None:
            # The offline path's one and only Redis touchpoint (D-16,
            # closing the 11-08/11-09/11-11 contradiction the forced-drift
            # walkthrough surfaced): build a real client here, lazily, only
            # because the verdict above is drift and `--no-alert` was not
            # given. `build_redis_client()` itself opens no socket
            # (redis-py's `Redis.from_url` is lazy), so the only thing that
            # can raise here is a malformed `REDIS_URL` -- caught narrowly
            # as `ValueError`, never a bare `except Exception`. A
            # genuinely unreachable-but-well-formed Redis instead fails
            # later, inside `_publish_drift_alert`'s own `XADD` attempt,
            # which already downgrades `redis.RedisError` to a WARN
            # (D-14) -- so exactly one WARN is logged per run either way,
            # never both branches at once.
            try:
                redis_client = build_redis_client()
            except ValueError as exc:
                _log(
                    "drift alert not published: could not build a Redis "
                    f"client from REDIS_URL ({type(exc).__name__}: {exc}) "
                    "-- the drift verdict stands"
                )
                skip_alert = True
        if not skip_alert:
            _publish_drift_alert(redis_client, verdict)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
