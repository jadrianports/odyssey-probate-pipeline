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
rather than one inlined loop -- Plan 06 extends `consume_once`'s call site
with a periodic `XAUTOCLAIM` recovery sweep and reconciliation without
needing to restructure this module.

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

if TYPE_CHECKING:
    import redis
    from psycopg_pool import ConnectionPool

    from src.sources.odyssey.protocol import OdysseySource

logger = get_logger(__name__)

STREAM = "jobs:discover"
GROUP = "discoverers"

CONSUMER_NAME = f"worker-{socket.gethostname()}-{os.getpid()}"

# The portal's own CaseID=(\d+) link pattern (src/bench/caseids.py's
# docstring), as it appears in a search-result row's anchor href -- there is
# no Phase 1 search-row extractor to reuse, so this is this plan's own.
_CASE_ID_LINK_RE = re.compile(r"CaseID=(\d+)")

_SEED_SQL = """
INSERT INTO work_items (job_id, case_id)
VALUES (%(job_id)s, %(case_id)s)
ON CONFLICT (job_id, case_id) DO NOTHING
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
    """
    del redis_client  # not needed by this function; see docstring
    job_id = int(fields["job_id"])
    source = source_builder(throttle=throttle, transport=transport)
    pages = source.collect_all_pages(fields["date_from"], fields["date_to"])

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

    logger.info(
        "discovery seeded work_items",
        extra={
            "job_id": job_id,
            "reported_count": reported_count,
            "collected_count": collected_count,
        },
    )
    return DiscoveryResult(reported_count=reported_count, collected_count=collected_count)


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
