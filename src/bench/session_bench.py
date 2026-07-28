"""Session-topology A/B benchmark closing ROADMAP Success Criterion #4
(QUEUE-05): does an independent Odyssey session per worker measurably beat
all workers sharing one, inside Phase 3's own `run_pool`?

`.planning/spikes/spike_sessions.py` measured this once, live, outside the
queue machinery: 8 sessions / 8 threads = 2.8x over 1 session / 8 threads.
`tests/test_worker_pool.py` proves only the STRUCTURAL half of QUEUE-05
(`source_builder` called exactly once per worker thread) and its own
docstring disclaims re-measuring the speedup. This module supplies the
missing measurement, network-free and reproducible, by driving the real
`src/queue/worker.py::run_pool` twice over the identical seeded work set --
once with each of the `workers` threads building its OWN source (one
session each), once with all `workers` threads sharing ONE pre-built source
(one session, shared) -- and reporting the wall-clock ratio.

**The measurement hazard this module is built around.**
`src/replay/transport.py::FixtureReplayTransport.handle_request` is a bare,
undelayed dict lookup with no shared state -- there is no server to
serialize against. A benchmark built directly on it would measure both arms
finishing in near-zero time, i.e. ~1.0x, which would look like evidence
that session topology does not matter, when in fact the benchmark simply
never modeled the mechanism (the portal's per-session writer lock) that
makes it matter. `SerializingReplayTransport` (below) exists solely to
close that hazard: it mints a DISTINCT `ASP.NET_SessionId` per session
establishment (`src/replay/happy_path.py::load_replay_fixtures()` otherwise
hands back one hardcoded `demo`-prefixed id to every client) and holds a
per-session-id lock across a declared `time.sleep(delay_s)` for every other
request, so requests sharing a session id genuinely serialize and requests
with distinct session ids genuinely parallelize.

**Modeled, not live -- and that is the primary artifact, not a placeholder
for one.** PROJECT.md: a demo needing the reviewer's machine to reach a
VPN-gated county portal "dies on the reviewer's machine". The CLI's bare
invocation (`main([])`, no flags) always runs the network-free modeled path
described above -- that default is unchanged by anything below.

**The opt-in live-portal arm (Plan 03-10), supplementary only.** Passing
`--live` (or `run_session_benchmark(..., live=True, throttle=...)` directly)
runs the SAME independent-vs-shared A/B against the real portal, through the
identical `source_builder` seam, as supplementary evidence that the modeled
speedup holds against the real thing. It changes nothing about the default:
SC#4 is closed by the modeled path alone. Reachable only behind two
independent gates -- `--live` (`store_true`, default `False`) and, for the
VPN-gated test suite, the `live` pytest marker (excluded by the project's
standard `pytest -m "not live"`) -- and structurally unable to bypass the
production Redis token bucket (`run_session_benchmark` raises unless the
live throttle `isinstance` is `RedisTokenBucket` on
`ODYSSEY_RATE_PER_SEC`/`ODYSSEY_BURST`). The request budget is declared
arithmetic (`live_request_budget`, 48 requests at the defaults), printed
before the first request fires. Any failed item or a breach of the
cumulative wall-clock `deadline_s` aborts the run cleanly -- no next pass,
no next arm, no published ratio -- rather than letting the pool's own
retry-on-`BlockedError` mapping (D-09) hammer a VPN drop into a retry storm.
A live result carries `target="live-portal"`, `passed=None`, and a
`pass_criterion` naming that no threshold applies (the portal is an
uncontrolled third party); it is written to its OWN
`{run_date}-session-topology-live.json` filename, never the modeled one.

**Operator runbook.** `python -m src.bench.session_bench --live
[--live-items N] [--live-deadline S] [--runs N]` -- requires VPN egress to
`odyssey.mctx.org` plus a running Redis (`REDIS_URL`) and Postgres
(`DATABASE_URL`). Prints the declared request budget before the first
request. On success, commits its own dated `-live.json`/`-live.md` artifact
pair alongside (never over) the modeled one; the numbers belong in
`03-10-SUMMARY.md` under a heading clearly marked `live-portal`, kept
separate from 03-09's modeled record. Running this is entirely optional --
ROADMAP Success Criterion #4 is already closed by 03-09's modeled artifact
without it.

**`src/queue/worker.py` is not modified.** Both arms are expressed purely
through `run_pool`'s existing `source_builder` injection seam -- Arm
"independent" passes a builder that mints a fresh source per thread (the
shape `_default_source_builder` produces in production); Arm "shared"
constructs exactly ONE source before the pass and hands every thread the
same instance. The system being measured is the shipped system.

**Integrity controls (do not weaken these).** The declared `delay_s` is
recorded in the artifact and never tuned to flatter the ratio. The reported
figure is the MEDIAN of the measured passes (never the best/min pass), with
every raw per-pass duration and the discarded warmup published alongside so
the median is re-derivable and cherry-picking is detectable. Both arms are
asserted to have completed the identical, full item count with zero failed
items before any ratio is computed. The 2.0x pass floor is compared as an
UNROUNDED float. A run that falls short of the floor still writes its
artifact and returns a non-zero exit -- an unfavourable number is
published, never suppressed.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import redis as redis_module

from src.bench.caseids import load_benchmark_caseids
from src.data.migrate import run_migrations
from src.data.pool import build_pool
from src.queue.finalize import count_by_status
from src.queue.worker import run_pool
from src.replay.happy_path import HAPPY_PATH_DIR, load_replay_fixtures
from src.replay.keys import SemanticKey, semantic_key
from src.sources.odyssey.errors import OdysseyError, UnmatchedFixtureError
from src.sources.odyssey.factory import build_source
from src.sources.odyssey.httpx_source import SEARCH
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC, InProcessTokenBucket
from src.throttle.redis_bucket import RedisTokenBucket

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

    from src.sources.odyssey.protocol import OdysseySource
    from src.throttle.interface import RateLimiter

__all__ = [
    "SESSION_COOKIE_NAME",
    "MIN_DELAY_S",
    "DEFAULT_DELAY_S",
    "DEFAULT_WORKERS",
    "DEFAULT_RUNS",
    "MIN_SPEEDUP",
    "MODELED_TARGET",
    "LIVE_TARGET",
    "DEFAULT_LIVE_ITEMS",
    "DEFAULT_LIVE_RUNS",
    "DEFAULT_LIVE_DEADLINE_S",
    "LIVE_PASS_CRITERION",
    "MODELED_WARMUP_DATE_RANGE",
    "LIVE_WARMUP_DATE_RANGE",
    "SerializingReplayTransport",
    "SessionArmResult",
    "SessionBenchResult",
    "load_benchmark_case_ids",
    "build_live_throttle",
    "live_request_budget",
    "run_session_benchmark",
    "render_session_table",
    "write_session_artifact",
    "build_session_bench_parser",
    "main",
]

# -- transport constants (Task 1) --------------------------------------------

SESSION_COOKIE_NAME = "ASP.NET_SessionId"
_ESTABLISHMENT_URL_SUFFIX = "/default.aspx"
MIN_DELAY_S = 0.01
DEFAULT_DELAY_S = 0.05

# -- harness constants (Task 2) ----------------------------------------------

DEFAULT_WORKERS = 8  # D-16's measured configuration; do not extrapolate.
DEFAULT_RUNS = 3  # D-05's 3-5 range; measured passes, excludes the warmup.
MIN_SPEEDUP = 2.0
MODELED_TARGET = "modeled-replay"

# -- live-arm constants (Plan 03-10) ------------------------------------------

LIVE_TARGET = "live-portal"
# 8 is the minimum that still gives all 8 workers one item each in the
# independent arm -- that is all the topology comparison needs; enlarging
# it silently would raise the portal load without changing the measurement.
DEFAULT_LIVE_ITEMS = 8
DEFAULT_LIVE_RUNS = 2
# An overall wall-clock ceiling across BOTH arms and every pass -- the
# harness's own abort guard (see `_check_live_abort`), distinct from
# `_MAX_WAIT_S`'s per-pass ceiling below.
DEFAULT_LIVE_DEADLINE_S = 120.0
LIVE_PASS_CRITERION = (
    "no threshold applies -- the live portal is an uncontrolled third-party "
    "target, so this run is supplementary evidence only, never a pass/fail "
    "measurement; the 2.0x floor stays modeled-only"
)

# 10-08 fix: `_seed_pass`'s date range doubles as BOTH the seeded job's
# `date_from`/`date_to` (which `run_pool` warms every worker's session up
# with, per D-12/10-07's `set_warmup_range`) AND, on the modeled arm only,
# the replay-fixture lookup key -- the committed
# `tests/fixtures/happy_path/search_*.json` sidecars are keyed to the exact
# full-month range below, midpoint-split. Narrowing that ONE range for both
# arms at once would silently break the modeled path's fixture matching, so
# the two arms get their OWN range: the modeled default stays byte-for-byte
# what 03-09/03-10 shipped and tested; only the live arm's range narrows.
MODELED_WARMUP_DATE_RANGE = ("06/01/2026", "06/30/2026")
# The narrowest literal range containing every one of the 10 "core" pinned
# CaseIDs in `tests/fixtures/benchmark_caseids.json` (all filed 06/01 or
# 06/02/2026 -- confirmed against this phase's own harvested `cases` table
# with zero live requests; see 10-FRICTION-LOG.md) that also resolves in
# ONE search, well under the 200-row cap D-17 already measured live
# (06/01-06/15 = 108 rows, not truncated -- a 2-day slice of that half is a
# small fraction of it, so this range cannot possibly need chunking
# either). A single-search, unchunked result is unconditionally the
# session's last-rendered search, so every pinned CaseID this range's
# warm-up touches is authorized for CaseDetail.aspx (D-12's mechanism).
# The 11th pinned entry, `2836386`, was added later over a DIFFERENT,
# non-June date range (`01/01/2026`-`07/17/2026` per its own provenance
# note in `tests/fixtures/benchmark_caseids.json`) specifically because no
# June case had a confidential address -- it is not part of the June
# harvest's `cases` table at all, and `--live-items`'s default of 8 never
# reaches it (`load_benchmark_caseids()`'s first 8 entries are all "core"),
# so it does not need to be covered by this range.
LIVE_WARMUP_DATE_RANGE = ("06/01/2026", "06/02/2026")

# A worker thread's own idle-poll cadence inside run_pool (worker.py's own
# `poll_interval`), and this module's own completion-poll cadence -- both
# deliberately small: they add a constant to BOTH arms alike, so any
# residual bias can only ever understate the measured speedup, never
# inflate it (the safe direction for a measurement bias to run).
_RUN_POOL_POLL_INTERVAL_S = 0.01
_COMPLETION_POLL_INTERVAL_S = 0.005
_MAX_WAIT_S = 120.0

_REPO_ROOT = Path(__file__).resolve().parents[2]


# -----------------------------------------------------------------------------
# Task 1: SerializingReplayTransport
# -----------------------------------------------------------------------------


class SerializingReplayTransport(httpx.BaseTransport):
    """A benchmark-only replay target modeling the portal's per-session
    writer lock (`.planning/spikes/spike_sessions.py`'s measured mechanism)
    -- NOT a general-purpose replay transport, and NOT used by the demo or
    production replay paths, which keep the stateless, per-key-state-free
    `FixtureReplayTransport` (`src/replay/transport.py`, D-12).

    Two request paths:

    - **Session establishment** (`GET` to `SEARCH`, or any GET whose URL
      ends in `/default.aspx`): answered immediately, undelayed and
      unserialized -- establishing a session is a parallel operation on the
      real portal, and delaying it would add a constant to both arms that
      only compresses the measured ratio. Mints a fresh, monotonically
      numbered `ASP.NET_SessionId` and returns it as a `Set-Cookie` on a
      response carrying the matching fixture's body. Overriding the cookie
      is load-bearing: `load_replay_fixtures()` hands back one hardcoded
      `demo`-prefixed session id, so without the mint every client in BOTH
      arms would share one identity and the benchmark would measure ~1.0x
      for both.
    - **Every other request**: requires an `ASP.NET_SessionId` cookie on
      the request; a request with none raises a typed `OdysseyError`
      naming the method and URL -- a non-establishment request with no
      session identity means the harness is not exercising the mechanism
      under test, and must fail loudly rather than be served instantly.
      Acquires that session id's own `threading.Lock` (created on first
      use), holds it across a declared `time.sleep(delay_s)` plus the
      fixture lookup, then releases -- so two requests sharing a session id
      serialize behind one lock, and two requests with distinct session ids
      proceed in parallel. A fixture miss still raises
      `UnmatchedFixtureError`, never a synthesized response and never a
      socket (D-11's no-network-fallthrough guarantee is preserved).
    """

    def __init__(self, fixtures: Mapping[SemanticKey, httpx.Response], delay_s: float) -> None:
        self._fixtures = fixtures
        self._delay_s = delay_s
        self._session_counter = 0
        self._session_locks: dict[str, threading.Lock] = {}
        # Guards both the session-id counter and creation of a new
        # per-session lock -- the plan's own "under the same threading.Lock"
        # requirement for both mint and first-use lock creation.
        self._lock = threading.Lock()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._is_establishment(request):
            return self._handle_establishment(request)
        return self._handle_serialized(request)

    @staticmethod
    def _is_establishment(request: httpx.Request) -> bool:
        if request.method.upper() != "GET":
            return False
        url = str(request.url)
        return url == SEARCH or url.endswith(_ESTABLISHMENT_URL_SUFFIX)

    def _lookup_fixture(self, request: httpx.Request) -> httpx.Response:
        key = semantic_key(request)
        try:
            return self._fixtures[key]
        except KeyError:
            raise UnmatchedFixtureError(request.method, str(request.url), key) from None

    def _handle_establishment(self, request: httpx.Request) -> httpx.Response:
        base = self._lookup_fixture(request)
        with self._lock:
            self._session_counter += 1
            session_id = f"bench-session-{self._session_counter:012d}"
        return httpx.Response(
            200,
            request=request,
            text=base.text,
            headers=[
                ("set-cookie", f"{SESSION_COOKIE_NAME}={session_id}; Path=/"),
                ("set-cookie", ".ASPXFORMSPUBLICACCESS=1; Path=/"),
            ],
        )

    @staticmethod
    def _extract_session_id(request: httpx.Request) -> str | None:
        cookie_header = request.headers.get("cookie", "")
        for part in cookie_header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE_NAME and value:
                return value
        return None

    def _session_lock(self, session_id: str) -> threading.Lock:
        with self._lock:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_id] = lock
            return lock

    def _handle_serialized(self, request: httpx.Request) -> httpx.Response:
        session_id = self._extract_session_id(request)
        if session_id is None:
            raise OdysseyError(
                f"no {SESSION_COOKIE_NAME} cookie on non-establishment request: "
                f"{request.method} {request.url} -- SerializingReplayTransport only "
                "serves requests carrying a minted session identity"
            )
        lock = self._session_lock(session_id)
        with lock:
            time.sleep(self._delay_s)
            return self._lookup_fixture(request)


# -----------------------------------------------------------------------------
# Task 2: the A/B harness over run_pool
# -----------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionArmResult:
    """One arm's ("independent" or "shared") leg of a session-topology run."""

    arm: str
    workers: int
    item_count: int
    warmup_duration_s: float
    run_durations_s: tuple[float, ...]
    median_s: float
    min_s: float
    max_s: float
    items_completed: tuple[int, ...]


@dataclass(frozen=True)
class SessionBenchResult:
    """A full session-topology benchmark run: both arms plus the ratio.

    `target`, `passed`, and `pass_criterion` are mode-agnostic fields: for a
    modeled run `target` is `MODELED_TARGET`, `passed` is a real bool, and
    `pass_criterion` names the 2.0x floor. For a live run (Plan 03-10)
    `target` is `LIVE_TARGET`, `passed` is always `None` (no threshold
    applies against an uncontrolled portal), and `pass_criterion` is
    `LIVE_PASS_CRITERION`. `delay_s` is `float | None` because an artificial
    delay is meaningless against a real server -- `None` on a live result.
    `request_budget` is `None` for a modeled run (the concept does not
    apply network-free) and the declared `live_request_budget(...)` value
    for a live run.
    """

    run_date: str
    target: str
    workers: int
    item_count: int
    delay_s: float | None
    runs: int
    case_ids: tuple[str, ...]
    arms: tuple[SessionArmResult, ...]
    speedup: float
    passed: bool | None
    pass_criterion: str
    request_budget: int | None = None


def _utc_now_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def load_benchmark_case_ids() -> tuple[str, ...]:
    """Every CaseID from the committed `tests/fixtures/happy_path/detail_*.json`
    sidecars, sorted for a deterministic pass order (11 committed CaseIDs
    today). Reproduces `tools/seed_demo_work_items.py::seed_from_detail_fixtures`'s
    extraction logic locally rather than importing it -- `src/` must not
    depend on `tools/`, the same rule `src/bench/runner.py` applies to
    `tests/`. Raises `OdysseyError` naming the directory if the list is
    empty -- never silently benchmarks over zero items.
    """
    case_ids: list[str] = []
    for sidecar_path in sorted(HAPPY_PATH_DIR.glob("detail_*.json")):
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        case_id = sidecar.get("semantic_key", {}).get("fields", {}).get("CaseID")
        if case_id:
            case_ids.append(case_id)
    if not case_ids:
        raise OdysseyError(
            f"no detail_*.json CaseIDs found under {HAPPY_PATH_DIR} -- cannot run the "
            "session-topology benchmark over zero items"
        )
    return tuple(sorted(case_ids))


class _NullEnricher:
    """A `McadEnricher`-shaped stub that never opens a socket and always
    reports no match -- mirrors `tests/test_worker_pool.py::_StubEnricher`.
    This benchmark measures `run_pool`'s session-topology mechanism, not
    MCAD's own behavior (Plan 05's test surface)."""

    def lookup(self, full_name: str, case_number: str | None = None) -> dict | None:
        return None


_INSERT_JOB_SQL = """
INSERT INTO jobs (source, date_from, date_to) VALUES (%(source)s, %(date_from)s, %(date_to)s)
RETURNING id
"""

_INSERT_WORK_ITEM_SQL = """
INSERT INTO work_items (job_id, case_id) VALUES (%(job_id)s, %(case_id)s)
ON CONFLICT (job_id, case_id) DO NOTHING
"""


def _seed_pass(
    pool: "ConnectionPool",
    case_ids: Sequence[str],
    *,
    date_range: tuple[str, str] = MODELED_WARMUP_DATE_RANGE,
) -> int:
    """Seed one fresh `jobs` row plus one `work_items` row per `case_ids`
    entry, for a single benchmark pass. Mirrors `tools/seed_demo_work_items.py`'s
    `ON CONFLICT (job_id, case_id) DO NOTHING` idiom locally -- `src/` must
    not import from `tools/`.

    `date_range` is `(date_from, date_to)`, both MM/DD/YYYY (10-07 retry
    fix, second pass): `run_pool` now looks up the seeded job's own date
    range and warms each worker's session up with it
    (`HttpxOdysseySource.set_warmup_range`), so an ISO-format placeholder
    here would raise `IncompleteCaseError` out of `parse_court_date` before
    a single request.

    Defaults to `MODELED_WARMUP_DATE_RANGE`, which matches this project's
    own replay window and resolves against the committed
    `tests/fixtures/happy_path/` search fixtures the modeled path's
    `SerializingReplayTransport` already loads via `load_replay_fixtures()`.
    `run_session_benchmark` passes `LIVE_WARMUP_DATE_RANGE` instead on the
    live path (10-08 fix): the modeled range needs 200-row-cap chunking and
    every pinned CaseID sits outside its last-rendered (authorizing) half,
    so it can never pass live -- see `LIVE_WARMUP_DATE_RANGE`'s own
    docstring for the fully deterministic root cause this replaced.
    """
    date_from, date_to = date_range
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                _INSERT_JOB_SQL,
                {"source": "session-bench", "date_from": date_from, "date_to": date_to},
            )
            (job_id,) = cur.fetchone()
            for case_id in case_ids:
                cur.execute(_INSERT_WORK_ITEM_SQL, {"job_id": job_id, "case_id": case_id})
    return job_id


def _wait_until_terminal(pool: "ConnectionPool", job_id: int, poll_interval: float) -> None:
    """Block until `job_id` has zero `pending` and zero `claimed` work_items,
    or raise after `_MAX_WAIT_S` -- a defensive ceiling against a hung pass
    (e.g. an uncaught exception inside a worker thread) blocking the
    benchmark forever rather than surfacing a diagnosable failure."""
    deadline = time.monotonic() + _MAX_WAIT_S
    while True:
        counts = count_by_status(pool, job_id)
        if counts["pending"] == 0 and counts["claimed"] == 0:
            return
        if time.monotonic() > deadline:
            raise OdysseyError(
                f"session benchmark job_id={job_id} did not reach terminal within "
                f"{_MAX_WAIT_S}s -- last counts={counts}"
            )
        time.sleep(poll_interval)


def _make_independent_builder(
    bucket: "RateLimiter", transport: httpx.BaseTransport
) -> Callable[[], Callable[[], "OdysseySource"]]:
    """Arm "independent": each of the `workers` threads mints its OWN
    `httpx.Client` (and therefore its own session) -- the shape
    `_default_source_builder` produces in production."""

    def _factory() -> Callable[[], "OdysseySource"]:
        return lambda: build_source(throttle=bucket, transport=transport)

    return _factory


def _make_shared_builder(
    bucket: "RateLimiter", transport: httpx.BaseTransport
) -> Callable[[], Callable[[], "OdysseySource"]]:
    """Arm "shared": construct exactly ONE source before the pass, then hand
    every one of the `workers` threads that SAME instance -- one client,
    one cookie jar, one session, for the whole pass."""

    def _factory() -> Callable[[], "OdysseySource"]:
        shared_source = build_source(throttle=bucket, transport=transport)
        return lambda: shared_source

    return _factory


def _check_live_abort(
    counts: Mapping[str, int],
    *,
    started_at: float,
    deadline_s: float,
    arm: str,
    pass_idx: int,
) -> None:
    """The live arm's OWN abort guard -- checked after every pass, never
    trusting `run_pool` to stop on its own.

    `src/queue/worker.py::_process_item`'s D-09 mapping turns a
    `BlockedError` (exactly what a VPN drop mid-run looks like) into a
    retryable requeue with backoff, so the pool keeps working the item
    within its retry budget rather than stopping. This predicate is the
    harness's stop signal instead: raises a typed `OdysseyError` naming
    which condition tripped, at which pass and arm, if this pass reported
    ANY failed item, or if wall-clock elapsed since `started_at` exceeds
    `deadline_s` -- the latter spans the WHOLE live run (both arms, every
    pass), not just this one pass. An aborted run raises rather than
    returning a partial ratio: no next pass, no next arm, nothing
    published.
    """
    if counts["failed"]:
        raise OdysseyError(
            f"live session benchmark arm={arm!r} pass={pass_idx} had "
            f"{counts['failed']} failed item(s) -- aborting rather than retrying "
            "into the live portal"
        )
    elapsed = time.monotonic() - started_at
    if elapsed > deadline_s:
        raise OdysseyError(
            f"live session benchmark arm={arm!r} pass={pass_idx} exceeded its "
            f"{deadline_s}s deadline (elapsed {elapsed:.1f}s) -- aborting rather than "
            "continuing against the live portal"
        )


def _run_arm(
    pool: "ConnectionPool",
    bucket: "RateLimiter",
    enricher: "_NullEnricher",
    arm: str,
    make_source_builder: Callable[[], Callable[[], "OdysseySource"]],
    *,
    workers: int,
    runs: int,
    case_ids: Sequence[str],
    live: bool = False,
    deadline_s: float = DEFAULT_LIVE_DEADLINE_S,
    live_started_at: float | None = None,
    date_range: tuple[str, str] = MODELED_WARMUP_DATE_RANGE,
) -> SessionArmResult:
    """Run `runs + 1` passes (1 discarded warmup + `runs` measured) of
    `run_pool` at `workers` concurrency over a fresh seed of `case_ids` each
    pass, timing the wall-clock span from `run_pool`'s submission to every
    seeded item reaching terminal. Raises `OdysseyError` if any pass leaves
    a failed item -- a ratio computed over a run with failures is not a
    measurement of session topology.

    When `live` is True, the modeled path's inline failed-item check is
    replaced by `_check_live_abort`, which ALSO enforces `deadline_s` as a
    cumulative wall-clock ceiling across the whole live run (see that
    function's docstring) -- the modeled path is untouched either way.

    `date_range` is forwarded to `_seed_pass` verbatim each pass --
    `run_session_benchmark` passes `LIVE_WARMUP_DATE_RANGE` here on the live
    path and leaves the `MODELED_WARMUP_DATE_RANGE` default in place on the
    modeled path (10-08 fix).
    """
    item_count = len(case_ids)
    run_durations: list[float] = []
    items_completed: list[int] = []

    for pass_idx in range(runs + 1):
        job_id = _seed_pass(pool, case_ids, date_range=date_range)
        source_builder = make_source_builder()
        stop_event = threading.Event()

        started_at = time.perf_counter()
        handle = run_pool(
            pool,
            bucket,
            enricher,
            job_id,
            concurrency=workers,
            source_builder=source_builder,
            poll_interval=_RUN_POOL_POLL_INTERVAL_S,
            stop_event=stop_event,
        )
        try:
            _wait_until_terminal(pool, job_id, _COMPLETION_POLL_INTERVAL_S)
        finally:
            handle.shutdown(wait=True)
        run_durations.append(time.perf_counter() - started_at)

        counts = count_by_status(pool, job_id)
        if live:
            _check_live_abort(
                counts,
                started_at=live_started_at,
                deadline_s=deadline_s,
                arm=arm,
                pass_idx=pass_idx,
            )
        elif counts["failed"]:
            raise OdysseyError(
                f"session benchmark arm={arm!r} pass={pass_idx} job_id={job_id} had "
                f"{counts['failed']} failed item(s) -- refusing to compute a ratio over "
                "a run with failures"
            )
        items_completed.append(counts["done"])

    warmup_duration, *measured_durations = run_durations
    _warmup_completed, *measured_completed = items_completed
    median = statistics.median(measured_durations)
    return SessionArmResult(
        arm=arm,
        workers=workers,
        item_count=item_count,
        warmup_duration_s=warmup_duration,
        run_durations_s=tuple(measured_durations),
        median_s=median,
        min_s=min(measured_durations),
        max_s=max(measured_durations),
        items_completed=tuple(measured_completed),
    )


def _assert_equal_completed_work(independent: SessionArmResult, shared: SessionArmResult) -> None:
    """Refuse to compare the two arms' durations unless they did the SAME
    amount of work: identical `item_count`, and every measured pass's
    `items_completed` equal to that count. A ratio over unequal work is not
    a measurement -- it is refused, never reported."""
    if independent.item_count != shared.item_count:
        raise OdysseyError(
            f"arms measured different item counts: independent={independent.item_count} "
            f"shared={shared.item_count} -- refusing to compute a ratio over unequal work"
        )
    expected = independent.item_count
    for arm_result in (independent, shared):
        if any(count != expected for count in arm_result.items_completed):
            raise OdysseyError(
                f"arm={arm_result.arm!r} items_completed does not equal item_count="
                f"{expected} for every measured pass: {arm_result.items_completed}"
            )


def _compute_speedup(independent: SessionArmResult, shared: SessionArmResult) -> float:
    """`shared.median_s / independent.median_s`, refusing a zero or negative
    independent-arm median rather than dividing by it."""
    if independent.median_s <= 0.0:
        raise OdysseyError(
            f"independent arm median_s={independent.median_s} is <= 0.0 -- refusing to "
            "compute a speedup ratio"
        )
    return shared.median_s / independent.median_s


def build_live_throttle(redis_client) -> RedisTokenBucket:
    """The ONLY throttle a live run may use: `RedisTokenBucket` on the
    production per-host politeness constants imported from
    `src/throttle/interface.py` (never a benchmark-local number), mirroring
    `src/queue/worker.py::main`'s own wiring exactly. `run_session_benchmark`
    structurally refuses any other throttle type on the live path -- this
    function exists so callers never have to hand-assemble the one
    acceptable shape themselves."""
    return RedisTokenBucket(redis_client, ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)


def live_request_budget(items: int, runs: int) -> int:
    """The live arm's declared request budget: `items` CaseIDs, times 2 arms
    (independent + shared), times (1 discarded warmup + `runs` measured
    passes). At the defaults (8 items, 2 measured passes) this is 48 --
    printed before the first request fires and recorded on the result, so
    an operator sees the portal load they are about to cause."""
    return items * 2 * (1 + runs)


def run_session_benchmark(
    pool: "ConnectionPool",
    *,
    workers: int = DEFAULT_WORKERS,
    runs: int = DEFAULT_RUNS,
    delay_s: float = DEFAULT_DELAY_S,
    case_ids: Sequence[str] | None = None,
    live: bool = False,
    throttle: "RateLimiter | None" = None,
    deadline_s: float = DEFAULT_LIVE_DEADLINE_S,
) -> SessionBenchResult:
    """Run the two-arm session-topology benchmark and return the full,
    real `SessionBenchResult`. See module docstring for the full rationale.

    With `live=False` (the default), behavior is byte-for-byte what 03-09
    shipped -- `delay_s`, `runs`, and item-count-vs-`workers` validated up
    front, a `SerializingReplayTransport` target, an `InProcessTokenBucket`,
    `target=MODELED_TARGET`, a real bool `passed`, and a float `delay_s`.

    With `live=True` (Plan 03-10): `throttle` MUST be a `RedisTokenBucket`
    (checked FIRST, before `pool` or any CaseID is ever touched) or this
    raises `OdysseyError` naming the required type -- the modeled path's
    non-blocking `InProcessTokenBucket` must never leak onto the live path.
    `transport=None` so `build_source` reaches the real portal through the
    SAME `source_builder` seam the modeled arms use. CaseIDs default to
    Phase 1's committed pinned list (`src/bench/caseids.py`) truncated to
    `DEFAULT_LIVE_ITEMS`, not run_session_benchmark's own fixture-derived
    default. `delay_s` on the result is `None` (an artificial delay is
    meaningless against a real server). Each pass is checked by
    `_check_live_abort` -- any failed item, or a cumulative `deadline_s`
    breach across the whole run, aborts before the next pass or arm and
    raises rather than returning a partial ratio. `target=LIVE_TARGET`,
    `passed=None`, and `pass_criterion=LIVE_PASS_CRITERION` -- the 2.0x
    floor is never applied here.
    """
    if live:
        if not isinstance(throttle, RedisTokenBucket):
            got = "None" if throttle is None else type(throttle).__name__
            raise OdysseyError(
                "a live run's throttle must be a RedisTokenBucket on the production "
                f"ODYSSEY_RATE_PER_SEC/ODYSSEY_BURST constants (got {got}) -- the "
                "modeled path's non-blocking InProcessTokenBucket must never leak "
                "onto the live path"
            )
    if runs < 2:
        raise OdysseyError(
            f"runs must be >= 2 (1 discarded warmup + at least 1 measured); got {runs}"
        )

    if live:
        ids = (
            tuple(case_ids)
            if case_ids is not None
            else tuple(load_benchmark_caseids()[:DEFAULT_LIVE_ITEMS])
        )
    else:
        if delay_s < MIN_DELAY_S:
            raise OdysseyError(
                f"delay_s must be >= {MIN_DELAY_S} (got {delay_s}) -- a smaller delay risks a "
                "jitter-dominated, structurally meaningless ratio"
            )
        ids = tuple(case_ids) if case_ids is not None else load_benchmark_case_ids()

    if len(ids) < workers:
        raise OdysseyError(
            f"item_count ({len(ids)}) must be >= workers ({workers}) -- fewer items than "
            "workers would leave sessions idle, producing a structurally meaningless ratio"
        )

    enricher = _NullEnricher()

    if live:
        request_budget = live_request_budget(len(ids), runs)
        print(
            f"live-portal session-topology run: declared request budget = "
            f"{request_budget} requests ({len(ids)} items x 2 arms x (1 warmup + "
            f"{runs} measured passes)) against odyssey.mctx.org, throttled at "
            f"{ODYSSEY_RATE_PER_SEC:.1f} req/s (burst {ODYSSEY_BURST})",
            flush=True,
        )
        transport = None
        bucket = throttle
        result_delay_s = None
        live_started_at = time.monotonic()
    else:
        request_budget = None
        transport = SerializingReplayTransport(load_replay_fixtures(), delay_s)
        bucket = InProcessTokenBucket(1000.0, 1000)
        result_delay_s = delay_s
        live_started_at = None

    date_range = LIVE_WARMUP_DATE_RANGE if live else MODELED_WARMUP_DATE_RANGE

    independent = _run_arm(
        pool,
        bucket,
        enricher,
        "independent",
        _make_independent_builder(bucket, transport),
        workers=workers,
        runs=runs,
        case_ids=ids,
        live=live,
        deadline_s=deadline_s,
        live_started_at=live_started_at,
        date_range=date_range,
    )
    shared = _run_arm(
        pool,
        bucket,
        enricher,
        "shared",
        _make_shared_builder(bucket, transport),
        workers=workers,
        runs=runs,
        case_ids=ids,
        live=live,
        deadline_s=deadline_s,
        live_started_at=live_started_at,
        date_range=date_range,
    )

    _assert_equal_completed_work(independent, shared)
    speedup = _compute_speedup(independent, shared)

    if live:
        target = LIVE_TARGET
        passed = None
        pass_criterion = LIVE_PASS_CRITERION
    else:
        target = MODELED_TARGET
        passed = speedup >= MIN_SPEEDUP
        pass_criterion = f"speedup (shared_median_s / independent_median_s) >= {MIN_SPEEDUP}x"

    return SessionBenchResult(
        run_date=_utc_now_compact(),
        target=target,
        workers=workers,
        item_count=len(ids),
        delay_s=result_delay_s,
        runs=runs,
        case_ids=ids,
        arms=(independent, shared),
        speedup=speedup,
        passed=passed,
        pass_criterion=pass_criterion,
        request_budget=request_budget,
    )


def _render_arm_rows(result: SessionBenchResult) -> list[str]:
    lines = ["| Arm | Workers | Item Count | Median | Min-Max |", "|---|---|---|---|---|"]
    for arm_result in result.arms:
        lines.append(
            f"| {arm_result.arm} | {arm_result.workers} | {arm_result.item_count} | "
            f"{arm_result.median_s:.3f}s | {arm_result.min_s:.3f}s-{arm_result.max_s:.3f}s |"
        )
    return lines


def _render_live_session_table(result: SessionBenchResult) -> str:
    """A live result's header names the live-portal target, the declared
    request budget, and states plainly that no pass threshold applies here
    and this run is supplementary to 03-09's modeled artifact -- the two
    numbers must never be read as interchangeable."""
    lines: list[str] = []
    lines.append("## Session-Topology Benchmark -- live-portal target (supplementary)")
    lines.append("")
    lines.append(
        f"- **Target:** `{result.target}` -- a LIVE measurement against the real "
        "`odyssey.mctx.org` portal, driving the SAME `run_pool`/`source_builder` seam "
        "the modeled arms use. This is SUPPLEMENTARY evidence on top of 03-09's "
        "modeled-replay artifact, which alone closes ROADMAP Success Criterion #4."
    )
    lines.append(f"- **Run date:** {result.run_date}")
    lines.append(f"- **Workers:** {result.workers}")
    lines.append(f"- **Item count:** {result.item_count}")
    lines.append(f"- **Measured passes:** {result.runs} (plus 1 discarded warmup)")
    lines.append(f"- **Declared request budget:** {result.request_budget} requests")
    lines.append(f"- **Pass criterion:** {result.pass_criterion}")
    lines.append("")
    lines.extend(_render_arm_rows(result))
    lines.append("")
    lines.append(
        f"**Speedup (shared_median / independent_median): {result.speedup:.2f}x -- "
        "no pass/fail verdict; see pass criterion above.**"
    )
    return "\n".join(lines) + "\n"


def render_session_table(result: SessionBenchResult) -> str:
    """Render `result` as a markdown table. A modeled result's header states
    the modeled-target caveat in plain words, plus the pass floor, the
    modeled ceiling (the worker count), and the declared `delay_s` -- so the
    number can never be read detached from the conditions that produced it.
    A live result (`target == LIVE_TARGET`) renders via
    `_render_live_session_table` instead -- see that function's docstring.
    """
    if result.target == LIVE_TARGET:
        return _render_live_session_table(result)

    lines: list[str] = []
    lines.append("## Session-Topology Benchmark -- modeled-replay target")
    lines.append("")
    lines.append(
        f"- **Target:** `{result.target}` -- a replay transport modeling the live "
        "portal's per-session writer lock (`.planning/spikes/spike_sessions.py`'s "
        f"measured mechanism) at a declared delay of {result.delay_s:.3f}s per "
        "serialized request. This is a reproduction of the mechanism inside Phase 3's "
        "`run_pool`, NOT a live-portal measurement."
    )
    lines.append(f"- **Run date:** {result.run_date}")
    lines.append(f"- **Workers:** {result.workers}")
    lines.append(f"- **Item count:** {result.item_count}")
    lines.append(f"- **Measured passes:** {result.runs} (plus 1 discarded warmup)")
    lines.append(f"- **Pass floor:** {result.pass_criterion}")
    lines.append(f"- **Modeled ceiling (worker count):** {result.workers}x")
    lines.append("")
    lines.extend(_render_arm_rows(result))
    lines.append("")
    verdict = "PASS" if result.passed else "FAIL"
    lines.append(
        f"**Speedup (shared_median / independent_median): {result.speedup:.2f}x -- {verdict}**"
    )
    return "\n".join(lines) + "\n"


def _arm_to_dict(arm_result: SessionArmResult) -> dict:
    return {
        "arm": arm_result.arm,
        "workers": arm_result.workers,
        "item_count": arm_result.item_count,
        "warmup_duration_s": arm_result.warmup_duration_s,
        "run_durations_s": list(arm_result.run_durations_s),
        "median_s": arm_result.median_s,
        "min_s": arm_result.min_s,
        "max_s": arm_result.max_s,
        "items_completed": list(arm_result.items_completed),
    }


def _result_to_dict(result: SessionBenchResult) -> dict:
    return {
        "run_date": result.run_date,
        "target": result.target,
        "workers": result.workers,
        "item_count": result.item_count,
        "delay_s": result.delay_s,
        "runs": result.runs,
        "case_ids": list(result.case_ids),
        "arms": [_arm_to_dict(a) for a in result.arms],
        "speedup": result.speedup,
        "passed": result.passed,
        "pass_criterion": result.pass_criterion,
        "request_budget": result.request_budget,
    }


_MODELED_ARTIFACT_SUFFIX = "-session-topology.json"
_LIVE_ARTIFACT_SUFFIX = "-session-topology-live.json"


def _assert_artifact_filename_matches_target(result: SessionBenchResult, filename: str) -> None:
    """Structural guard (Phase 1 D-17/D-23's preference for a check that
    fails loudly over a convention the caller must remember): a live result
    must never land on the modeled filename shape, and vice versa. Raises
    `OdysseyError` naming both the target and the offending filename rather
    than silently writing there -- the two artifacts must never be
    confusable on disk."""
    is_live_filename = filename.endswith(_LIVE_ARTIFACT_SUFFIX)
    if result.target == LIVE_TARGET and not is_live_filename:
        raise OdysseyError(
            f"refusing to write a live-target ({LIVE_TARGET!r}) result to a non-live "
            f"artifact filename {filename!r} -- the modeled and live artifacts must "
            "never be confusable on disk"
        )
    if result.target == MODELED_TARGET and is_live_filename:
        raise OdysseyError(
            f"refusing to write a modeled-target ({MODELED_TARGET!r}) result to a live "
            f"artifact filename {filename!r} -- the modeled and live artifacts must "
            "never be confusable on disk"
        )


def _artifact_filename(result: SessionBenchResult) -> str:
    """Derive the dated artifact filename from `result.target` -- distinct
    suffixes so the modeled and live artifacts can never overwrite or merge
    with one another, then re-verified by
    `_assert_artifact_filename_matches_target` before being handed back."""
    if result.target == LIVE_TARGET:
        filename = f"{result.run_date}{_LIVE_ARTIFACT_SUFFIX}"
    elif result.target == MODELED_TARGET:
        filename = f"{result.run_date}{_MODELED_ARTIFACT_SUFFIX}"
    else:
        raise OdysseyError(
            f"unknown SessionBenchResult.target {result.target!r} -- cannot derive an "
            "artifact filename"
        )
    _assert_artifact_filename_matches_target(result, filename)
    return filename


def write_session_artifact(result: SessionBenchResult, directory: Path) -> Path:
    """Write `result` as the dated JSON artifact under `directory`, mirroring
    `src/bench/report.py::write_artifact`'s dated-accumulating convention --
    successive runs accumulate, never overwrite. Every field is present,
    including both arms' full `run_durations_s` and `items_completed`
    tuples, so the median is re-derivable from the artifact alone.

    The filename is derived from `result.target`
    (`{run_date}-session-topology.json` for a modeled result,
    `{run_date}-session-topology-live.json` for a live one) -- see
    `_artifact_filename`.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _artifact_filename(result)
    path.write_text(json.dumps(_result_to_dict(result), indent=2), encoding="utf-8")
    return path


# -- CLI ----------------------------------------------------------------------


def build_session_bench_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.bench.session_bench",
        description="A/B benchmark: run_pool at N workers with independent-per-worker "
        "Odyssey sessions vs one session shared by all workers, against a replay target "
        "modeling the portal's per-session serialization (ROADMAP SC#4, QUEUE-05). With "
        "no flags, runs the network-free modeled path -- the reproducible default a "
        "reviewer with no VPN can run end to end.",
    )
    parser.add_argument(
        "--replay",
        action="store_true",
        help="Affirms the modeled-replay run. Accepted but NOT required -- the modeled "
        "path is also what `main([])` with no flags does; plan 03-10 adds an opt-in "
        "--live flag to this same parser without changing this default.",
    )
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help=f"default {DEFAULT_WORKERS}.")
    parser.add_argument(
        "--runs",
        type=int,
        default=None,
        help=f"default {DEFAULT_RUNS} modeled / {DEFAULT_LIVE_RUNS} live (D-05: 3-5 modeled range); "
        "unset resolves per-mode in main().",
    )
    parser.add_argument(
        "--delay-ms",
        type=float,
        default=DEFAULT_DELAY_S * 1000.0,
        help=f"default {DEFAULT_DELAY_S * 1000.0:.0f}ms; must be >= {MIN_DELAY_S * 1000.0:.0f}ms. "
        "Modeled path only -- ignored by --live.",
    )
    parser.add_argument(
        "--out-dir",
        default=str(_REPO_ROOT / "benchmarks"),
        help="Directory the dated JSON artifact + rendered table are written under.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Opt-in (Plan 03-10): run the live-portal arm against odyssey.mctx.org "
        "instead of the modeled-replay path. Requires VPN egress plus a running Redis "
        "(REDIS_URL) and Postgres (DATABASE_URL). Default: False -- the modeled path "
        "remains the default and the reviewer-reproducible artifact for SC#4.",
    )
    parser.add_argument(
        "--live-items",
        type=int,
        default=DEFAULT_LIVE_ITEMS,
        help=f"Live arm only: item count, truncating Phase 1's pinned CaseID list "
        f"(default {DEFAULT_LIVE_ITEMS}).",
    )
    parser.add_argument(
        "--live-deadline",
        type=float,
        default=DEFAULT_LIVE_DEADLINE_S,
        help=f"Live arm only: cumulative wall-clock abort deadline in seconds "
        f"(default {DEFAULT_LIVE_DEADLINE_S}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_session_bench_parser()
    args = parser.parse_args(argv)

    dsn = os.environ.get("DATABASE_URL")
    run_migrations(dsn=dsn)

    pool = build_pool(dsn=dsn)
    redis_client = None
    try:
        if args.live:
            runs = args.runs if args.runs is not None else DEFAULT_LIVE_RUNS
            redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
            redis_client = redis_module.Redis.from_url(redis_url, decode_responses=True)
            throttle = build_live_throttle(redis_client)
            live_case_ids = tuple(load_benchmark_caseids()[: args.live_items])
            result = run_session_benchmark(
                pool,
                workers=args.workers,
                runs=runs,
                case_ids=live_case_ids,
                live=True,
                throttle=throttle,
                deadline_s=args.live_deadline,
            )
        else:
            runs = args.runs if args.runs is not None else DEFAULT_RUNS
            result = run_session_benchmark(
                pool,
                workers=args.workers,
                runs=runs,
                delay_s=args.delay_ms / 1000.0,
            )
    finally:
        pool.close()
        if redis_client is not None:
            redis_client.close()

    table = render_session_table(result)
    sys.stdout.write(table)
    sys.stdout.write("\n")

    out_dir = Path(args.out_dir)
    json_path = write_session_artifact(result, out_dir)
    md_path = json_path.with_suffix(".md")
    md_path.write_text(table, encoding="utf-8")
    sys.stdout.write(f"artifact written: {json_path}\n")
    sys.stdout.write(f"table written: {md_path}\n")

    # The 2.0x floor is modeled-only: a live result's `passed` is always
    # None, and `None is not False` is True, so a live run exits 0 unless
    # run_session_benchmark itself raised.
    return 0 if result.passed is not False else 1


if __name__ == "__main__":
    # Mirrors src/bench/runner.py's own dotted-import guard: `python -m
    # src.bench.session_bench` loads this file twice under two different
    # module names, once as `__main__` and once as `src.bench.session_bench`
    # (via this module's own imports of src.queue.worker etc, which
    # transitively import other src/ modules). Importing `main` via its
    # proper dotted path forces a single canonical module identity.
    from src.bench.session_bench import main as _main

    raise SystemExit(_main())
