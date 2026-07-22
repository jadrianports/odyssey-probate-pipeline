"""Discoverer consumer-group loop -- consumes `jobs:discover`, runs the
inherently-sequential search+pagination under its own single session, and
idempotently seeds durable `work_items` rows (QUEUE-01, D-02).

`ensure_group` creates the `discoverers` consumer group idempotently
(`xgroup_create(id="0", mkstream=True)`, catching `BUSYGROUP`) so a worker
container that starts after the Stream already has messages still sees them
from the beginning (RESEARCH.md § Stream Topology). The hot read loop
(`consume_once`) reads ONLY new, never-delivered entries via `XREADGROUP
streams={STREAM: ">"}` -- never id `"0"`, which would re-deliver this
consumer's own still-pending entries on every iteration and permanently
defeat a future `XAUTOCLAIM` staleness sweep (Plan 06's extension point;
RESEARCH.md's Common Pitfalls names this exact mistake).

`run_discovery` builds its own `OdysseySource` via the injected
`source_builder` (production default: `build_source(throttle=..., transport=
...)`), calls `collect_all_pages` (recursive date-range narrowing, D-02),
extracts CaseIDs from every returned page via `extract_case_ids`, and seeds
each one as a `work_items` row via `INSERT ... ON CONFLICT (job_id,
case_id) DO NOTHING` (D-15) -- re-running discovery for the same job (a
redelivery, a manual re-run, or Plan 06's PEL reclaim) is therefore always
safe: only rows not already seeded are inserted, and `collected_count`
reflects actual inserts, never attempted ones (RESEARCH.md Open Question 1's
operational redefinition of "reported vs. collected").

This module is deliberately structured as small, separately-callable pieces
(`ensure_group` / `extract_case_ids` / `run_discovery` / `consume_once`)
rather than one inlined loop -- Plan 06 extends this module with two more
pieces at the same level: `reclaim_stale_discoveries` (a periodic, separate
`XAUTOCLAIM` sweep recovering a dead discoverer's unacked message, with a
delivery-count poison-pill circuit breaker) and `reconcile` (QUEUE-11's
reported-vs-collected mismatch check, persisted to `jobs.reported_count`/
`degraded` rather than merely logged -- threat T-03-02). Both call sites
reuse `run_discovery` unchanged, exercising the same `ON CONFLICT (job_id,
case_id) DO NOTHING` idempotent reseed path a normal `consume_once` delivery
does.

05-REVIEW.md CR-02: `reclaim_stale_discoveries` was implemented and tested
in isolation but never actually invoked by the running process -- `main()`'s
own `while True` loop only ever called `consume_once`, so a discoverer dying
mid-message left its PEL entry stranded forever. `run_forever` is the fix:
`main()`'s long-lived loop, extracted as its own testable piece, calling
`reclaim_stale_discoveries` every `POLLS_PER_RECLAIM`th poll with the SAME
`source_builder`/`throttle`/`transport` `consume_once` uses.

No case-level data (party name, address, DOD, attorney phone) is ever
placed in a Redis key, a Stream message field, or a log line here -- the
Stream carries only job/source/date metadata, and every log call below logs
`job_id`/`case_id`/counts only (V7, threat T-03-04). All SQL is bound via
`%(name)s` placeholders, never f-string-built (threat T-03-05, V5).
"""

from __future__ import annotations

import argparse
import os
import re
import socket
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

import psycopg
import redis as redis_module

from src.common.logging import get_logger
from src.data.migrate import run_migrations
from src.data.pool import build_pool
from src.queue.finalize import maybe_finalize
from src.realtime.publisher import build_webhook_payload, publish_progress, xadd_webhook_event
from src.replay.happy_path import load_replay_fixtures
from src.replay.transport import FixtureReplayTransport
from src.sources.odyssey.errors import OdysseyError
from src.sources.odyssey.factory import DEFAULT_ENGINE, build_source
from src.sources.odyssey.pager import PaginationLoopError
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC
from src.throttle.redis_bucket import RedisTokenBucket

if TYPE_CHECKING:
    import redis
    from psycopg_pool import ConnectionPool

    from src.sources.odyssey.protocol import OdysseySource

logger = get_logger(__name__)

STREAM = "jobs:discover"
GROUP = "discoverers"

CONSUMER_NAME = f"worker-{socket.gethostname()}-{os.getpid()}"

# A discovery message reclaimed (XCLAIM'd/XAUTOCLAIM'd) more than this many
# times without ever being XACK'd is a Stream-level crash-loop signal
# (RESEARCH.md § Stream Topology's poison-pill circuit breaker) -- its jobs
# row is marked degraded directly rather than reclaimed forever.
POISON_THRESHOLD = 3

# 05-REVIEW.md CR-02: `reclaim_stale_discoveries` was fully implemented and
# tested but never actually invoked by the running process -- `main()`'s
# `while True` loop only ever called `consume_once`, so a discoverer that
# died mid-message left its PEL entry stranded forever. `run_forever` (below)
# calls the XAUTOCLAIM sweep once every this-many `consume_once` polls.
POLLS_PER_RECLAIM = 30

# 03-08 deviation (Rule 2): this module had no process entry point before
# Plan 08 -- see main()'s own docstring. REPLAY=true (compose env) /
# --replay (CLI) mirrors src/queue/worker.py's own flag of the same name.
REPLAY_ENV = "REPLAY"


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}

# The portal's own CaseID=(\d+) link pattern (src/bench/caseids.py's
# docstring), as it appears in a search-result row's anchor href -- there is
# no Phase 1 search-row extractor to reuse, so this is this plan's own.
_CASE_ID_LINK_RE = re.compile(r"CaseID=(\d+)")

_SEED_SQL = """
INSERT INTO work_items (job_id, case_id)
VALUES (%(job_id)s, %(case_id)s)
ON CONFLICT (job_id, case_id) DO NOTHING
"""

# Used both by reclaim_stale_discoveries()'s poison-pill path and by
# reconcile()'s PaginationLoopError path (RESEARCH.md § Stream Topology /
# Q6) -- a run-level failure is always persisted to the live `jobs` row
# directly, never merely logged (threat T-03-02).
_MARK_DEGRADED_SQL = """
UPDATE jobs SET status = 'degraded', degraded = true WHERE id = %(job_id)s
"""

# `RETURNING date_from, date_to` lets the mismatch WARN log carry the run's
# date range (this plan's own must_haves) without a second round trip or
# widening reconcile()'s (pool, job_id, result) signature to also accept the
# range explicitly -- jobs already carries it.
_RECONCILE_SQL = """
UPDATE jobs
SET reported_count = %(reported)s,
    degraded = %(mismatch)s OR degraded
WHERE id = %(job_id)s
RETURNING date_from, date_to
"""


@dataclass(frozen=True)
class DiscoveryResult:
    """`reported_count` = rows rendered across every discovery page;
    `collected_count` = rows that actually survived Postgres seeding (D-15's
    `ON CONFLICT DO NOTHING`'s real insert count) -- see RESEARCH.md Open
    Question 1 for why there is no portal-reported total to compare against
    instead.
    """

    reported_count: int
    collected_count: int


def _mark_degraded(pool: "ConnectionPool", job_id: int) -> None:
    """Persist a run-level failure directly to the live `jobs` row (threat
    T-03-02 -- never merely logged). Shared by `reclaim_stale_discoveries`'
    poison-pill path and `reconcile`'s `PaginationLoopError` path.
    """
    with pool.connection() as conn:
        conn.execute(_MARK_DEGRADED_SQL, {"job_id": job_id})


def reconcile(pool: "ConnectionPool", job_id: int, result: "DiscoveryResult") -> None:
    """Persist `result.reported_count` to `jobs.reported_count`, and set
    `jobs.degraded = true` on a genuine reported-vs-collected mismatch
    (QUEUE-11, RESEARCH.md Open Question 1's operational redefinition).

    A *full reseed* -- `collected_count == 0` while `reported_count > 0` --
    is deliberately excluded from the mismatch check. `run_discovery`'s seed
    step is `INSERT ... ON CONFLICT (job_id, case_id) DO NOTHING` (D-15): the
    only way every single rendered row can insert 0 rows is that every
    `(job_id, case_id)` pair already existed -- the deterministic signature
    of an idempotent re-run (a redelivered/reclaimed discovery message, see
    `reclaim_stale_discoveries`), not row-extraction or seeding loss. A
    *partial* shortfall (some, not all, rows failed to land) still trips the
    mismatch and is exactly what this check exists to catch. `degraded` is
    OR'd with its current value so a prior degradation (e.g. a poison-pill
    or `PaginationLoopError` already recorded for this job) is never
    silently cleared by a later, individually-clean reconcile call.
    """
    reported = result.reported_count
    collected = result.collected_count
    full_reseed = collected == 0 and reported > 0
    mismatch = reported != collected and not full_reseed

    with pool.connection() as conn:
        row = conn.execute(
            _RECONCILE_SQL,
            {
                "reported": reported,
                "collected": collected,
                "job_id": job_id,
                "mismatch": mismatch,
            },
        ).fetchone()

    if mismatch:
        date_from, date_to = row if row is not None else (None, None)
        logger.warning(
            "discovery reported/collected count mismatch",
            extra={
                "job_id": job_id,
                "reported_count": reported,
                "collected_count": collected,
                "date_from": date_from,
                "date_to": date_to,
            },
        )


def ensure_group(redis_client: "redis.Redis") -> None:
    """Create the `discoverers` consumer group on `jobs:discover`, idempotently.

    `id="0"` (not the default `"$"`) so a group created after messages
    already exist still sees them. Safe to call on every process startup --
    a `BUSYGROUP` response (group already exists) is swallowed; any other
    `ResponseError` propagates.
    """
    try:
        redis_client.xgroup_create(name=STREAM, groupname=GROUP, id="0", mkstream=True)
    except redis_module.exceptions.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def extract_case_ids(html: str) -> list[str]:
    """Extract every CaseID from a search-results page's row links, deduped
    within the page while preserving first-seen order.
    """
    seen: dict[str, None] = {}
    for match in _CASE_ID_LINK_RE.finditer(html):
        seen.setdefault(match.group(1), None)
    return list(seen)


def _default_source_builder(
    *, throttle: object | None = None, transport: object | None = None
) -> "OdysseySource":
    return build_source(throttle=throttle, transport=transport)


def _maybe_finalize_and_publish(
    redis_client: "redis.Redis | None", pool: "ConnectionPool", job_id: int, engine: str
) -> None:
    """06-05 gap closure (Rule 3): a job whose `work_items` count is zero
    right after discovery seeding -- either a genuine "no records found"
    page for the requested date range, or a `PaginationLoopError` (which
    always seeds zero) -- is never selected by `src/queue/worker.py`'s
    poll-mode daemon (`_select_next_pending_job` only selects jobs with at
    least one *pending* item), so no worker thread ever calls
    `maybe_finalize` for it (that call lives at the bottom of each worker's
    per-item body, `src/queue/worker.py::worker_loop`). Left unfixed, such a
    job sits at `status='queued'` forever: never surfacing in run history,
    never returned as terminal by `GET /jobs/{job_id}`, and (discovered
    live while verifying 06-05-PLAN.md) hanging its own boot-time demo
    seeder's poll until a timeout.

    `maybe_finalize` is documented as safe to call speculatively -- its own
    advisory-lock guard makes every call except the true last one a cheap
    no-op, so calling it here after EVERY discovery (not only the zero-item
    case) is safe: for a normal non-empty discovery, work_items are still
    `pending` immediately after this seed, so the call below simply returns
    `False` and changes nothing; a worker thread finalizes it normally,
    later, exactly as before this fix.

    Mirrors `src/queue/worker.py::_publish_finalize_events` (SSE nudge +
    durable webhook XADD, never crashing this loop on a Redis hiccup, and
    the same `redis_client is None` no-op for callers/tests that pass no
    Redis client at all) -- duplicated rather than imported, since that
    function is module-private to `worker.py`.
    """
    if not maybe_finalize(pool, job_id, engine=engine):
        return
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


def run_discovery(
    redis_client: "redis.Redis | None",
    pool: "ConnectionPool",
    fields: dict[str, str],
    *,
    source_builder: Callable[..., "OdysseySource"] = _default_source_builder,
    throttle: object | None = None,
    transport: object | None = None,
    engine: str = DEFAULT_ENGINE,
) -> DiscoveryResult:
    """Run one discovery: build a source, collect all pages, seed work_items.

    `fields` is the Stream message's field dict (`job_id`, `source`,
    `date_from`, `date_to`, `overlap_days` -- all strings, as XADD/XREADGROUP
    carry them). `redis_client` is used to nudge SSE and durably XADD a
    completion webhook event on the zero-items finalize path this function
    now covers (see `_maybe_finalize_and_publish`) -- previously accepted
    only for symmetry with `consume_once`/as Plan 06's extension point.
    `engine` (D-39/D-40, mirrors `src/queue/worker.py`'s own literal) is the
    value recorded on `job_runs.engine` for a discovery-triggered finalize,
    so a replay run's zero-item row is just as honestly labelled as any
    worker-finalized row -- `main()` passes `"httpx-replay"` under `REPLAY`.

    Builds its own `OdysseySource` via `source_builder` exactly once -- this
    IS the one-session-per-worker mechanism (QUEUE-05 for the discovery
    role), never constructed per-page or per-row.

    A `PaginationLoopError` (an unsplittable single-day chunk still over the
    200-row display cap, RESEARCH.md Open Question 1) aborts the whole
    range's collection -- it is caught here rather than propagating and
    crashing the caller: the job's `jobs` row is marked degraded directly
    (independent of the reported-vs-collected arithmetic, since this chunk
    contributes 0 to `reported_count`, which would otherwise mask the gap as
    "0 reported, 0 collected, no mismatch" -- RESEARCH.md Open Question 1),
    and a `DiscoveryResult(0, 0)` is returned so the caller (`consume_once`
    / `reclaim_stale_discoveries`) still XACKs the message -- retrying the
    same date range would only fail identically, this is a durable, terminal
    signal, not a transient one to reclaim again. This branch also seeds
    zero work_items, so it finalizes via the same gap-closure call below.
    """
    job_id = int(fields["job_id"])
    source = source_builder(throttle=throttle, transport=transport)
    try:
        pages = source.collect_all_pages(fields["date_from"], fields["date_to"])
    except PaginationLoopError as exc:
        _mark_degraded(pool, job_id)
        logger.warning(
            "pagination loop -- marking job degraded (chunk contributed 0 to "
            "reported_count)",
            extra={
                "job_id": job_id,
                "date_from": fields["date_from"],
                "date_to": fields["date_to"],
                "error_code": getattr(exc, "error_code", "pagination-loop"),
            },
        )
        _maybe_finalize_and_publish(redis_client, pool, job_id, engine)
        return DiscoveryResult(reported_count=0, collected_count=0)

    reported_count = 0
    collected_count = 0
    with pool.connection() as conn:
        for html in pages:
            case_ids = extract_case_ids(html)
            reported_count += len(case_ids)
            for case_id in case_ids:
                cur = conn.execute(_SEED_SQL, {"job_id": job_id, "case_id": case_id})
                if cur.rowcount == 1:
                    collected_count += 1

    result = DiscoveryResult(reported_count=reported_count, collected_count=collected_count)
    reconcile(pool, job_id, result)

    logger.info(
        "discovery seeded work_items",
        extra={
            "job_id": job_id,
            "reported_count": reported_count,
            "collected_count": collected_count,
        },
    )
    _maybe_finalize_and_publish(redis_client, pool, job_id, engine)
    return result


def consume_once(
    redis_client: "redis.Redis | None",
    pool: "ConnectionPool",
    *,
    source_builder: Callable[..., "OdysseySource"] = _default_source_builder,
    throttle: object | None = None,
    transport: object | None = None,
    block_ms: int = 5000,
    engine: str = DEFAULT_ENGINE,
) -> DiscoveryResult | None:
    """Read one new discovery message via `XREADGROUP streams={STREAM: '>'}`,
    run discovery, and `XACK` it. Returns `None` if nothing was available
    within `block_ms` (the caller's normal poll-loop no-op case).

    05-01 Task 3 deviation (Rule 2 -- runtime-wiring checkpoint finding): the
    `run_discovery` call is wrapped in a `try/except (OdysseyError, KeyError,
    ValueError)` so a single bad message can never crash this function's
    caller. `run_discovery` already catches `PaginationLoopError` internally
    and marks the job degraded (see its own docstring); this `except` is the
    same treatment for whatever `OdysseyError` subclass escapes it instead
    -- most concretely `UnmatchedFixtureError` (a still-truncated real
    search fixture whose narrowed sub-range was never captured), which
    would otherwise propagate out of `main()`'s forever loop and crash-loop
    the whole consumer container (05-01's Task 3 checkpoint finding).

    05-REVIEW.md CR-01: `KeyError` (a missing `job_id`/`date_from`/`date_to`
    field) and `ValueError` (a non-numeric `job_id`) from `run_discovery`'s
    own defenseless `fields["job_id"]`/`int(...)` reads are ALSO message-shape
    failures, not infra faults -- they are added to this same tuple rather
    than left to escape uncaught (the module docstring's "a single bad
    message can never crash this function's caller" claim was not fully true
    before this fix). `job_id` is salvaged from the raw fields when possible
    (mirrors the poison-pill path: mark degraded, then XACK); when `job_id`
    itself is missing or non-numeric, there is no valid `jobs` row to mark,
    so mark-degraded is skipped, but the message is still XACK'd rather than
    left to redeliver identically forever.

    Deliberately scoped to `(OdysseyError, KeyError, ValueError)` (message-
    shape/content failures), not a bare `Exception` (`tests/test_no_silent_
    except.py`'s static gate forbids that, and for good reason here too): a
    genuine infra fault -- a `psycopg`/Postgres or redis-py error from this
    same call -- is not a per-message content problem and should still
    propagate and crash this process rather than be silently attributed to
    "this job is bad data". Mirrors `reclaim_stale_discoveries`' poison-pill
    branch: mark the job degraded directly (never merely logged, T-03-02)
    and still `XACK`, chosen over leaving the message pending because this
    class of failure is deterministic for this exact message -- the same
    date range raises identically on redelivery, so leaving it pending
    would only let `XAUTOCLAIM` re-attempt and re-fail it forever until it
    happened to cross `POISON_THRESHOLD`; XACKing now reaches the same
    terminal outcome without inflating that message's delivery count in
    the meantime.
    """
    resp = redis_client.xreadgroup(
        groupname=GROUP,
        consumername=CONSUMER_NAME,
        streams={STREAM: ">"},
        count=1,
        block=block_ms,
    )
    if not resp:
        return None

    [(_stream_name, messages)] = resp
    message_id, fields = messages[0]
    try:
        result = run_discovery(
            redis_client,
            pool,
            fields,
            source_builder=source_builder,
            throttle=throttle,
            transport=transport,
            engine=engine,
        )
    except (OdysseyError, KeyError, ValueError):
        job_id_raw = fields.get("job_id")
        logger.exception(
            "consume_once: discovery failed -- marking job degraded, not "
            "crashing consumer",
            extra={"job_id": job_id_raw, "message_id": message_id},
        )
        if job_id_raw is not None:
            try:
                job_id_int = int(job_id_raw)
            except ValueError:
                # CR-01: job_id itself is unsalvageable (non-numeric) -- no
                # valid jobs row to mark degraded. Still XACK below rather
                # than leave this deterministically-bad message pending.
                logger.warning(
                    "consume_once: job_id field is not salvageable as an "
                    "int -- skipping mark-degraded, still acking",
                    extra={"job_id_raw": job_id_raw, "message_id": message_id},
                )
            else:
                try:
                    _mark_degraded(pool, job_id_int)
                except psycopg.Error:
                    logger.exception(
                        "consume_once: failed to mark job degraded after "
                        "discovery error",
                        extra={"job_id": job_id_int, "message_id": message_id},
                    )
                else:
                    # 06-05 gap closure: this job seeded zero work_items
                    # (the error happened before/without a successful seed
                    # loop), so it needs the same explicit finalize as
                    # run_discovery's own zero-items paths -- see
                    # _maybe_finalize_and_publish's docstring.
                    _maybe_finalize_and_publish(redis_client, pool, job_id_int, engine)
        redis_client.xack(STREAM, GROUP, message_id)
        return DiscoveryResult(reported_count=0, collected_count=0)

    redis_client.xack(STREAM, GROUP, message_id)
    return result


def reclaim_stale_discoveries(
    redis_client: "redis.Redis | None",
    pool: "ConnectionPool",
    min_idle_ms: int = 120_000,
    *,
    source_builder: Callable[..., "OdysseySource"] = _default_source_builder,
    throttle: object | None = None,
    transport: object | None = None,
    engine: str = DEFAULT_ENGINE,
) -> list[DiscoveryResult | None]:
    """Recover a dead discoverer's unacked message via a separate `XAUTOCLAIM`
    sweep (QUEUE-11, RESEARCH.md § Stream Topology) -- never inside
    `consume_once`'s hot `XREADGROUP '>'` loop, which would re-deliver this
    consumer's own still-pending entries every iteration and permanently
    defeat `XAUTOCLAIM`'s idle-time staleness detection (module docstring,
    RESEARCH.md Common Pitfalls).

    Runs one full cursor pass over the `discoverers` group's pending entries
    idle longer than `min_idle_ms` (`next_start` wraps back to `"0-0"`), then
    returns. For each reclaimed message:

    - If it has been delivered (`XPENDING`'s delivery counter, incremented on
      every `XCLAIM`/`XAUTOCLAIM`) more than `POISON_THRESHOLD` times without
      ever being `XACK`'d, this is the Stream-level poison-pill circuit
      breaker: the job is marked degraded directly (`_mark_degraded`) and the
      message is `XACK`'d to stop reclaiming it -- `None` is recorded for
      that entry.
    - Otherwise, `run_discovery` re-runs the discovery for that message
      (idempotent reseed: `ON CONFLICT (job_id, case_id) DO NOTHING`, D-15 --
      a reclaim never double-seeds) and the message is `XACK`'d.

    Returns one `DiscoveryResult | None` per reclaimed message, in claim
    order -- callers that only care whether anything was reclaimed can just
    check the list's length.
    """
    next_start: str = "0-0"
    results: list[DiscoveryResult | None] = []
    while True:
        next_start, claimed_entries, _deleted_ids = redis_client.xautoclaim(
            name=STREAM,
            groupname=GROUP,
            consumername=CONSUMER_NAME,
            min_idle_time=min_idle_ms,
            start_id=next_start,
            count=10,
        )
        for message_id, fields in claimed_entries:
            job_id_raw = fields.get("job_id")
            try:
                job_id = int(job_id_raw)
            except (TypeError, ValueError):
                # CR-01 (06-REVIEW.md): mirror consume_once's guard -- a
                # reclaimed message with a missing/non-numeric job_id has no
                # valid jobs row to mark degraded. Still XACK below rather
                # than leave this deterministically-bad message pending
                # (it would otherwise be reclaimed again on the same
                # cadence, crash-looping the consumer under restart:
                # unless-stopped).
                logger.warning(
                    "reclaim: job_id field is not salvageable as an int -- "
                    "skipping mark-degraded, still acking",
                    extra={"job_id_raw": job_id_raw, "message_id": message_id},
                )
                redis_client.xack(STREAM, GROUP, message_id)
                results.append(None)
                continue

            pending = redis_client.xpending_range(
                STREAM, GROUP, min=message_id, max=message_id, count=1
            )
            times_delivered = pending[0]["times_delivered"] if pending else 0

            if times_delivered > POISON_THRESHOLD:
                try:
                    _mark_degraded(pool, job_id)
                except psycopg.Error:
                    logger.exception(
                        "reclaim: failed to mark job degraded",
                        extra={"job_id": job_id, "message_id": message_id},
                    )
                else:
                    logger.warning(
                        "discovery message poison-pilled -- marking job degraded, "
                        "no longer reclaiming",
                        extra={
                            "job_id": job_id,
                            "message_id": message_id,
                            "times_delivered": times_delivered,
                        },
                    )
                    # 06-05 gap closure: same explicit finalize as
                    # run_discovery's own zero-items paths, in case this job
                    # never seeded any work_items before being poison-pilled.
                    _maybe_finalize_and_publish(redis_client, pool, job_id, engine)
                redis_client.xack(STREAM, GROUP, message_id)
                results.append(None)
                continue

            try:
                result = run_discovery(
                    redis_client,
                    pool,
                    fields,
                    source_builder=source_builder,
                    throttle=throttle,
                    transport=transport,
                    engine=engine,
                )
            except (OdysseyError, KeyError, ValueError):
                # CR-01 (06-REVIEW.md): mirror consume_once's exact guard --
                # a message reclaimed with job_id present but another
                # required field missing (or a non-PaginationLoopError
                # OdysseyError such as UnmatchedFixtureError) must not
                # propagate out of reclaim_stale_discoveries, since neither
                # run_forever nor main() wrap this call in try/except.
                logger.exception(
                    "reclaim: discovery failed -- marking job degraded, not "
                    "crashing consumer",
                    extra={"job_id": job_id, "message_id": message_id},
                )
                try:
                    _mark_degraded(pool, job_id)
                except psycopg.Error:
                    logger.exception(
                        "reclaim: failed to mark job degraded",
                        extra={"job_id": job_id, "message_id": message_id},
                    )
                else:
                    _maybe_finalize_and_publish(redis_client, pool, job_id, engine)
                result = DiscoveryResult(reported_count=0, collected_count=0)

            redis_client.xack(STREAM, GROUP, message_id)
            results.append(result)

        if next_start == "0-0":
            break
    return results


def run_forever(
    redis_client: "redis.Redis | None",
    pool: "ConnectionPool",
    *,
    source_builder: Callable[..., "OdysseySource"] = _default_source_builder,
    throttle: object | None = None,
    transport: object | None = None,
    block_ms: int = 5000,
    polls_per_reclaim: int = POLLS_PER_RECLAIM,
    max_iterations: int | None = None,
    engine: str = DEFAULT_ENGINE,
) -> int:
    """Poll `consume_once` forever, calling `reclaim_stale_discoveries` every
    `polls_per_reclaim`th iteration -- 05-REVIEW.md CR-02's fix for the
    never-invoked XAUTOCLAIM sweep.

    Extracted out of `main()`'s prior inlined `while True: consume_once(...)`
    loop specifically so this cadence is unit-testable without spinning a
    real forever-loop or needing a real Redis/Postgres (`max_iterations`,
    default `None` = run forever, is a test-only seam; `main()` never passes
    it). CR-02's own caution: `reclaim_stale_discoveries` re-runs discovery,
    so it MUST reuse the exact same `source_builder`/`throttle`/`transport`
    `consume_once` is called with here -- never defaults, which would risk
    the reclaim path hitting the live network in a `--replay` run. Returns
    the total number of `consume_once` polls performed (test seam; `main()`
    ignores the return value since it never sets `max_iterations`).
    """
    poll_count = 0
    while max_iterations is None or poll_count < max_iterations:
        consume_once(
            redis_client,
            pool,
            source_builder=source_builder,
            throttle=throttle,
            transport=transport,
            block_ms=block_ms,
            engine=engine,
        )
        poll_count += 1
        if poll_count % polls_per_reclaim == 0:
            reclaim_stale_discoveries(
                redis_client,
                pool,
                source_builder=source_builder,
                throttle=throttle,
                transport=transport,
                engine=engine,
            )
    return poll_count


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: apply pending migrations, build the pool + Redis
    client + token bucket, ensure the `discoverers` consumer group exists,
    then consume `jobs:discover` messages -- one (`--once`) or forever.

    Runnable as `python -m src.queue.consumer [--once] [--poll-interval 1]
    [--replay]`. This module (`ensure_group`/`extract_case_ids`/
    `run_discovery`/`consume_once`) had no process entry point before Plan
    08 -- Plans 04/06 deliberately built it as separately-callable pieces
    without one ("not its own polling main()/CLI entry point, matching the
    plan's literal task scope", 03-06-SUMMARY.md). Plan 08 adds this CLI
    (03-08-SUMMARY.md, Rule 2): without a way to run the discoverer, a
    dispatched job's `jobs:discover` message is never consumed and
    `work_items` is never seeded, making the docker-kill durability demo
    this plan packages impossible to run at all. `--replay` (default from
    the `REPLAY` env var, `REPLAY_ENV`) mirrors `src/queue/worker.py`'s own
    flag for the same network-free reason (PROJECT.md offline demo);
    `throttle` is wired to a real `RedisTokenBucket` (T-03-03's polite
    per-host ceiling applies to discovery's search/pagination requests too,
    not only the worker pool's detail fetches).
    """
    arg_parser = argparse.ArgumentParser(
        description="Run the discoverer consumer-group loop (QUEUE-01/03)."
    )
    arg_parser.add_argument(
        "--once",
        action="store_true",
        help="Consume a single available message then exit (default: loop forever).",
    )
    arg_parser.add_argument("--poll-interval", type=float, default=1.0, dest="poll_interval")
    arg_parser.add_argument(
        "--replay",
        action="store_true",
        default=_env_flag(REPLAY_ENV),
        help="Ride FixtureReplayTransport over tests/fixtures/happy_path instead of "
        "the live portal (default: the REPLAY env var).",
    )
    args = arg_parser.parse_args(argv)

    dsn = os.environ.get("DATABASE_URL")
    run_migrations(dsn=dsn)

    pool = build_pool(dsn=dsn)
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    redis_client = redis_module.Redis.from_url(redis_url, decode_responses=True)
    bucket = RedisTokenBucket(redis_client, ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)
    transport = FixtureReplayTransport(load_replay_fixtures()) if args.replay else None

    # D-39/D-40, mirrors src/queue/worker.py's own literal: a discovery-
    # triggered finalize (06-05 gap closure, _maybe_finalize_and_publish)
    # writes job_runs.engine too, and a replayed run's zero-item row must be
    # just as honestly labelled as a worker-finalized one.
    engine = "httpx-replay" if args.replay else DEFAULT_ENGINE

    ensure_group(redis_client)
    logger.info(
        "discoverer starting", extra={"once": args.once, "replay": args.replay}
    )
    block_ms = int(args.poll_interval * 1000)
    try:
        if args.once:
            consume_once(
                redis_client,
                pool,
                throttle=bucket,
                transport=transport,
                block_ms=block_ms,
                engine=engine,
            )
        else:
            # CR-02: run_forever wires the periodic reclaim_stale_discoveries
            # sweep in, reusing this SAME bucket/transport -- never defaults
            # (would risk hitting the live network in a --replay run).
            run_forever(
                redis_client,
                pool,
                throttle=bucket,
                transport=transport,
                block_ms=block_ms,
                engine=engine,
            )
    finally:
        pool.close()
        redis_client.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
