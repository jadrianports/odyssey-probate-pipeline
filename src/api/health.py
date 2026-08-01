"""Owns `GET /healthz`, `GET /metrics` (API-09/API-10).

`/healthz` (D-15/D-16/D-17) probes db, redis, and the Odyssey portal as
THREE INDEPENDENT checks: the 200-vs-503 status code is keyed off db AND
redis only -- the portal is informational and rides in the body, never the
status code, and is skipped entirely (never DOWN) when `REPLAY` is set, so
a no-VPN reviewer machine never sees a red healthcheck (OPS-01).

`/metrics` (D-13/D-14, Pattern 5) exposes Prometheus counters via a custom
`Collector` that re-queries `job_runs` fresh on every scrape -- never an
in-process (`src/sources/odyssey/metrics.py`) or Redis-shared counter,
because the API is a different OS process than the workers that do the
counting. The parse-failure RATE is deliberately left for the scraper to
compute via `rate()` over the exposed counters; no pre-divided gauge.

`/metrics` also exposes `case_field_completeness_ratio` (D-23), a
field-labelled *gauge* -- not a counter -- because a later run's field
completeness can be lower than an earlier run's, and exposing a
non-monotonic value as a Prometheus Counter would be a real correctness bug
against `rate()`/counter-reset semantics. When the most recent finalized
run's completeness denominator is NULL or unmeasured (a pre-migration row,
or nothing to measure), the family is omitted entirely rather than
represented as a `0` gauge -- an absent series is the standard Prometheus
representation of "unknown", and a `0` would misread as "every case is
missing every field".

Both routes are unauthenticated by necessity (D-03) -- a container
healthcheck and a Prometheus scraper cannot log in.
"""

from __future__ import annotations

import os

import httpx
import psycopg
import redis
from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector

from src.api.deps import get_pool, get_sync_redis
from src.common.logging import get_logger
from src.sources.odyssey.contract import CRM_LOAD_BEARING_FIELDS

logger = get_logger(__name__)
router = APIRouter()

# Same literal src/sources/odyssey/httpx_source.py::BASE uses -- duplicated
# here rather than imported so this unauthenticated, informational-only
# reachability probe doesn't pull that module's full transport/session/
# retry machinery into the API process's health-check import graph.
_PORTAL_URL = "https://odyssey.mctx.org"
_PORTAL_PROBE_TIMEOUT_SECONDS = 3.0

# D-15: the exact date range the committed tests/fixtures/happy_path/ set
# resolves end-to-end through the real discovery replay path --
# collect_all_pages' midpoint-narrowing recursion over 06/01/2026-06/30/2026
# terminates at exactly two non-truncated committed search_* fixtures
# (05-01-PLAN.md Task 3b: search_ad4e8237feb7 covers 06/01/2026-06/15/2026,
# search_b91829353f59 covers 06/16/2026-06/30/2026). A hardcoded constant,
# same pinned-literal pattern as src/bench/caseids.py, rather than scanning
# fixture sidecars at request time -- this is the one range with a committed
# fixture for every step of the real replay path, not merely "a fixture
# happens to exist somewhere for it". Any other range either has no search
# fixture at all or raises UnmatchedFixtureError partway through narrowing.
_REPLAY_RANGE = {"date_from": "06/01/2026", "date_to": "06/30/2026"}


def _env_flag(name: str, default: bool = False) -> bool:
    """Copied verbatim from `src.queue.worker`/`src.api.main` -- see those
    modules for the original. Kept standalone here too rather than
    imported, so `src/api/health.py` doesn't depend on either module for a
    one-line env-parsing utility."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _check_db(pool) -> bool:
    """`SELECT 1` through the shared pool -- any `psycopg`/pool error
    (connection failure, pool exhaustion/timeout -- `PoolTimeout` is itself
    a `psycopg.OperationalError`/`psycopg.Error` subclass) means DOWN."""
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        return True
    except psycopg.Error:
        logger.warning("healthz: db check failed", exc_info=True)
        return False


def _check_redis(redis_client) -> bool:
    """`PING` the shared sync client -- any `redis.RedisError` (the
    redis-py base exception for connection/timeout/protocol failures)
    means DOWN."""
    try:
        return bool(redis_client.ping())
    except redis.RedisError:
        logger.warning("healthz: redis check failed", exc_info=True)
        return False


def _check_portal_live() -> str:
    """Cheap, short-timeout live reachability probe of the Odyssey host.

    Informational only (D-15) -- any `httpx.HTTPError` (connect/timeout
    failure) or a 5xx response is reported as "down" but never raised, and
    this result never changes /healthz's status code."""
    try:
        response = httpx.head(_PORTAL_URL, timeout=_PORTAL_PROBE_TIMEOUT_SECONDS)
        return "down" if response.status_code >= 500 else "up"
    except httpx.HTTPError:
        return "down"


def _check_portal() -> str:
    """Replay-aware (D-16): reports "skipped" rather than probing live
    whenever `REPLAY` is set, so a no-VPN reviewer machine never sees a
    portal-caused red /healthz."""
    if _env_flag("REPLAY"):
        return "skipped"
    return _check_portal_live()


@router.get("/healthz")
def healthz(pool=Depends(get_pool), redis_client=Depends(get_sync_redis)):
    db_ok = _check_db(pool)
    redis_ok = _check_redis(redis_client)
    portal_status = _check_portal()
    body = {"db": db_ok, "redis": redis_ok, "portal": portal_status}
    # D-15: only disclosed in replay mode -- a live deployment has no fixed
    # covered range to report, and fabricating one would be the exact quiet
    # wrongness this project refuses everywhere else. Purely informational,
    # like "portal" above -- never affects the status code.
    if _env_flag("REPLAY"):
        body["replay_range"] = _REPLAY_RANGE
    status_code = 200 if (db_ok and redis_ok) else 503
    return JSONResponse(body, status_code=status_code)


_METRICS_SQL = """
SELECT
    COALESCE(SUM(cases_found), 0)      AS cases_parsed_total,
    COALESCE(SUM(parse_failures), 0)   AS parse_failures_total,
    COUNT(*)                            AS jobs_total,
    COUNT(*) FILTER (WHERE degraded)    AS jobs_degraded_total
FROM job_runs
"""


# D-23: "most recent finalized run" is this metric's deliberate resolution
# of CNRY-05's literal "per-job" wording -- the completeness value is
# computed and stored per job (D-21) and the per-job history lives in
# `job_runs`, where the job API (src/api/jobs.py) and the dashboard read it.
# Labelling a Prometheus series by `job_id` would grow the series set
# without bound, one more series per job, forever -- the textbook
# unbounded-cardinality anti-pattern. No bound parameters needed; every
# identifier below is a static column/table name.
_LATEST_COMPLETENESS_SQL = """
SELECT
    completeness_cases,
    completeness_case_number,
    completeness_filing_date,
    completeness_name,
    completeness_role,
    completeness_address
FROM job_runs
ORDER BY finished_at DESC NULLS LAST, id DESC
LIMIT 1
"""


class JobRunsCollector(Collector):
    """Re-queries `job_runs` fresh on every `collect()` call (D-13) --
    never an in-process/Redis-shared counter. `pool` is the shared
    `ConnectionPool` injected via `Depends(get_pool)` at the route, never a
    bare one-off connection opened per scrape (Pitfall #4, T-04-08)."""

    def __init__(self, pool):
        self._pool = pool

    def collect(self):
        with self._pool.connection() as conn:
            row = conn.execute(_METRICS_SQL).fetchone()
            completeness_row = conn.execute(_LATEST_COMPLETENESS_SQL).fetchone()
        cases_parsed, parse_failures, jobs_total, jobs_degraded = row
        yield CounterMetricFamily(
            "cases_parsed_total", "Cases successfully parsed, all-time", value=cases_parsed
        )
        yield CounterMetricFamily(
            "parse_failures_total", "Parse failures, all-time", value=parse_failures
        )
        yield CounterMetricFamily("jobs_total", "Jobs finalized, all-time", value=jobs_total)
        yield CounterMetricFamily(
            "jobs_degraded_total", "Jobs finalized degraded, all-time", value=jobs_degraded
        )

        yield from self._completeness_family(completeness_row)

    def _completeness_family(self, completeness_row):
        """D-23: five field-labelled gauges from the most recent finalized
        run. Omits the family entirely (yields nothing) when there is no
        `job_runs` row, or the denominator (`completeness_cases`) is NULL
        (never measured -- a pre-migration row) or `0` (nothing to
        measure) -- never a `0` gauge, which would misread as "every case
        is missing this field" for the two real Phase 10 harvest runs."""
        if completeness_row is None:
            return
        cases, *ratios = completeness_row
        if not cases:
            return

        family = GaugeMetricFamily(
            "case_field_completeness_ratio",
            "Fraction of this run's parsed cases carrying this CRM "
            "load-bearing field, most recent finalized run.",
            labels=["field"],
        )
        for field, ratio in zip(CRM_LOAD_BEARING_FIELDS, ratios):
            if ratio is None:
                continue
            family.add_metric([field], float(ratio))
        yield family


@router.get("/metrics")
def metrics(pool=Depends(get_pool)):
    registry = CollectorRegistry()
    registry.register(JobRunsCollector(pool))
    return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
