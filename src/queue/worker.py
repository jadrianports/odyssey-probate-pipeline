"""One-Odyssey-session-per-worker `ThreadPoolExecutor` pool (QUEUE-05) that
claims, throttles, fetches, parses, MCAD-enriches, and upserts `work_items`,
finalizing the job (D-04) the moment the last item goes terminal.

**QUEUE-05's mechanism, made concrete.** `run_pool` submits one thread per
worker; each thread calls its OWN `source_builder()` exactly once, before
entering `worker_loop`'s claim loop -- this IS the one-session-per-worker
property `.planning/spikes/spike_sessions.py` measured (8 sessions / 8
threads = 2.8x; 1 session / 8 threads = 1.0x, no gain). `worker_loop` itself
receives an already-built `source` and never reconstructs it (RESEARCH.md
§ Worker Loop Composition, copied near-verbatim).

**The per-item body composes Phase 1/2/3's own functions**, exactly as
RESEARCH.md's composition block shows: `claim_next` -> `bucket.acquire`
-> `source.fetch_detail` -> `parse_case_detail` -> (best-effort MCAD, D-03)
-> `upsert_case`/`upsert_parties` -> `complete_item` (fenced) ->
`maybe_finalize`. `claim_next` and `complete_item`/`fail_item_*` are each
their own short `pool.connection()` -- no Postgres connection is ever held
across `fetch_detail` or `bucket.acquire` (QUEUE-02 at the pool level, not
merely the transaction level).

**Error mapping (D-09).** `ParserDriftError`/`IncompleteCaseError` (structural
page failures) go straight to `fail_item_terminal` -- no retry budget, D-09.
`BlockedError` (a transport failure -- the portal's only refusal signal)
goes to `fail_item_retryable`, which requeues with backoff under the shared
retry budget. `AuthExpiredError` is handled transparently INSIDE
`source.fetch_detail` (Phase 1 D-28) and never reaches this module as an
exception to classify. `bucket.acquire("odyssey")` runs at the top of every
attempt -- attempt 1 through attempt N -- so even a retry storm cannot
exceed the polite per-host ceiling (prohibition, T-03-03).

**Error mapping, extended (Phase 13, D-01/D-02/D-03, 2026-08-06).**
`SessionUnauthorizedError` -- a direct `OdysseyError` sibling, not a subclass
of any of the three above -- previously escaped this except chain entirely,
propagating out of `_run_worker_thread` and permanently costing the pool one
worker (see `_log_worker_thread_result`'s docstring). It now classifies
TERMINAL, alongside `ParserDriftError`/`IncompleteCaseError`: the session
*is* authenticated, so re-minting cannot fix an authorization-scope problem,
and treating it as terminal spends zero extra requests against the public
county server (this project's politeness constraint). A final `except
OdysseyError` catch-all closes the *class* of bug, not just this one
instance: any future unmapped `OdysseyError` sibling fails the item
terminally AND logs loudly with its own `error_code` -- never silently, and
never collapsed to a generic string.

**MCAD enrichment (D-03/D-16) never fails an otherwise-good item.** The
decedent slot is found using the SAME role-substring rule
`crm_export` uses (`ILIKE '%decedent%' OR '%deceased%'`, last match in
document order wins) so the enrichment target agrees with the export pivot
by construction. `needs_enrichment` (Plan 05) skips a confidential address
and a present one. An MCAD failure (`OdysseyError` subclass -- token,
request, or response error) is caught, logged, and counted right here --
the case still upserts with whatever the court page gave it. A successful
lookup's property/mailing fields are written to `cases`' eight MCAD columns
(`0001_create_cases.sql`: "populated only in Phase 3") via a small
module-local `UPDATE` -- no other module writes these columns, and
`src/data/upsert.py` (out of this plan's file scope) intentionally does not
touch them.

**`case_number`.** A `work_items` row carries only `case_id` (the portal's
internal id) -- the real `26-NNNNN-P` case number lives in the CaseDetail
page's own "Case No." header, exactly as `src/data/ingest.py::_extract_case_number`
already established for the fixture-ingest path. This module keeps its own
copy of that small regex rather than importing a same-package private
helper across an unrelated module boundary (`src/data/ingest.py` is not in
this plan's declared file scope) -- see 03-07-SUMMARY.md.

No case-level data (party name, address, DOD, attorney phone) is ever
logged -- every log call below carries only `case_id`/`job_id`/`error_code`
(threat T-03-04, V7). All SQL is bound via `%(name)s` parameters, never
f-string-built (threat T-03-05, V5).
"""

from __future__ import annotations

import argparse
import os
import re
import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

import httpx
import redis as redis_module

from src.common.logging import get_logger, log_failure
from src.data.migrate import run_migrations
from src.data.pool import build_pool
from src.data.upsert import provenance_for_engine, upsert_case, upsert_parties
from src.queue.claims import (
    WorkItem,
    claim_next,
    complete_item,
    fail_item_retryable,
    fail_item_terminal,
)
from src.queue.finalize import all_terminal, maybe_finalize
from src.realtime.publisher import build_webhook_payload, publish_progress, xadd_webhook_event
from src.replay.happy_path import load_replay_fixtures
from src.replay.transport import FixtureReplayTransport
from src.sources.mcad.enricher import McadEnricher, needs_enrichment
from src.sources.mcad.token import McadTokenAccessor
from src.sources.odyssey.errors import (
    BlockedError,
    IncompleteCaseError,
    OdysseyError,
    ParserDriftError,
    SessionUnauthorizedError,
)
from src.sources.odyssey.factory import DEFAULT_ENGINE, build_source
from src.sources.odyssey.parser import parse_case_detail
from src.throttle.interface import MCAD_BURST, MCAD_RATE_PER_SEC, ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC
from src.throttle.redis_bucket import RedisTokenBucket
from src.validation.completeness import Party, ValidatedCase

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

    from src.sources.odyssey.protocol import OdysseySource
    from src.throttle.interface import RateLimiter

logger = get_logger(__name__)

# D-16: 8 workers by default; overridable via WORKER_CONCURRENCY for a
# smaller/larger deployment without a code change.
WORKER_CONCURRENCY_ENV = "WORKER_CONCURRENCY"
_DEFAULT_CONCURRENCY = 8

# 03-08 deviation (Rule 2): this module had no fixture-replay wiring before
# Plan 08 -- REPLAY=true (compose env) / --replay (CLI) makes every worker
# thread's OWN source (still built once per thread, QUEUE-05 unchanged) ride
# `FixtureReplayTransport` over the committed `tests/fixtures/happy_path/`
# set instead of the live, VPN-gated portal, so the docker-kill durability
# demo this plan packages is network-free (PROJECT.md offline demo). Forces
# `build_source`'s own `engine="httpx"` regardless of `--engine` --
# `build_source` already refuses `engine="playwright"` combined with
# `transport=` (D-09). The RECORDED `job_runs.engine` value diverges from
# this forced build-source engine on the replay branch (06-05-PLAN.md,
# D-39/D-40): a replayed run's sub-second duration attributed to a bare
# `httpx` engine would, once a reviewer understood it was a fixture replay,
# discount every other number in the repo, so the finalize call below
# records `"httpx-replay"` instead -- distinguishing the two at the data
# layer, with no change to any other module (RunHistory.tsx renders
# whatever `GET /jobs` reports verbatim, D-41).
REPLAY_ENV = "REPLAY"


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}

_DEFAULT_POLL_INTERVAL_SECONDS = 1.0

# Same header regex as src/data/ingest.py::_CASE_NUMBER_RE -- see module
# docstring for why this module keeps its own copy rather than importing it.
_CASE_NUMBER_RE = re.compile(r"Case No\.\s*<span[^>]*>([^<]+)</span>")

# Same role-substring rule crm_export's role_slots CTE uses
# (migrations/0004_create_crm_export_mv.sql) -- last match in document
# order wins, so the MCAD enrichment target agrees with the CSV pivot.
_DECEDENT_ROLE_RE = re.compile(r"decedent|deceased", re.IGNORECASE)

# The eight MCAD columns (0001_create_cases.sql) -- populated only here.
# 260807-vfx: guarded by the same provenance predicate the case/party
# upserts use -- a replayed MCAD lookup resolves a SYNTHETIC decedent name
# (the anonymized fixture's own party name, not the real one), so an
# unguarded write here would put a fabricated address onto a real case row
# even when the case/party upserts that preceded it were correctly refused.
_MCAD_UPDATE_SQL = """
UPDATE cases
SET prop_street = %(prop_street)s, prop_city = %(prop_city)s,
    prop_state = %(prop_state)s, prop_zip = %(prop_zip)s,
    mailing_street = %(mailing_street)s, mailing_city = %(mailing_city)s,
    mailing_state = %(mailing_state)s, mailing_zip = %(mailing_zip)s
WHERE case_number = %(case_number)s
    AND provenance_write_allowed(cases.provenance, %(provenance)s)
"""


def _extract_case_number(html: str) -> str:
    """Pull the `26-NNNNN-P`-shaped case number from the CaseDetail page
    header. Returns `""` if absent -- a missing case number is a data gap,
    not a reason to fail the item (mirrors `src/data/ingest.py`)."""
    match = _CASE_NUMBER_RE.search(html)
    return match.group(1).strip() if match else ""


def _find_decedent(parties: list[Party]) -> Party | None:
    """Last party (document order) whose role matches decedent/deceased, or
    `None` -- exactly the `crm_export` role_slots + `DISTINCT ON ... ORDER
    BY party_ordinal DESC` rule (last match in document order wins, D-03)."""
    decedent: Party | None = None
    for party in parties:
        if party.role and _DECEDENT_ROLE_RE.search(party.role):
            decedent = party
    return decedent


def _apply_mcad_enrichment(conn, case_number: str, enrichment: dict, *, provenance: str) -> None:
    """Persist a successful MCAD lookup's property/mailing fields onto the
    already-upserted `cases` row. Runs on the SAME connection/transaction as
    the case/party upsert it follows -- no extra `pool.connection()` round
    trip, no separate commit.

    `provenance` (260807-vfx) is keyword-only with NO default -- this
    function has exactly one caller (`_process_item`), so requiring it is
    strictly better than defaulting it: a replayed MCAD lookup resolves a
    SYNTHETIC decedent name, so an unguarded write here would put a
    fabricated address on a real case row even when every case/party upsert
    was correctly refused. See `_MCAD_UPDATE_SQL`'s own comment.
    """
    conn.execute(
        _MCAD_UPDATE_SQL,
        {
            "case_number": case_number,
            "prop_street": enrichment.get("prop_street") or "",
            "prop_city": enrichment.get("prop_city") or "",
            "prop_state": enrichment.get("prop_state") or "",
            "prop_zip": enrichment.get("prop_zip") or "",
            "mailing_street": enrichment.get("mailing_street") or "",
            "mailing_city": enrichment.get("mailing_city") or "",
            "mailing_state": enrichment.get("mailing_state") or "",
            "mailing_zip": enrichment.get("mailing_zip") or "",
            "provenance": provenance,
        },
    )


def _maybe_enrich(case: ValidatedCase, enricher: "McadEnricher", bucket: "RateLimiter") -> dict | None:
    """Best-effort MCAD lookup for the case's decedent (D-03/D-16): `None`
    when there is no decedent, the decedent's address is already known, the
    address is confidential, or the MCAD call itself fails -- never raises."""
    decedent = _find_decedent(case.parties)
    if decedent is None or not needs_enrichment(decedent):
        return None
    try:
        bucket.acquire("mcad")
        return enricher.lookup(decedent.name, case_number=case.case_number)
    except OdysseyError as exc:
        log_failure(logger, exc)
        return None


def _process_item(
    item: WorkItem,
    source: "OdysseySource",
    enricher: "McadEnricher",
    pool: "ConnectionPool",
    bucket: "RateLimiter",
    *,
    provenance: str,
) -> None:
    """Run one claimed item's fetch -> parse -> (MCAD) -> upsert -> complete
    body, mapping errors per D-09 (see module docstring).

    `provenance` (260807-vfx) is keyword-only with NO default -- `worker_loop`
    derives it once per thread from its own `engine` argument and passes it
    here; there is no code path into this function that leaves provenance
    unnamed (pinned by the AST call-site gate,
    `tests/test_upsert_provenance_guard.py`).
    """
    try:
        bucket.acquire("odyssey")
        html = source.fetch_detail(item.case_id)
        case_info = {"case_id": item.case_id, "case_number": _extract_case_number(html)}
        case = parse_case_detail(html, case_info)

        enrichment = _maybe_enrich(case, enricher, bucket)

        with pool.connection() as conn:
            upsert_case(conn, case, provenance=provenance)
            upsert_parties(conn, case, provenance=provenance)
            if enrichment:
                _apply_mcad_enrichment(conn, case.case_number, enrichment, provenance=provenance)

        complete_item(pool, item.id, item.lease_token)
    except (ParserDriftError, IncompleteCaseError, SessionUnauthorizedError) as exc:
        fail_item_terminal(pool, item.id, item.lease_token, exc)
    except BlockedError as exc:
        fail_item_retryable(pool, item.id, item.lease_token, exc)
    # AuthExpiredError is handled INSIDE source.fetch_detail (Phase 1 D-28,
    # httpx_source.py) -- transparent re-auth + retry once, never surfaces here.
    #
    # D-03 (Phase 13): a final catch-all for any future OdysseyError sibling
    # this except chain does not yet name. This closes the CLASS of bug, not
    # just SessionUnauthorizedError's one instance -- an unmapped error_code
    # silently killing a worker thread is exactly how the SessionUnauthorized
    # gap survived Phase 11 undetected. MUST remain the last clause: every
    # specific error type above is itself an OdysseyError subclass, and
    # Python matches except clauses top-to-bottom -- placed any earlier, this
    # would silently shadow every clause after it (pinned structurally by
    # tests/test_worker_pool.py::test_catch_all_is_the_last_except_clause_in_process_item).
    except OdysseyError as exc:
        logger.error(
            "unmapped OdysseyError reached the worker's terminal guard",
            extra={"job_id": item.job_id, "case_id": exc.case_id, "error_code": exc.error_code},
        )
        fail_item_terminal(pool, item.id, item.lease_token, exc)


def _publish_finalize_events(
    redis_client: "redis_module.Redis | None", pool: "ConnectionPool", job_id: int
) -> None:
    """After a winning `maybe_finalize`: nudge SSE (D-11) and durably XADD
    the completion event (D-18). The nudge follows `publish_progress`'s own
    never-raise contract; the XADD is wrapped separately here -- a genuine
    XADD failure is logged and swallowed so it never crashes the worker
    loop or couples job completion to Redis availability (T-04-19), but it
    is NOT silently treated the same as a dropped progress tick (D-19's
    durability guarantee is real; only the failure-handling site differs).
    """
    if redis_client is None:
        return
    publish_progress(redis_client, job_id)
    try:
        xadd_webhook_event(redis_client, build_webhook_payload(pool, job_id))
    except redis_module.RedisError as exc:
        logger.warning(
            "webhook completion XADD failed -- job finalized in Postgres regardless",
            extra={"job_id": job_id, "error_code": type(exc).__name__},
        )


def worker_loop(
    worker_id: str,
    job_id: int,
    source: "OdysseySource",
    enricher: "McadEnricher",
    pool: "ConnectionPool",
    bucket: "RateLimiter",
    *,
    poll_interval: float = _DEFAULT_POLL_INTERVAL_SECONDS,
    stop_event: threading.Event | None = None,
    redis_client: "redis_module.Redis | None" = None,
    engine: str = DEFAULT_ENGINE,
) -> None:
    """One worker thread's claim/process loop for `job_id`. `source` is
    already built (once, by the caller -- QUEUE-05) and reused for this
    call's whole lifetime; never reconstructed per item.

    Runs until `stop_event` is set (defaults to a private `Event` that is
    never set, i.e. runs forever -- the production container shape). A
    `claim_next` miss sleeps `poll_interval` (via `stop_event.wait`, so a
    shutdown request is honored promptly rather than after a full sleep).

    `redis_client` (Plan 04-06, API-05/API-08) is optional -- `None` (the
    default, and every existing caller in this test suite) simply skips the
    progress-nudge/webhook seam; `main()` threads a real client so the
    production container always publishes. `claims.py`/`finalize.py`
    themselves stay Redis-agnostic (RESEARCH.md Anti-Pattern) -- the seam
    lives entirely here, at the call site.

    `engine` (06-05-PLAN.md gap closure, D-39/D-40) is the value recorded
    on `job_runs.engine` when THIS worker's `maybe_finalize` call is the one
    that wins -- before this fix, `maybe_finalize` was called with no
    `engine` argument at all here, so every event-driven finalize silently
    recorded `finalize.py`'s own default (`DEFAULT_ENGINE`, `"httpx"`)
    regardless of what `--engine`/`--replay` `main()` actually selected;
    `main()` now passes the same `engine` variable its `source_builder`
    closure already captures. 260807-vfx: that same `engine` value now ALSO
    decides whether this worker's writes may overwrite a live row --
    `provenance_for_engine(engine)` is derived exactly once here, before the
    claim loop, so the honest `job_runs.engine` label and the write guard
    can never disagree.
    """
    stop_event = stop_event or threading.Event()
    provenance = provenance_for_engine(engine)
    while not stop_event.is_set():
        items = claim_next(pool, job_id, worker_id, batch_size=1)
        if not items:
            stop_event.wait(poll_interval)
            continue
        item = items[0]
        _process_item(item, source, enricher, pool, bucket, provenance=provenance)
        if redis_client is not None:
            publish_progress(redis_client, item.job_id)
        finalized = maybe_finalize(pool, item.job_id, engine=engine)
        if finalized:
            _publish_finalize_events(redis_client, pool, item.job_id)


@dataclass
class WorkerPoolHandle:
    """A running pool: the `ThreadPoolExecutor` and the `stop_event` that
    signals every worker thread to exit its claim loop after its current
    `poll_interval` wait.

    `futures` (WR-04, 06-REVIEW.md) is every worker thread's `Future`,
    threaded through so `_wait_for_job_terminal` can detect "every worker
    thread has already exited" -- distinct from `stop_event`, which only
    ever transitions worker-side (this handle's own `shutdown`), never
    worker threads dying on their own.
    """

    executor: ThreadPoolExecutor
    stop_event: threading.Event
    futures: list["Future[None]"] = field(default_factory=list)

    def shutdown(self, wait: bool = True) -> None:
        self.stop_event.set()
        self.executor.shutdown(wait=wait)


def _default_source_builder(
    *, bucket: "RateLimiter", transport: httpx.BaseTransport | None
) -> Callable[[], "OdysseySource"]:
    return lambda: build_source(throttle=bucket, transport=transport)


def _run_worker_thread(
    worker_id: str,
    job_id: int,
    source_builder: Callable[[], "OdysseySource"],
    enricher: "McadEnricher",
    pool: "ConnectionPool",
    bucket: "RateLimiter",
    poll_interval: float,
    stop_event: threading.Event,
    redis_client: "redis_module.Redis | None" = None,
    engine: str = DEFAULT_ENGINE,
    job_date_range: tuple[str, str] | None = None,
) -> None:
    # Built ONCE per thread -- this call site IS the one-session-per-worker
    # mechanism (QUEUE-05).
    source = source_builder()
    # 10-07 retry fix (second pass): a worker session that has never
    # searched must not go straight to fetch_detail -- CaseDetail.aspx
    # ties authorization to "this case appeared in a rendered search
    # result this session", not merely "this session searched"
    # (HttpxOdysseySource.set_warmup_range's docstring has the live
    # reproduction). `job_date_range` is this job's own date_from/date_to
    # -- the exact range discovery already searched to produce every
    # work_items row for this job -- so warming up with it guarantees
    # every case this worker might claim was already rendered once.
    # `hasattr` guard: only HttpxOdysseySource implements this; a stub/spy
    # source in tests, or a future non-searching engine, simply skips it.
    if job_date_range is not None and hasattr(source, "set_warmup_range"):
        source.set_warmup_range(*job_date_range)
    worker_loop(
        worker_id,
        job_id,
        source,
        enricher,
        pool,
        bucket,
        poll_interval=poll_interval,
        stop_event=stop_event,
        redis_client=redis_client,
        engine=engine,
    )


def _log_worker_thread_result(worker_id: str, job_id: int, future: "Future[None]") -> None:
    """`add_done_callback` target for every worker thread's `Future`
    (05-REVIEW.md WR-03 fix).

    `_process_item` only maps `(ParserDriftError, IncompleteCaseError)` and
    `BlockedError` (see this module's own docstring, D-09) -- anything else
    raised inside a worker's claim loop (an unmapped `OdysseyError`
    subclass, an `upsert_case`/`complete_item` failure, `source_builder()`
    itself raising) propagates out of `_run_worker_thread` uncaught.
    `ThreadPoolExecutor` swallows an unhandled exception inside a submitted
    callable unless something inspects its `Future` (`.result()`/
    `.exception()`) -- before this fix, nothing did, so that worker thread
    simply exited: permanently, silently, with zero signal that concurrency
    degraded from N workers to N-1, N-2, etc.

    Deliberately NOT a bare `try/except Exception` wrapped around
    `_run_worker_thread`'s own body (the finding's own suggested snippet) --
    `tests/test_no_silent_except.py`'s static gate over `src/` forbids any
    `except` clause naming bare `Exception` as its only caught type,
    precisely because a generic catch-and-continue is easy to write in a
    way that swallows real signal. Inspecting an already-completed `Future`
    from the CALLING thread (here, whichever thread completes it) achieves
    the same visibility -- turning a silently-lost worker into one ERROR log
    line -- without adding any new exception-handling control flow to the
    worker's own claim loop.
    """
    exc = future.exception()
    if exc is not None:
        logger.error(
            "worker thread died unexpectedly -- pool permanently lost this worker",
            extra={"worker_id": worker_id, "job_id": job_id, "error_code": type(exc).__name__},
            exc_info=exc,
        )


# 10-07 retry fix (second pass): read once per run_pool call (not once per
# worker thread -- the value is identical for every worker on this job), so
# every worker's warm-up search covers this job's real date range instead
# of the disposable placeholder that live reproduction proved insufficient
# (HttpxOdysseySource.set_warmup_range's docstring).
_SELECT_JOB_DATE_RANGE_SQL = "SELECT date_from, date_to FROM jobs WHERE id = %(job_id)s"


def _get_job_date_range(pool: "ConnectionPool", job_id: int) -> tuple[str, str] | None:
    """This job's `(date_from, date_to)`, or `None` if the job row is
    somehow absent -- callers treat `None` as "fall back to the disposable
    warm-up date" rather than raising, since a missing job row is already a
    problem `claim_next` would surface on its own claim attempt."""
    with pool.connection() as conn:
        row = conn.execute(_SELECT_JOB_DATE_RANGE_SQL, {"job_id": job_id}).fetchone()
    return (row[0], row[1]) if row is not None else None


def run_pool(
    pool: "ConnectionPool",
    bucket: "RateLimiter",
    enricher: "McadEnricher",
    job_id: int,
    *,
    concurrency: int | None = None,
    transport: httpx.BaseTransport | None = None,
    source_builder: Callable[[], "OdysseySource"] | None = None,
    poll_interval: float = _DEFAULT_POLL_INTERVAL_SECONDS,
    stop_event: threading.Event | None = None,
    redis_client: "redis_module.Redis | None" = None,
    engine: str = DEFAULT_ENGINE,
) -> WorkerPoolHandle:
    """Build a `ThreadPoolExecutor(max_workers=concurrency)` for `job_id` and
    submit one `worker_loop` task per worker, each building its OWN source
    via `source_builder` exactly once (QUEUE-05).

    `source_builder` defaults to `lambda: build_source(throttle=bucket,
    transport=transport)` -- the seam tests inject a spy/fixture-bound
    builder through (Task 3). Returns a `WorkerPoolHandle` immediately;
    workers run until `handle.shutdown()` is called (or the process exits).

    `redis_client` (Plan 04-06) is optional and threaded straight through to
    every `worker_loop` call -- see that function's docstring. `engine`
    (06-05-PLAN.md gap closure) is threaded the same way, purely for what
    gets recorded on `job_runs.engine` at finalize time -- it plays no part
    in which transport/session `source_builder` itself constructs.
    """
    resolved_concurrency = concurrency or int(
        os.environ.get(WORKER_CONCURRENCY_ENV, _DEFAULT_CONCURRENCY)
    )
    resolved_stop_event = stop_event or threading.Event()
    build = source_builder or _default_source_builder(bucket=bucket, transport=transport)
    job_date_range = _get_job_date_range(pool, job_id)

    executor = ThreadPoolExecutor(max_workers=resolved_concurrency)
    futures: list["Future[None]"] = []
    for i in range(resolved_concurrency):
        worker_id = f"worker-{socket.gethostname()}-{os.getpid()}-{i}"
        future = executor.submit(
            _run_worker_thread,
            worker_id,
            job_id,
            build,
            enricher,
            pool,
            bucket,
            poll_interval,
            resolved_stop_event,
            redis_client,
            engine,
            job_date_range,
        )
        # WR-03: without inspecting this Future, an exception _run_worker_thread
        # doesn't itself handle would silently end this worker thread with no
        # operator-visible signal -- see _log_worker_thread_result's docstring.
        future.add_done_callback(
            lambda f, worker_id=worker_id, job_id=job_id: _log_worker_thread_result(
                worker_id, job_id, f
            )
        )
        futures.append(future)
    return WorkerPoolHandle(executor=executor, stop_event=resolved_stop_event, futures=futures)


# Same shape as src/queue/consumer.py::_MARK_DEGRADED_SQL -- a run-level
# failure is always persisted to the live `jobs` row directly, never merely
# logged (threat T-03-02). Kept as this module's own copy rather than a
# cross-module import (IN-04, 06-REVIEW.md: same duplication already noted
# between consumer.py/worker.py's _env_flag/finalize-publish helpers).
_MARK_DEGRADED_SQL = """
UPDATE jobs SET status = 'degraded', degraded = true WHERE id = %(job_id)s
"""


def _mark_degraded(pool: "ConnectionPool", job_id: int) -> None:
    """Persist a run-level failure directly to the live `jobs` row (WR-04,
    06-REVIEW.md) -- used when every worker thread has died and the job can
    never reach a terminal state on its own."""
    with pool.connection() as conn:
        conn.execute(_MARK_DEGRADED_SQL, {"job_id": job_id})


def _wait_for_job_terminal(
    pool: "ConnectionPool",
    job_id: int,
    poll_interval: float,
    futures: "list[Future[None]] | None" = None,
) -> None:
    """Block the calling (main) thread until every `work_items` row for
    `job_id` is terminal -- `main()`'s own poll, distinct from each worker
    thread's claim-poll loop.

    `futures` (WR-04, 06-REVIEW.md) is the pool's worker `Future`s, an
    optional seam so this stays callable with no pool at all (tests). When
    every submitted worker `Future` has already completed (each worker
    thread's claim loop only ever exits via `stop_event` -- which nothing
    sets while this function is running -- or an unhandled exception,
    `_log_worker_thread_result`'s own WR-03 signal), the pool is dead and
    can never claim another item, so `all_terminal` would otherwise never
    return `True` and this would block the daemon forever on one job. In
    that case the job is marked degraded directly and control returns to
    the caller instead of hanging indefinitely.
    """
    while not all_terminal(pool, job_id):
        if futures and all(f.done() for f in futures):
            logger.error(
                "every worker thread has exited but job has pending work_items -- "
                "marking job degraded rather than hanging forever",
                extra={"job_id": job_id},
            )
            _mark_degraded(pool, job_id)
            return
        time.sleep(poll_interval)


# D-08/D-09/D-10: the long-lived daemon's job-selection query. Oldest job
# (by jobs.submitted_at, then id as a deterministic tiebreak) that has at
# least one pending, ready-to-run (available_at <= now()) work_items row --
# the exact same eligibility a claim_next(pool, job_id, ...) call would see
# for that job. A job whose items are all done/failed (no pending row left)
# is never selected. Reuses work_items_claim_idx (job_id, available_at)
# WHERE status = 'pending' (migrations/0006_create_work_items.sql) via the
# EXISTS subquery's own WHERE clause.
_SELECT_NEXT_JOB_SQL = """
SELECT j.id
FROM jobs j
WHERE EXISTS (
    SELECT 1
    FROM work_items wi
    WHERE wi.job_id = j.id
      AND wi.status = 'pending'
      AND wi.available_at <= now()
)
ORDER BY j.submitted_at ASC, j.id ASC
LIMIT 1
"""


def _select_next_pending_job(pool: "ConnectionPool") -> int | None:
    """The daemon's job-selection query (D-09/D-10): the oldest job with at
    least one pending, available work_items row, or `None` if nothing is
    eligible right now. Does NOT change `claim_next`'s per-job signature --
    this only picks which `job_id` the daemon hands to the existing
    per-job `run_pool`/`claim_next` path next."""
    with pool.connection() as conn:
        row = conn.execute(_SELECT_NEXT_JOB_SQL).fetchone()
    return row[0] if row is not None else None


def _run_one_job_to_terminal(
    pool: "ConnectionPool",
    bucket: "RateLimiter",
    enricher: "McadEnricher",
    job_id: int,
    *,
    concurrency: int | None,
    source_builder: Callable[[], "OdysseySource"],
    redis_client: "redis_module.Redis | None",
    engine: str = DEFAULT_ENGINE,
) -> None:
    """Run `job_id` to terminal via the existing per-job `run_pool` +
    `_wait_for_job_terminal` path, then shut the pool down -- the single-job
    body shared by both the one-shot `--job-id` CLI path and each iteration
    of the long-lived daemon's discover-loop (D-09). `claim_next`'s per-job
    signature is untouched; this only decides WHICH job_id to hand it."""
    handle = run_pool(
        pool,
        bucket,
        enricher,
        job_id,
        concurrency=concurrency,
        source_builder=source_builder,
        redis_client=redis_client,
        engine=engine,
    )
    try:
        _wait_for_job_terminal(
            pool,
            job_id,
            poll_interval=_DEFAULT_POLL_INTERVAL_SECONDS,
            futures=handle.futures,
        )
    finally:
        handle.shutdown(wait=True)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: apply pending migrations, build the pool + Redis
    token bucket + MCAD enricher, then either work one named job
    (`--job-id`) to terminal and exit, or -- when `--job-id` is omitted --
    run the long-lived poll-for-pending-work daemon (D-08/D-09/D-10).

    Runnable as `python -m src.queue.worker [--job-id 1] [--concurrency 8]
    [--engine httpx] [--replay] [--poll-interval 1.0]`.

    **One-job mode** (`--job-id` given): identical to the pre-Phase-5
    behavior -- work exactly that job to terminal, then exit. `--job-id` is
    this module's own addition (not spelled out in 03-07-PLAN.md's action
    text) -- `run_pool`/`claim_next` are structurally scoped to one job
    (`claims.py`'s `claim_next(pool, job_id, ...)`); see 03-07-SUMMARY.md.

    **Poll mode** (`--job-id` omitted, the new compose default, D-08): loop
    forever calling `_select_next_pending_job` (the oldest job with pending,
    available work_items -- D-09/D-10) and running that ONE job to terminal
    via the same `run_pool`/`_wait_for_job_terminal` path as one-job mode,
    never building two pools concurrently. A requeued item (a row flipped
    back to `pending`, `src/queue/claims.py::requeue_item`) is discovered
    automatically on the next poll iteration with no extra signal. When
    nothing is eligible, sleeps `poll_interval` and re-polls. This is what
    replaces the compose `worker` service's prior crash-loop on
    `--job-id required=True` (05-01-PLAN.md Task 2).

    `--replay` (default from the `REPLAY` env var, see `REPLAY_ENV`) is
    Plan 08's own addition (03-08-SUMMARY.md) for the network-free
    docker-kill demo; unchanged by either mode.
    """
    arg_parser = argparse.ArgumentParser(
        description="Run the worker pool for one job, or poll forever for pending work (QUEUE-05)."
    )
    arg_parser.add_argument("--job-id", type=int, default=None, dest="job_id")
    arg_parser.add_argument("--concurrency", type=int, default=None)
    arg_parser.add_argument("--engine", default=DEFAULT_ENGINE)
    arg_parser.add_argument(
        "--replay",
        action="store_true",
        default=_env_flag(REPLAY_ENV),
        help="Ride FixtureReplayTransport over tests/fixtures/happy_path instead of "
        "the live portal (default: the REPLAY env var).",
    )
    arg_parser.add_argument(
        "--poll-interval",
        type=float,
        default=_DEFAULT_POLL_INTERVAL_SECONDS,
        dest="poll_interval",
        help="Poll-mode only: seconds to sleep between job-selection attempts "
        "when nothing is currently eligible (default: %(default)s).",
    )
    args = arg_parser.parse_args(argv)

    dsn = os.environ.get("DATABASE_URL")
    run_migrations(dsn=dsn)

    # WR-02 (13-REVIEW.md): every resource opened below must get a matching
    # close even if a *later* construction step raises -- e.g. a malformed
    # REDIS_URL raising inside `Redis.from_url`, or `load_replay_fixtures()`
    # raising when the replay fixture set is missing/corrupted. Each
    # try/finally below is scoped to close only the resource(s) already
    # open at that nesting level, so a failure at any point unwinds cleanly
    # instead of leaking connections past `pool.close()`/`redis_client.close()`
    # /`mcad_client.close()`.
    pool = build_pool(dsn=dsn)
    try:
        redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
        redis_client = redis_module.Redis.from_url(redis_url, decode_responses=True)
        try:
            bucket = RedisTokenBucket(redis_client, ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)
            mcad_bucket = RedisTokenBucket(redis_client, MCAD_RATE_PER_SEC, MCAD_BURST)

            mcad_client = httpx.Client()
            try:
                accessor = McadTokenAccessor(mcad_client, mcad_bucket)
                enricher = McadEnricher(mcad_client, accessor, mcad_bucket)

                # `build_engine` is what `build_source` actually constructs a
                # transport for -- factory.py's own accepted-engines tuple
                # only names the two real engines, so this value must stay
                # the bare engine name regardless of replay. `recorded_engine`
                # (D-39/D-40, 06-05-PLAN.md) is the separate, honest value
                # written to `job_runs.engine` at finalize time: a replayed
                # run's sub-second duration attributed to a bare "httpx"
                # engine would, once a reviewer understood it was a fixture
                # replay, discount every other number in the repo, so this
                # diverges from `build_engine` on the replay branch --
                # RunHistory.tsx renders whatever GET /jobs reports verbatim
                # (D-41), so this recorded value is the whole fix.
                build_engine = "httpx" if args.replay else args.engine
                recorded_engine = "httpx-replay" if args.replay else args.engine
                transport = (
                    FixtureReplayTransport(load_replay_fixtures()) if args.replay else None
                )

                def source_builder() -> "OdysseySource":
                    return build_source(engine=build_engine, throttle=bucket, transport=transport)

                if args.job_id is not None:
                    logger.info(
                        "worker pool starting (one-job mode)",
                        extra={
                            "job_id": args.job_id,
                            "concurrency": args.concurrency,
                            "engine": recorded_engine,
                            "replay": args.replay,
                        },
                    )
                    _run_one_job_to_terminal(
                        pool,
                        bucket,
                        enricher,
                        args.job_id,
                        concurrency=args.concurrency,
                        source_builder=source_builder,
                        redis_client=redis_client,
                        engine=recorded_engine,
                    )
                    logger.info("worker pool finished", extra={"job_id": args.job_id})
                else:
                    logger.info(
                        "worker daemon starting (poll mode)",
                        extra={
                            "concurrency": args.concurrency,
                            "engine": recorded_engine,
                            "replay": args.replay,
                            "poll_interval": args.poll_interval,
                        },
                    )
                    while True:
                        job_id = _select_next_pending_job(pool)
                        if job_id is None:
                            time.sleep(args.poll_interval)
                            continue
                        logger.info(
                            "daemon selected next pending job", extra={"job_id": job_id}
                        )
                        _run_one_job_to_terminal(
                            pool,
                            bucket,
                            enricher,
                            job_id,
                            concurrency=args.concurrency,
                            source_builder=source_builder,
                            redis_client=redis_client,
                            engine=recorded_engine,
                        )
                        logger.info(
                            "daemon finished job, resuming poll", extra={"job_id": job_id}
                        )
            finally:
                mcad_client.close()
        finally:
            redis_client.close()
    finally:
        pool.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
