"""The two-engine benchmark harness that produces this project's headline claim
(TRAN-10, D-01..D-06, D-09).

PROJECT.md's Core Value: "If everything else fails, the httpx/BeautifulSoup
transport and its before/after number must exist and be reproducible." Every
design choice here optimizes for one outcome -- a reviewer *believing* the
table `src/bench/report.py` renders from this module's output.

Generalizes `.planning/spikes/spike_sessions.py`'s proven A/B/C harness (1
session sequential / 1 session 8 threads / 8 sessions 8 threads, over the
same 10 CaseDetail pages) from three fixed variants to N engines x N runs:
`ids = load_benchmark_caseids()` once (D-04: a committed pinned list, not a
live pull -- "pull the ids once, then time every approach over the same
ids" is `spike_sessions.py:63-64`'s own pattern, just backed by a file
instead of a fresh search), then `workers` persistent per-worker
`threading.Thread`s (see `_run_engine`'s own docstring for why not a plain
`ThreadPoolExecutor.map()` -- Playwright's thread-affinity requirement)
each fetch their own statically-assigned share of the pinned CaseIDs'
detail pages through their own independent per-worker `OdysseySource`
instance -- mirroring the spike's winning "8 sessions, 8 threads"
configuration exactly, generalized to any `--engine`/`--workers`/`--runs`
value via `build_source` (Plan 09's single dispatch choke point).

**Equal concurrency, both tuned well (D-03).** The same `workers` value
builds `workers` instances for whichever engine is under test -- httpx gets
one `httpx.Client` per instance (`HttpxOdysseySource`'s own one-client-
per-worker contract), Playwright gets one browser context per instance
(`PlaywrightOdysseySource`'s own per-instance context, same rule enforced
more strictly by the library). Beating a real opponent, not a strawman,
means the measured win narrows to transport overhead plus resources -- that
narrower number is the honest one this benchmark exists to publish.

**Default `workers=8` (do not extrapolate).** `spike_sessions.py`'s measured
per-worker-session speedup is exactly at 8 sessions; ROADMAP.md's Risk Notes
and `01-RECON.md`'s Concurrency Ceiling section are both explicit that the
ceiling above 8 is UNKNOWN. `--workers` accepts an override for a future
*measured* run, but nothing in this module infers or defaults to a higher
number from that spike figure.

**Same throttle instance, same production ceiling (D-06).** Every worker
instance -- both engines, every run -- is constructed with the *same*
`RateLimiter` object (`throttle.acquire("odyssey")` is called once per
outbound request inside `HttpxOdysseySource`/`PlaywrightOdysseySource`
themselves; this module never bypasses it). The default is a real
`InProcessTokenBucket(ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)` -- the exact
constant the production service uses -- so the measured number is the one
the real system achieves, and throttling narrows the gap deliberately: a
number obtained by being impolite to a public county server is not a number
this project wants to publish.

**Warmup discard, median + min-max (D-05).** Each engine's timed loop runs
`runs` times (default 5, the top of D-05's 3-5 range); the *first* run is
discarded before any statistic is computed -- it absorbs DNS, TLS,
connection-pool setup, and (for Playwright) chromium's first launch, none of
which the steady-state number should carry. `statistics.median` of the
remainder is the reported figure, with `min`/`max` published alongside.
`runs=2` (one warmup, one measured) is a valid edge case: median == min ==
max == that single measured run, and this module does not crash on a
one-element sample.

**Peak RSS (D-01), including the browser subprocess.** `resource.getrusage`
(`RUSAGE_SELF` +, for Playwright, `RUSAGE_CHILDREN` -- chromium is a
subprocess, and `RUSAGE_SELF` alone would understate its footprint,
understating memory in httpx's favor, which is exactly the strawman D-03
forbids) is the primary path where the stdlib `resource` module is
available (POSIX only). On a platform without it (this project's own dev
environment is Windows, where `resource` does not exist), the fallback path
attempts `psutil` if it happens to be installed; if neither is available,
peak RSS is reported as `NotMeasured` with the reason named -- never as the
Python process's own number standing in for the browser's, and never as a
guess.

**`--replay` benchmarks httpx only (D-09).** Playwright cannot ride an
httpx replay transport -- it needs a real URL to `page.goto()` -- so
`build_source` already refuses `engine="playwright"` combined with
`transport=` (Plan 09); this module raises the same typed error early,
before launching any worker, rather than failing confusingly mid-run.
`bench --replay`'s replay fixtures are the same committed
`tests/fixtures/happy_path/` set Plan 08's `FixtureReplayTransport` already
proved drives `HttpxOdysseySource` end to end with zero sockets -- this
module reads that fixture directory directly (mirroring
`tests/conftest.py::load_happy_path_fixtures`'s logic) rather than importing
from `tests/`, since `bench --replay` is a production entry point a
reviewer runs directly, not test-only code.

**Never a table of zeros.** An empty pinned CaseID list -- whether it comes
from the committed file (`load_benchmark_caseids()` already raises loudly,
Plan 06) or is passed directly (this module's own `case_ids=` override,
mainly for tests) -- raises a typed `OdysseyError` naming the pinned file,
rather than silently producing a benchmark result over zero cases.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Union

import httpx

from src.bench.caseids import DEFAULT_CASEIDS_PATH, load_benchmark_caseids
from src.replay.keys import SemanticKey, semantic_key
from src.replay.transport import FixtureReplayTransport
from src.sources.odyssey.errors import OdysseyError
from src.sources.odyssey.factory import build_source
from src.sources.odyssey.httpx_source import NODE, SEARCH, WARMUP_SEARCH_DATE
from src.sources.odyssey.protocol import OdysseySource
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC, InProcessTokenBucket, RateLimiter

__all__ = [
    "ENGINE_ORDER",
    "DEFAULT_RUNS",
    "DEFAULT_WORKERS",
    "NotMeasured",
    "EngineBenchResult",
    "BenchResult",
    "run_benchmark",
    "main",
]

# Fixed, declared engine row order for every rendered table and artifact --
# the report reads the same regardless of which engine happened to run
# first in a given invocation.
ENGINE_ORDER: tuple[str, ...] = ("httpx", "playwright")

DEFAULT_RUNS = 5
DEFAULT_WORKERS = 8

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HAPPY_PATH_DIR = _REPO_ROOT / "tests" / "fixtures" / "happy_path"


class NotMeasured:
    """Explicit "this cell was not measured" marker.

    Never a `0`, never a blank -- T-01-19/T-01-20's whole point is that a
    gap must never be mistaken for a measurement. `reason` names *why*
    (docker unavailable, `resource`/`psutil` unavailable, missing child
    process, etc.) so the gap is diagnosable from the artifact alone.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return f"NotMeasured({self.reason!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, NotMeasured) and self.reason == other.reason

    def __hash__(self) -> int:
        return hash(("NotMeasured", self.reason))


Measurable = Union[float, NotMeasured]


@dataclass(frozen=True)
class EngineBenchResult:
    """One engine's leg of a benchmark run.

    Carries every individual measured run's duration (not just the median --
    T-01-19's re-derivability control), the median, min, max, ms/case, peak
    RSS, case count, and worker count, per this plan's own `<behavior>`.
    """

    engine: str
    workers: int
    case_count: int
    warmup_duration_s: float
    run_durations_s: tuple[float, ...]
    median_s: float
    min_s: float
    max_s: float
    ms_per_case: float
    peak_rss_mb: Measurable
    image_size_mb: Measurable = field(
        default_factory=lambda: NotMeasured("image size not measured for this run (pass --images)")
    )


@dataclass(frozen=True)
class BenchResult:
    """A full benchmark run: every engine's leg plus the shared run method."""

    leg: str  # "live" | "replay"
    run_date: str
    case_ids: tuple[str, ...]
    workers: int
    throttle_rate_per_sec: float
    throttle_burst: int
    engine_versions: dict[str, str]
    engines: tuple[EngineBenchResult, ...]


def _utc_now_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _engine_versions(engines: Sequence[str]) -> dict[str, str]:
    versions: dict[str, str] = {"python": ".".join(map(str, sys.version_info[:3])), "httpx": httpx.__version__}
    if any(e.strip().lower() == "playwright" for e in engines):
        try:
            versions["playwright"] = metadata.version("playwright")
        except metadata.PackageNotFoundError:  # pragma: no cover - env-dependent
            versions["playwright"] = "unknown"
    return versions


def _load_happy_path_fixtures() -> dict[SemanticKey, httpx.Response]:
    """Mirror `tests/conftest.py::load_happy_path_fixtures` for production use.

    Not imported from `tests/` -- `bench --replay` is a production entry
    point a reviewer runs directly (D-02), and `src/` must not depend on
    `tests/`. Reads the same committed fixture directory Plan 07's capture
    path produced and Plan 08's `FixtureReplayTransport` already proved
    drives `HttpxOdysseySource` end to end with zero sockets.
    """
    mapping: dict[SemanticKey, httpx.Response] = {}
    for sidecar_path in sorted(_HAPPY_PATH_DIR.glob("*.json")):
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        html = sidecar_path.with_suffix(".html").read_text(encoding="utf-8")
        key_info = sidecar["semantic_key"]
        key: SemanticKey = (
            key_info["method"],
            key_info["url"],
            tuple(sorted(key_info["fields"].items())),
        )
        request = httpx.Request(key_info["method"], sidecar["request_url"])
        mapping[key] = httpx.Response(200, request=request, text=html)
    return mapping


def _build_replay_fixtures() -> dict[SemanticKey, httpx.Response]:
    """`_load_happy_path_fixtures()`'s mapping, widened by one aliased session
    entry -- `HttpxOdysseySource.new_session()` GETs `SEARCH`
    (`.../County/Search.aspx?ID=200`), a different semantic key than the
    captured session fixture's own key (recorded from the final hop of the
    real Login.aspx bounce, `GET .../County/default.aspx`). See Plan 08's
    `tests/test_replay_mode.py::build_full_flow_fixtures` for the original
    of this exact reasoning -- duplicated here (not imported) because that
    helper lives in `tests/`, which `src/` must not depend on.

    Also widened by one aliased warm-up-search entry (10-07 retry fix,
    `HttpxOdysseySource._ensure_warmed_up`): this benchmark's `--replay` path
    calls `instance.fetch_detail(case_id)` directly, with no preceding real
    `fetch_search` -- exactly the session-lock-measuring shape
    `spike_sessions.py` proved out, and exactly the shape that needs the
    warm-up alias to resolve rather than raise `UnmatchedFixtureError`.
    """
    fixtures = _load_happy_path_fixtures()
    session_response = next(
        (
            response
            for key, response in fixtures.items()
            if key[0] == "GET" and key[1].endswith("/default.aspx")
        ),
        None,
    )
    if session_response is None:
        raise OdysseyError(
            "replay fixtures missing a captured session/default.aspx entry under "
            f"{_HAPPY_PATH_DIR} -- cannot benchmark --replay"
        )
    session_request = httpx.Request("GET", SEARCH)
    aliased_key = semantic_key(session_request)
    fixtures[aliased_key] = httpx.Response(
        200,
        request=session_request,
        text=session_response.text,
        headers=[
            ("set-cookie", "ASP.NET_SessionId=bench00000000000000000000000; Path=/"),
            ("set-cookie", ".ASPXFORMSPUBLICACCESS=1; Path=/"),
        ],
    )
    search_response = next(
        (
            response
            for key, response in fixtures.items()
            if key[0] == "POST" and key[1].endswith("/Search.aspx") and dict(key[2]).get("SearchBy")
        ),
        None,
    )
    if search_response is None:
        raise OdysseyError(
            "replay fixtures missing a captured search-results entry under "
            f"{_HAPPY_PATH_DIR} -- cannot warm up a --replay benchmark session"
        )
    warmup_request = httpx.Request(
        "POST",
        SEARCH,
        data={
            **NODE,
            "SearchBy": "6",
            "SearchType": "CASE",
            "SearchMode": "FILED",
            "DateFiledOnAfter": WARMUP_SEARCH_DATE,
            "DateFiledOnBefore": WARMUP_SEARCH_DATE,
        },
    )
    fixtures[semantic_key(warmup_request)] = httpx.Response(
        200, request=warmup_request, text=search_response.text
    )
    return fixtures


def _sample_peak_rss(engine: str) -> Measurable:
    """Sample this process's (and, for Playwright, its children's) peak RSS.

    `resource.getrusage(...).ru_maxrss` (`RUSAGE_SELF` always; also
    `RUSAGE_CHILDREN` for Playwright, since chromium is a subprocess and
    `RUSAGE_SELF` alone would understate it -- reporting the Python
    process's own number as the browser's would be exactly the strawman D-03
    forbids) is the primary path, available on POSIX. `psutil` is the
    fallback where `resource` does not exist (Windows). Returns
    `NotMeasured` with a named reason -- never `0`, never a guess -- when
    neither is available or a child process cannot be enumerated.
    """
    try:
        import resource

        self_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        total_kb = self_kb
        if engine.strip().lower() == "playwright":
            total_kb += resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        return total_kb / 1024.0
    except ImportError:
        pass

    try:
        import psutil
    except ImportError:
        return NotMeasured(
            f"peak RSS not measured: 'resource' module unavailable on this platform "
            f"({sys.platform}) and psutil is not installed"
        )

    try:
        proc = psutil.Process()
        rss_bytes = proc.memory_info().rss
        if engine.strip().lower() == "playwright":
            rss_bytes += sum(child.memory_info().rss for child in proc.children(recursive=True))
        return rss_bytes / (1024.0 * 1024.0)
    except psutil.Error as exc:  # pragma: no cover - platform/process-dependent
        return NotMeasured(f"peak RSS not measured: psutil could not sample the process tree ({exc})")


def _run_engine(
    engine: str,
    case_ids: Sequence[str],
    *,
    runs: int,
    workers: int,
    replay: bool,
    throttle: RateLimiter,
    build_source_fn: Callable[..., OdysseySource],
    measure_rss: bool,
) -> EngineBenchResult:
    """Time `runs` passes of `workers` concurrent workers each fetching their
    statically-assigned share of `case_ids`'s detail pages.

    **Persistent, per-worker OS threads -- not a generic thread-pool `.map`
    call.** `PlaywrightOdysseySource` is thread-affine (Plan 09's own
    docstring, confirmed experimentally there): an instance must be
    constructed, used, and closed from the *same* OS thread for its entire
    lifetime, or Playwright's sync API raises a `greenlet` cross-thread
    error. A `ThreadPoolExecutor.map()` over a flat list of tasks (this
    module's first implementation, and `spike_sessions.py`'s own pattern)
    lets the pool hand any task to any of its worker threads -- fine for
    `httpx.Client` (documented thread-safe/shareable) but not for
    Playwright. Each of the `workers` `threading.Thread`s below is bound to
    exactly one instance for the whole engine leg -- construction happens in
    the main thread (harmless: both engines' constructors are lazy and touch
    no network/browser API), but every `fetch_detail` call and the final
    `close()` happen on that instance's one dedicated thread. Applying this
    uniformly to httpx too (not only Playwright) keeps both engines'
    execution shape identical (D-03) rather than giving one engine a
    different concurrency mechanism than the other.

    **`threading.Barrier`-synchronized per-run timing.** Case IDs are
    statically assigned to workers round-robin, once, before any run starts
    -- not re-partitioned per run -- so each worker's own thread always
    touches the same case IDs. A `start_barrier`/`end_barrier` pair (each
    sized `workers`) brackets every run: every worker thread blocks at
    `start_barrier.wait()` until all `workers` threads are ready, then does
    its own share of fetches, then blocks at `end_barrier.wait()` until
    every worker has finished. Because `Barrier.wait()` only returns once
    every party has arrived, all `workers` threads exit `end_barrier.wait()`
    at essentially the same instant regardless of how unevenly `case_ids`
    divides across them -- so any single thread's own
    `end_barrier`-exit-time minus `start_barrier`-exit-time is an accurate
    wall-clock measurement of that run's *parallel* duration, the same
    quantity `spike_sessions.py`'s single `time.perf_counter()` wrapped
    around its whole `ThreadPoolExecutor` block measured.
    """
    transport = None
    if replay:
        transport = FixtureReplayTransport(_build_replay_fixtures())

    instances: list[OdysseySource] = []
    for _ in range(workers):
        kwargs: dict[str, object] = {"throttle": throttle}
        if transport is not None:
            kwargs["transport"] = transport
        instances.append(build_source_fn(engine, **kwargs))

    assignments: list[list[str]] = [[] for _ in range(workers)]
    for i, case_id in enumerate(case_ids):
        assignments[i % workers].append(case_id)

    start_barrier = threading.Barrier(workers)
    end_barrier = threading.Barrier(workers)
    run_durations: list[float] = [0.0] * runs
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def _worker_body(idx: int) -> None:
        instance = instances[idx]
        try:
            for run_idx in range(runs):
                start_barrier.wait()
                started_at = time.perf_counter() if idx == 0 else None
                for case_id in assignments[idx]:
                    instance.fetch_detail(case_id)
                end_barrier.wait()
                if idx == 0:
                    run_durations[run_idx] = time.perf_counter() - started_at
        except BaseException as exc:  # noqa: BLE001 - surfaced via errors, never swallowed
            with errors_lock:
                errors.append(exc)
            # A thread that raises mid-loop must not leave its siblings
            # blocked forever on a barrier nobody else will ever reach.
            start_barrier.abort()
            end_barrier.abort()
        finally:
            close = getattr(instance, "close", None)
            if callable(close):
                close()

    threads = [threading.Thread(target=_worker_body, args=(idx,)) for idx in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    if errors:
        raise errors[0]

    peak_rss = _sample_peak_rss(engine) if measure_rss else NotMeasured("peak RSS sampling disabled for this run")

    warmup_duration, *measured = run_durations
    median = statistics.median(measured)
    case_count = len(case_ids)
    return EngineBenchResult(
        engine=engine,
        workers=workers,
        case_count=case_count,
        warmup_duration_s=warmup_duration,
        run_durations_s=tuple(measured),
        median_s=median,
        min_s=min(measured),
        max_s=max(measured),
        ms_per_case=(median / case_count) * 1000.0 if case_count else 0.0,
        peak_rss_mb=peak_rss,
    )


def run_benchmark(
    engines: Sequence[str],
    *,
    runs: int = DEFAULT_RUNS,
    workers: int = 8,
    replay: bool = False,
    case_ids: list[str] | None = None,
    throttle: RateLimiter | None = None,
    build_source_fn: Callable[..., OdysseySource] = build_source,
    measure_rss: bool = True,
) -> BenchResult:
    """Run the two-engine benchmark and return the full, real `BenchResult`.

    See module docstring for the full rationale. `case_ids=None` (production
    default) loads the committed pinned list via `load_benchmark_caseids()`
    -- both engines and both legs use the identical set (D-04). Passing an
    empty `case_ids` list directly (mainly for tests) raises exactly the
    same way an empty committed file would.
    """
    if runs < 2:
        raise OdysseyError(
            f"runs must be >=2 (1 discarded warmup + at least 1 measured run); got {runs}"
        )
    if case_ids is not None and not case_ids:
        raise OdysseyError(
            "benchmark case_ids is empty -- expected the pinned, non-empty list from "
            f"{DEFAULT_CASEIDS_PATH} (D-04); refusing to emit a table of zeros"
        )
    ids = case_ids if case_ids is not None else load_benchmark_caseids()

    normalized_engines = [e.strip().lower() for e in engines]
    if replay and "playwright" in normalized_engines:
        raise OdysseyError(
            "playwright cannot ride a replay transport (D-09): it navigates a real "
            "browser to a real URL, and there is no seam at which a fixture could be "
            "injected into that navigation. `bench --replay` benchmarks httpx only; "
            "use `bench --live` for the two-engine table."
        )

    shared_throttle = throttle or InProcessTokenBucket(ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)

    engine_results = tuple(
        _run_engine(
            engine,
            ids,
            runs=runs,
            workers=workers,
            replay=replay,
            throttle=shared_throttle,
            build_source_fn=build_source_fn,
            measure_rss=measure_rss,
        )
        for engine in engines
    )

    return BenchResult(
        leg="replay" if replay else "live",
        run_date=_utc_now_compact(),
        case_ids=tuple(ids),
        workers=workers,
        throttle_rate_per_sec=ODYSSEY_RATE_PER_SEC,
        throttle_burst=ODYSSEY_BURST,
        engine_versions=_engine_versions(engines),
        engines=engine_results,
    )


# -- CLI ----------------------------------------------------------------------


def _default_engines_for(replay: bool) -> list[str]:
    return ["httpx"] if replay else list(ENGINE_ORDER)


def build_bench_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.bench.runner",
        description="Run the two-engine (httpx vs Playwright) benchmark and emit the "
        "comparison table + dated JSON artifact (TRAN-10).",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--live", action="store_true", help="Run against the real portal (requires US/VPN egress)."
    )
    mode.add_argument(
        "--replay",
        action="store_true",
        help="Run offline against the committed happy-path fixtures (httpx only, D-09).",
    )
    parser.add_argument(
        "--engines",
        default=None,
        help="Comma-separated engine list (default: httpx for --replay; httpx,playwright for --live).",
    )
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help=f"default {DEFAULT_RUNS} (D-05: 3-5).")
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_WORKERS, help=f"default {DEFAULT_WORKERS} (measured; do not extrapolate)."
    )
    parser.add_argument(
        "--images",
        action="store_true",
        help="Also measure each engine's container image size via the Docker CLI (D-01).",
    )
    parser.add_argument(
        "--out-dir",
        default=str(_REPO_ROOT / "benchmarks"),
        help="Directory the dated JSON artifact + rendered table are written under.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_bench_parser()
    args = parser.parse_args(argv)

    engines = (
        [e.strip() for e in args.engines.split(",") if e.strip()]
        if args.engines
        else _default_engines_for(args.replay)
    )

    result = run_benchmark(engines, runs=args.runs, workers=args.workers, replay=args.replay)

    if args.images:
        # Deferred import: `src/bench/images.py` is a sibling module this
        # file does not need at import time (Task 2) -- keeping this import
        # inside the --images branch means `python -m src.bench.runner
        # --replay` (Task 1's own verify command) never requires it to exist.
        from src.bench.images import measure_image_size

        result = BenchResult(
            leg=result.leg,
            run_date=result.run_date,
            case_ids=result.case_ids,
            workers=result.workers,
            throttle_rate_per_sec=result.throttle_rate_per_sec,
            throttle_burst=result.throttle_burst,
            engine_versions=result.engine_versions,
            engines=tuple(
                EngineBenchResult(
                    engine=e.engine,
                    workers=e.workers,
                    case_count=e.case_count,
                    warmup_duration_s=e.warmup_duration_s,
                    run_durations_s=e.run_durations_s,
                    median_s=e.median_s,
                    min_s=e.min_s,
                    max_s=e.max_s,
                    ms_per_case=e.ms_per_case,
                    peak_rss_mb=e.peak_rss_mb,
                    image_size_mb=measure_image_size(e.engine),
                )
                for e in result.engines
            ),
        )

    # Deferred import for the same reason as above: `report.py` is a Task 2
    # sibling module.
    from src.bench.report import render_table, write_artifact

    table = render_table(result)
    sys.stdout.write(table)
    sys.stdout.write("\n")

    out_dir = Path(args.out_dir)
    json_path = write_artifact(result, out_dir)
    md_path = json_path.with_suffix(".md")
    md_path.write_text(table, encoding="utf-8")
    sys.stdout.write(f"artifact written: {json_path}\n")
    sys.stdout.write(f"table written: {md_path}\n")
    return 0


if __name__ == "__main__":
    # `python -m src.bench.runner` loads this file twice under two different
    # module names: once as `__main__` (defining a *second*, distinct
    # `NotMeasured` class), and again -- lazily, inside `main()` -- as
    # `src.bench.runner` when `report.py`/`images.py` import from it.
    # `isinstance(value, NotMeasured)` in `report.py` would then compare
    # against the WRONG class object and silently fail. Importing `main`
    # via its proper dotted path here forces every module involved to share
    # the single canonical `src.bench.runner` module (and its one
    # `NotMeasured` class), rather than running application logic directly
    # inside the ephemeral `__main__` module.
    from src.bench.runner import main as _main

    raise SystemExit(_main())
