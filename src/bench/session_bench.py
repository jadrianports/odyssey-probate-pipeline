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
VPN-gated county portal "dies on the reviewer's machine". This module ships
no live mode at all -- `run_session_benchmark` constructs
`SerializingReplayTransport` unconditionally, and the CLI's bare invocation
(`main([])`) runs it with no flag required. Plan 03-10 adds an opt-in live
arm as supplementary evidence on top of the seams left here
(`SessionBenchResult.target`/`pass_criterion`/nullable `passed`/nullable
`delay_s`); until it lands, no code path in this module can open a socket
to `odyssey.mctx.org`.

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

from src.data.migrate import run_migrations
from src.data.pool import build_pool
from src.queue.finalize import count_by_status
from src.queue.worker import run_pool
from src.replay.happy_path import HAPPY_PATH_DIR, load_replay_fixtures
from src.replay.keys import SemanticKey, semantic_key
from src.sources.odyssey.errors import OdysseyError, UnmatchedFixtureError
from src.sources.odyssey.factory import build_source
from src.sources.odyssey.httpx_source import SEARCH
from src.throttle.interface import InProcessTokenBucket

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
    "SerializingReplayTransport",
    "SessionArmResult",
    "SessionBenchResult",
    "load_benchmark_case_ids",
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

    `target`, `passed`, and `pass_criterion` are mode-agnostic fields
    declared here so plan 03-10's live arm fills them rather than reshaping
    this dataclass: for this (modeled) run `target` is `MODELED_TARGET`,
    `passed` is a real bool, and `pass_criterion` names the 2.0x floor.
    `delay_s` is `float | None` because an artificial delay is meaningless
    against a real server, which 03-10's live arm will need.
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


def _seed_pass(pool: "ConnectionPool", case_ids: Sequence[str]) -> int:
    """Seed one fresh `jobs` row plus one `work_items` row per `case_ids`
    entry, for a single benchmark pass. Mirrors `tools/seed_demo_work_items.py`'s
    `ON CONFLICT (job_id, case_id) DO NOTHING` idiom locally -- `src/` must
    not import from `tools/`.
    """
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                _INSERT_JOB_SQL,
                {"source": "session-bench", "date_from": "2026-01-01", "date_to": "2026-01-31"},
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
) -> SessionArmResult:
    """Run `runs + 1` passes (1 discarded warmup + `runs` measured) of
    `run_pool` at `workers` concurrency over a fresh seed of `case_ids` each
    pass, timing the wall-clock span from `run_pool`'s submission to every
    seeded item reaching terminal. Raises `OdysseyError` if any pass leaves
    a failed item -- a ratio computed over a run with failures is not a
    measurement of session topology.
    """
    item_count = len(case_ids)
    run_durations: list[float] = []
    items_completed: list[int] = []

    for pass_idx in range(runs + 1):
        job_id = _seed_pass(pool, case_ids)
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
        if counts["failed"]:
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


def run_session_benchmark(
    pool: "ConnectionPool",
    *,
    workers: int = DEFAULT_WORKERS,
    runs: int = DEFAULT_RUNS,
    delay_s: float = DEFAULT_DELAY_S,
    case_ids: Sequence[str] | None = None,
) -> SessionBenchResult:
    """Run the two-arm session-topology benchmark and return the full,
    real `SessionBenchResult`. See module docstring for the full rationale.

    Validates `delay_s`, `runs`, and item-count-vs-`workers` up front,
    before touching `pool` or the fixture set -- see each check's own
    message for the specific requirement.
    """
    if delay_s < MIN_DELAY_S:
        raise OdysseyError(
            f"delay_s must be >= {MIN_DELAY_S} (got {delay_s}) -- a smaller delay risks a "
            "jitter-dominated, structurally meaningless ratio"
        )
    if runs < 2:
        raise OdysseyError(
            f"runs must be >= 2 (1 discarded warmup + at least 1 measured); got {runs}"
        )
    ids = tuple(case_ids) if case_ids is not None else load_benchmark_case_ids()
    if len(ids) < workers:
        raise OdysseyError(
            f"item_count ({len(ids)}) must be >= workers ({workers}) -- fewer items than "
            "workers would leave sessions idle, producing a structurally meaningless ratio"
        )

    transport = SerializingReplayTransport(load_replay_fixtures(), delay_s)
    bucket = InProcessTokenBucket(1000.0, 1000)
    enricher = _NullEnricher()

    independent = _run_arm(
        pool,
        bucket,
        enricher,
        "independent",
        _make_independent_builder(bucket, transport),
        workers=workers,
        runs=runs,
        case_ids=ids,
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
    )

    _assert_equal_completed_work(independent, shared)
    speedup = _compute_speedup(independent, shared)
    passed = speedup >= MIN_SPEEDUP

    return SessionBenchResult(
        run_date=_utc_now_compact(),
        target=MODELED_TARGET,
        workers=workers,
        item_count=len(ids),
        delay_s=delay_s,
        runs=runs,
        case_ids=ids,
        arms=(independent, shared),
        speedup=speedup,
        passed=passed,
        pass_criterion=f"speedup (shared_median_s / independent_median_s) >= {MIN_SPEEDUP}x",
    )


def render_session_table(result: SessionBenchResult) -> str:
    """Render `result` as a markdown table whose header states the
    modeled-target caveat in plain words, plus the pass floor, the modeled
    ceiling (the worker count), and the declared `delay_s` -- so the number
    can never be read detached from the conditions that produced it."""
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
    lines.append("| Arm | Workers | Item Count | Median | Min-Max |")
    lines.append("|---|---|---|---|---|")
    for arm_result in result.arms:
        lines.append(
            f"| {arm_result.arm} | {arm_result.workers} | {arm_result.item_count} | "
            f"{arm_result.median_s:.3f}s | {arm_result.min_s:.3f}s-{arm_result.max_s:.3f}s |"
        )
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
    }


def write_session_artifact(result: SessionBenchResult, directory: Path) -> Path:
    """Write `result` as the dated JSON artifact under `directory`, mirroring
    `src/bench/report.py::write_artifact`'s dated-accumulating convention --
    successive runs accumulate, never overwrite. Every field is present,
    including both arms' full `run_durations_s` and `items_completed`
    tuples, so the median is re-derivable from the artifact alone.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{result.run_date}-session-topology.json"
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
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help=f"default {DEFAULT_RUNS} (D-05: 3-5).")
    parser.add_argument(
        "--delay-ms",
        type=float,
        default=DEFAULT_DELAY_S * 1000.0,
        help=f"default {DEFAULT_DELAY_S * 1000.0:.0f}ms; must be >= {MIN_DELAY_S * 1000.0:.0f}ms.",
    )
    parser.add_argument(
        "--out-dir",
        default=str(_REPO_ROOT / "benchmarks"),
        help="Directory the dated JSON artifact + rendered table are written under.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_session_bench_parser()
    args = parser.parse_args(argv)

    dsn = os.environ.get("DATABASE_URL")
    run_migrations(dsn=dsn)

    pool = build_pool(dsn=dsn)
    try:
        result = run_session_benchmark(
            pool,
            workers=args.workers,
            runs=args.runs,
            delay_s=args.delay_ms / 1000.0,
        )
    finally:
        pool.close()

    table = render_session_table(result)
    sys.stdout.write(table)
    sys.stdout.write("\n")

    out_dir = Path(args.out_dir)
    json_path = write_session_artifact(result, out_dir)
    md_path = json_path.with_suffix(".md")
    md_path.write_text(table, encoding="utf-8")
    sys.stdout.write(f"artifact written: {json_path}\n")
    sys.stdout.write(f"table written: {md_path}\n")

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
