"""Thin Redis-transport seam (API-05/API-08, D-07/D-11/D-18/D-19/D-23) --
the ONLY module that talks Redis on behalf of `src/queue/worker.py` and
`src/queue/reaper.py`'s call sites.

`src/queue/claims.py`/`src/queue/finalize.py` stay Redis-agnostic (RESEARCH.md
Anti-Pattern) -- this module is imported by their *callers*, never by them.

Two guarantees, deliberately different (D-19):

- `publish_progress` is an ephemeral, content-free wakeup (SC#2/D-07): a
  `PUBLISH` of the literal `"1"` to `progress:{job_id}`, carrying no count
  and no job state -- every count is recomputed from Postgres by the SSE
  handler (Plan 07). A dropped `PUBLISH` self-heals via re-snapshot (D-12),
  so a raised redis error here is caught, logged, and never propagated --
  never a reason to crash the worker/reaper loop (T-04-19).
- `xadd_webhook_event` is durable (D-19): an `XADD` to `webhooks:deliver`.
  Unlike `publish_progress`, a genuine `XADD` failure is NOT swallowed here
  -- the caller (worker.py's finalize call site) decides how to log/handle
  it, since losing a completion event silently is a worse failure mode than
  losing a progress tick.

`build_webhook_payload` is the D-23 payload builder: `count_by_status()`
(the same function every SSE snapshot and `GET /jobs/{id}` reads, so the
webhook agrees with both by construction) plus one bound-parameter
`job_runs` read for `engine`/`duration`/`reported_count`/`degraded`. The
payload is unsigned in v1 (HMAC is v2, DEL-01).

`build_drift_alert_payload` is Phase 11's D-09/D-10 sibling payload
builder, living here rather than in `tools/` (11-CONTEXT.md D-09) because
`tests/test_n8n_workflow_json.py::test_every_referenced_field_is_a_real_producer_field`
string-searches THIS module's source text for every field name the n8n
canvas is allowed to reference -- a second payload family in a second
module would be invisible to that gate. The two payload families share
this file but not a field name: `build_webhook_payload`'s completion shape
deliberately does NOT gain an `event` field (D-12), so the n8n gate can
switch on `event`'s presence alone to route drift down a new branch while
every existing completion-event expression keeps resolving unchanged.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import redis

from src.common.logging import get_logger
from src.queue.finalize import count_by_status
from src.sources.odyssey import contract

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

logger = get_logger(__name__)

_JOB_RUN_LOOKUP_SQL = """
SELECT engine, duration_seconds, reported_count, degraded
FROM job_runs
WHERE job_id = %(job_id)s
"""


def publish_progress(redis_client, job_id: int) -> None:
    """Fire-and-forget content-free wakeup nudge (SC#2 -- no count travels
    through Redis). A raised redis error is caught, logged, and swallowed
    -- the SSE handler self-heals on its next (re)connect snapshot (D-12),
    so a dropped nudge is never a correctness bug, only a slightly stale UI.
    """
    try:
        redis_client.publish(f"progress:{job_id}", "1")
    except redis.RedisError as exc:
        logger.warning(
            "progress nudge publish failed -- SSE self-heals via re-snapshot (D-12)",
            extra={"job_id": job_id, "error_code": type(exc).__name__},
        )


def xadd_webhook_event(redis_client, payload: dict) -> None:
    """Durable completion event (D-19) -- an `XADD` to `webhooks:deliver`.

    All values are stringified (`redis-py` Stream fields are flat
    `str -> str`). Deliberately does NOT swallow its own error the same way
    `publish_progress` does -- a lost completion event is worse than a lost
    progress tick; the caller (worker.py's finalize call site) decides how
    to log/handle a genuine `XADD` failure without crashing the worker loop.
    """
    redis_client.xadd("webhooks:deliver", {k: str(v) for k, v in payload.items()})


def build_webhook_payload(pool: "ConnectionPool", job_id: int) -> dict:
    """The D-23 completion-event shape: `count_by_status()` (the same
    counts every SSE snapshot and `GET /jobs/{id}` read) plus one bound
    `job_runs` read for the run summary. Payload is unsigned in v1 (DEL-01).
    """
    counts = count_by_status(pool, job_id)
    with pool.connection() as conn:
        row = conn.execute(_JOB_RUN_LOOKUP_SQL, {"job_id": job_id}).fetchone()
    engine, duration_seconds, reported_count, degraded = row
    return {
        "job_id": job_id,
        "status": "degraded" if degraded else "completed",
        "counts": counts,
        "reported_vs_collected": {"reported": reported_count, "collected": counts["done"]},
        "engine": engine,
        "duration": duration_seconds,
    }


# D-04 (11-VERIFICATION.md finding (c)): the CaseID seam at this payload's
# boundary is unguarded -- today's two callers happen to validate upstream
# (numeric CaseIDs from `tools/canary_pins.py`'s own `^\d+$` check, or the
# offline `--detail-fixture` path's filename stem), but that is a property
# of today's callers, not of the seam. `_CASE_ID_PATTERN` makes it a
# property of the seam itself: the accepted set is exactly the union of
# those two legitimate shapes (numeric CaseIDs, and a filename-stem-shaped
# identifier) and nothing else. Every character class this rejects --
# whitespace, commas, periods, angle brackets, quotes, slashes -- is a
# character class a party name, an address, a case caption, or an HTML
# excerpt would carry, which is the whole point: none of those may ever
# leave the repo boundary over the wire.
_CASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")

# The sentinel deliberately satisfies `_CASE_ID_PATTERN` itself, so the
# guard is idempotent (replacing an already-replaced value is a no-op).
# It contains no angle brackets or other markup metacharacters, so it
# stays inert if a downstream consumer (the n8n Set node, 11-10) ever
# renders it into markup.
_MALFORMED_CASE_ID = "malformed-case-id"


def _safe_case_id(case_id: str) -> str:
    """Returns `case_id` unchanged when it matches `_CASE_ID_PATTERN`,
    otherwise returns `_MALFORMED_CASE_ID`. Pure -- no logging, no I/O.
    """
    if _CASE_ID_PATTERN.match(case_id):
        return case_id
    return _MALFORMED_CASE_ID


def build_drift_alert_payload(verdict: dict) -> dict:
    """The D-09/D-10 drift-alert payload: a flat dict of exactly eight keys
    -- `event`, `run_at`, `exit_code`, `failed_checks`, `absent_fields`,
    `affected_count`, `pinned_count`, `affected_case_ids` -- built purely
    from a `tools/parse_drift_canary.py::decide_verdict` result. Opens no
    connection, reads no environment variable, queries nothing: a pure
    function of `verdict`.

    `event` is the literal `"drift"` -- D-09's discriminator, the value the
    n8n gate (11-10) switches on. `build_webhook_payload` above
    deliberately does NOT gain this field: the gate routes anything that is
    not the drift literal down the existing completion branch unchanged
    (D-12).

    Content rule (D-10), enforced by this shape alone, not by a filter: the
    payload carries only counts, durations-free structural facts, field
    names and CaseIDs. No HTML excerpt, no parsed field value, no party
    name, address, case caption, or attorney phone number ever enters this
    dict -- an excerpt from a real case page is precisely where that PII
    would leak (D-10's explicitly rejected alternative), and this payload
    leaves the repo boundary over the wire once XADDed.

    Wire-shape decision (resolves 11-RESEARCH.md Pitfall 6): `xadd_webhook_event`
    coerces every value with `str()` because Redis Streams are flat
    `str -> str`. A bare Python list would therefore arrive on the wire as
    a Python repr (single-quoted, not valid JSON) -- readable by a human
    skimming a log line, unparseable by anything else. `failed_checks`,
    `absent_fields`, and `affected_case_ids` are therefore each encoded with
    `json.dumps` before they enter this dict, so every one of them is a
    JSON array string that round-trips through `json.loads` on the far side
    of the same `str()` coercion `xadd_webhook_event` applies. Chosen over
    comma-joining a field/CaseID list: a JSON array is unambiguous about
    emptiness and about a single-element list, where a joined string is not,
    and it lets the verification recipe (11-10/D-15) state one parsing rule
    for all three list-shaped fields instead of three.

    `failed_checks` is `verdict["search_form"]["failed_fields"]`, and
    `absent_fields` is the key set of
    `verdict["pinned_details"]["absent_by_field"]` -- both already produced
    in, respectively, `contract.SEARCH_FORM_REQUIRED_FIELDS` and
    `contract.CRM_LOAD_BEARING_FIELDS` order by `check_search_form`/
    `check_pinned_details`, and re-filtered against those same two contract
    tuples here so the emitted order is a property of this function, not an
    assumption borrowed from an upstream caller. `affected_case_ids` is the
    union, in that same absent-fields order (with any `anchor_absent`
    CaseIDs listed first), of every CaseID implicated by either signal --
    never re-sorted, and `affected_count` (its length) can never exceed
    `pinned_count` (`verdict["pinned_details"]["pinned"]`), since every
    implicated CaseID is drawn from the checked subset of the pinned set.
    """
    search_result = verdict.get("search_form") or {}
    details_result = verdict.get("pinned_details") or {}

    reported_failed_fields = set(search_result.get("failed_fields") or [])
    failed_checks = [
        name for name in contract.SEARCH_FORM_REQUIRED_FIELDS if name in reported_failed_fields
    ]

    absent_by_field = details_result.get("absent_by_field") or {}
    absent_fields = [name for name in contract.CRM_LOAD_BEARING_FIELDS if name in absent_by_field]

    # Dedupe is keyed on the RAW value, not the guarded one -- deliberate
    # (D-04): two distinct malformed ids must emit two sentinels rather than
    # collapsing into one, so `affected_count` keeps telling the truth about
    # how many cases were implicated even when their identifiers are
    # suppressed. Dropping instead of replacing would silently shrink the
    # count and hide a real drift signal.
    affected_case_ids: list[str] = []
    seen: set[str] = set()
    replaced_count = 0
    for case_id in details_result.get("anchor_absent") or []:
        if case_id not in seen:
            seen.add(case_id)
            safe_case_id = _safe_case_id(case_id)
            if safe_case_id != case_id:
                replaced_count += 1
            affected_case_ids.append(safe_case_id)
    for field_name in absent_fields:
        for case_id in absent_by_field.get(field_name, []):
            if case_id not in seen:
                seen.add(case_id)
                safe_case_id = _safe_case_id(case_id)
                if safe_case_id != case_id:
                    replaced_count += 1
                affected_case_ids.append(safe_case_id)

    if replaced_count:
        # Only the count travels into the log -- never the rejected value,
        # a metric label, or a hash of it. Logging the rejected value would
        # move the exact PII risk this guard exists to close from the
        # payload to the log, a lateral move, not a mitigation (D-04).
        logger.warning(
            "drift payload replaced malformed CaseID(s) before publication",
            extra={"replaced_count": replaced_count},
        )

    return {
        "event": "drift",
        "run_at": verdict.get("run_at", ""),
        "exit_code": verdict.get("exit_code"),
        "failed_checks": json.dumps(failed_checks),
        "absent_fields": json.dumps(absent_fields),
        "affected_count": len(affected_case_ids),
        "pinned_count": details_result.get("pinned", 0),
        "affected_case_ids": json.dumps(affected_case_ids),
    }
