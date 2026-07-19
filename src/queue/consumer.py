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

No case-level data (party name, address, DOD, attorney phone) is ever
placed in a Redis key, a Stream message field, or a log line here -- the
Stream carries only job/source/date metadata, and every log call below logs
`job_id`/`case_id`/counts only (V7, threat T-03-04). All SQL is bound via
`%(name)s` placeholders, never f-string-built (threat T-03-05, V5).
"""

from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

import redis as redis_module

from src.common.logging import get_logger
from src.sources.odyssey.factory import build_source
from src.sources.odyssey.pager import PaginationLoopError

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


def run_discovery(
    redis_client: "redis.Redis",
    pool: "ConnectionPool",
    fields: dict[str, str],
    *,
    source_builder: Callable[..., "OdysseySource"] = _default_source_builder,
    throttle: object | None = None,
    transport: object | None = None,
) -> DiscoveryResult:
    """Run one discovery: build a source, collect all pages, seed work_items.

    `fields` is the Stream message's field dict (`job_id`, `source`,
    `date_from`, `date_to`, `overlap_days` -- all strings, as XADD/XREADGROUP
    carry them). `redis_client` is accepted for symmetry with `consume_once`
    and as Plan 06's extension point (a poison-pill delivery-count check
    against the Stream); this function itself does not need it.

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
    signal, not a transient one to reclaim again.
    """
    del redis_client  # not needed by this function; see docstring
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
    return result


def consume_once(
    redis_client: "redis.Redis",
    pool: "ConnectionPool",
    *,
    source_builder: Callable[..., "OdysseySource"] = _default_source_builder,
    throttle: object | None = None,
    transport: object | None = None,
    block_ms: int = 5000,
) -> DiscoveryResult | None:
    """Read one new discovery message via `XREADGROUP streams={STREAM: '>'}`,
    run discovery, and `XACK` it. Returns `None` if nothing was available
    within `block_ms` (the caller's normal poll-loop no-op case).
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
    result = run_discovery(
        redis_client,
        pool,
        fields,
        source_builder=source_builder,
        throttle=throttle,
        transport=transport,
    )
    redis_client.xack(STREAM, GROUP, message_id)
    return result


def reclaim_stale_discoveries(
    redis_client: "redis.Redis",
    pool: "ConnectionPool",
    min_idle_ms: int = 120_000,
    *,
    source_builder: Callable[..., "OdysseySource"] = _default_source_builder,
    throttle: object | None = None,
    transport: object | None = None,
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
            job_id = int(fields["job_id"])
            pending = redis_client.xpending_range(
                STREAM, GROUP, min=message_id, max=message_id, count=1
            )
            times_delivered = pending[0]["times_delivered"] if pending else 0

            if times_delivered > POISON_THRESHOLD:
                _mark_degraded(pool, job_id)
                logger.warning(
                    "discovery message poison-pilled -- marking job degraded, "
                    "no longer reclaiming",
                    extra={
                        "job_id": job_id,
                        "message_id": message_id,
                        "times_delivered": times_delivered,
                    },
                )
                redis_client.xack(STREAM, GROUP, message_id)
                results.append(None)
                continue

            result = run_discovery(
                redis_client,
                pool,
                fields,
                source_builder=source_builder,
                throttle=throttle,
                transport=transport,
            )
            redis_client.xack(STREAM, GROUP, message_id)
            results.append(result)

        if next_start == "0-0":
            break
    return results
