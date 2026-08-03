"""The aggregate-only PII boundary for the Phase 12 evidence report (D-01, D-03, D-04).

D-01 replaced Phase 12's original PII rule -- "never read `cases`/`parties`"
-- with a value rule: this module MAY run aggregate-only queries against
those two tables (`COUNT`, boolean presence, a scalar ratio numerator or
denominator) but MUST NEVER project a row value. `job_runs`/`work_items`
alone cannot produce two of the run report's headline figures (probate
count, MCAD enrichment hit-rate) -- there is no enrichment counter anywhere
in the schema, and `work_items.case_id` is a numeric CaseID, not a `-P` case
number -- so the boundary has to live at the value level, not the table-name
level.

This module inherits four disciplines from `src/bench/report.py` and adds a
fifth of its own:

1. **No number in the rendered output exists as a literal in this source.**
   Every figure a consumer of `EvidenceResult` renders comes from a real
   aggregate query result, never a hand-typed constant.
2. **One formatting choke point for anything that can be unmeasured.**
   (12-03's rendering layer owns this choke point; this module's own job is
   to produce the right `Ratio` / `NotMeasured` values for it to format --
   see `_ratio_or_not_measured` / `_recorded_or_never_measured` below.)
3. **Fixed field order, never re-sorted.** The five completeness ratios
   always iterate in `src.sources.odyssey.contract.CRM_LOAD_BEARING_FIELDS`
   order -- the same order `migrations/0009` and `src/api/health.py` already
   use, so the recomputed and recorded figures stay positionally comparable.
4. **Three-state unmeasured semantics, never collapsed to two** (Phase 11
   D-21): "never measured" (the recorded `job_runs` completeness column is
   NULL, pre-migration or not-yet-finalized), "nothing to measure" (a
   denominator of zero -- a real, if surprising, measurement), and "measured
   as absent" (a numerator of zero over a non-zero denominator -- this is
   NOT a `NotMeasured`, it is a real `Ratio(0, D)`).
5. **D-03 -- the aggregate-only rule, enforced two ways, not one.**
   `run_scalar_aggregate` is the ONE function through which every
   `cases`/`parties` read in this module passes; it raises `AggregateShapeError`
   unless the query returns exactly one row and one column. A static gate
   alone is defeated by an f-string that assembles equivalent SQL a
   different way, so `tests/test_evidence_aggregate_only.py` ALSO walks this
   module's AST and asserts no other `.execute(` call site touches
   `cases`/`parties` -- both halves are required, and both are proven real
   by break-and-revert (see that test file, and 12-02-SUMMARY.md's recorded
   transcripts).

**Do NOT import `_COMPLETENESS_SQL` or any SQL constant from
`src/queue/finalize.py`.** This module re-derives the identical shape as a
documented, cross-referenced sibling -- exactly the reason
`tools/canary_pins.py`'s own docstring gives for not importing
`src/bench/caseids.py`: coupling this module's health to a constant serving
a different subsystem's purpose is the failure mode both modules exist to
avoid.

**This module is read-only.** It issues no `UPDATE`, `INSERT`, `DELETE`,
`ALTER`, `DROP`, or `TRUNCATE` against any table -- the recorded `job_runs`
completeness columns are read for comparison (three-state semantics above)
but never backfilled or mutated (D-04).

**Dependencies as parameters.** Every function here takes its connection (or
pool) as a parameter; this module constructs no pool, reads no environment
variable, and opens no file -- mirroring `tools/live_preflight.py`'s own
discipline, which is what makes D-17's seeded-Postgres test (12-03) possible
with zero monkeypatching.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Union

from src.bench.runner import NotMeasured
from src.sources.odyssey.contract import CRM_LOAD_BEARING_FIELDS

if TYPE_CHECKING:
    from psycopg import Connection

__all__ = [
    "AggregateShapeError",
    "JOB_RUNS_WORK_ITEMS_QUERY_FUNCTIONS",
    "run_scalar_aggregate",
    "Ratio",
    "JobBreakdown",
    "EvidenceResult",
    "build_evidence_result",
]

Measured = Union[float, NotMeasured]
RatioOrNotMeasured = Union["Ratio", NotMeasured]


class AggregateShapeError(Exception):
    """Raised when a query routed through `run_scalar_aggregate` does not
    return exactly one row and one column.

    This is the runtime backstop D-03 requires in addition to (never instead
    of) the AST call-site gate: a static gate over this module's source
    cannot see through a dynamically-assembled SQL string that reaches the
    same tables a different way, so the actual guarantee -- "no row value
    ever reaches the report" -- has to be enforced at the point the database
    result is inspected, not only at the point the source code is read.
    """


# ---------------------------------------------------------------------------
# D-03 -- the allowlist of functions permitted to call `.execute(` outside
# `run_scalar_aggregate`, because they query only `job_runs`/`work_items`
# (no PII-bearing table). This is a plain tuple of function-name strings --
# both this module and `tests/test_evidence_aggregate_only.py`'s AST gate
# read the SAME constant, so the module and the gate cannot disagree about
# which names are sanctioned.
# ---------------------------------------------------------------------------

JOB_RUNS_WORK_ITEMS_QUERY_FUNCTIONS: tuple[str, ...] = (
    "_fetch_scoped_done_work_item_count",
    "_fetch_job_run_metadata",
    "_fetch_work_item_breakdown",
    "_fetch_recorded_completeness",
)


def run_scalar_aggregate(conn: "Connection", sql: str, params: dict) -> object:
    """The ONE sanctioned way for this module to read `cases`/`parties`.

    Executes `sql` with bound `params`, fetches every row, and returns the
    single scalar unwrapped (not a tuple, not a list) -- but only if the
    result is exactly one row of exactly one column. Any other shape raises
    `AggregateShapeError` naming the observed row/column count; the message
    never interpolates a fetched value, only the shape.

    Takes the connection as a parameter -- never constructs a pool or
    connection inside this module (dependencies as parameters).
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    if len(rows) != 1:
        raise AggregateShapeError(
            f"expected exactly one row from a scalar aggregate query, got "
            f"{len(rows)} rows -- this query is not a scalar aggregate"
        )
    if len(rows[0]) != 1:
        raise AggregateShapeError(
            f"expected exactly one column from a scalar aggregate query, got "
            f"{len(rows[0])} columns -- this query is not a scalar aggregate"
        )
    return rows[0][0]


# ---------------------------------------------------------------------------
# The nine scalar aggregate SQL constants (D-02, D-03, D-04). Every one
# scopes to the D-13 job-ID selection via a bound `= ANY(%(job_ids)s)` array
# parameter -- never a single-job `%(job_id)s` port (which would silently
# report only one of the harvest's two jobs) and never a string-built
# `IN (...)` list. Each is written out in full rather than composed from a
# shared fragment, so this exact literal text is what a reviewer (or a grep)
# sees -- mirroring `tools/canary_pins.py`'s "re-derive, don't import" choice
# for `src/queue/finalize.py`'s analogous `_COMPLETENESS_SQL`.
# ---------------------------------------------------------------------------

# 1. Probate count -- [ASSUMED] the `-P$` suffix denotes a probate case;
# settled by 12-01's counted distribution against the real harvest (exactly
# 147/212 matched, landing precisely on the 65-non-decedent cross-check
# ballpark) -- see .planning/phases/12-evidence-tangible-committed/12-01-SUMMARY.md.
# `work_items.case_id` is a numeric CaseID (migrations/0006), never a `-P`
# case number -- probate count can only come from `cases.case_number`.
_PROBATE_COUNT_SQL = """
WITH scoped_cases AS (
    SELECT DISTINCT c.case_number
    FROM work_items wi
    JOIN cases c ON c.case_id = wi.case_id
    WHERE wi.job_id = ANY(%(job_ids)s) AND wi.status = 'done'
)
SELECT COUNT(*) FROM scoped_cases WHERE case_number ~ '-P$'
"""

# 2. Enrichment denominator (D-02) -- scoped cases whose decedent party (the
# LAST party matching decedent|deceased in party_ordinal order -- mirrors
# src.queue.worker._find_decedent / _DECEDENT_ROLE_RE, and
# migrations/0004_create_crm_export_mv.sql's own role_slots
# DISTINCT ON ... ORDER BY party_ordinal DESC pivot) has
# address IS NULL AND is_confidential = false -- exactly
# src.sources.mcad.enricher.needs_enrichment's own eligibility test.
_ENRICHMENT_DENOMINATOR_SQL = """
WITH scoped_cases AS (
    SELECT DISTINCT c.case_number
    FROM work_items wi
    JOIN cases c ON c.case_id = wi.case_id
    WHERE wi.job_id = ANY(%(job_ids)s) AND wi.status = 'done'
),
decedents AS (
    SELECT DISTINCT ON (p.case_number)
        p.case_number, p.address, p.is_confidential
    FROM parties p
    JOIN scoped_cases sc ON sc.case_number = p.case_number
    WHERE p.role ~* 'decedent|deceased'
    ORDER BY p.case_number, p.party_ordinal DESC
)
SELECT COUNT(*) FROM decedents WHERE address IS NULL AND is_confidential = false
"""

# 3. Enrichment numerator (D-02) -- of the eligible-decedent denominator
# above, how many scoped cases now carry a non-empty `prop_street` --
# written only by src.queue.worker._apply_mcad_enrichment on a successful
# MCAD lookup (never on a failed call or a genuine no-match, which are
# indistinguishable post-hoc from the database -- the report must disclose
# this).
_ENRICHMENT_NUMERATOR_SQL = """
WITH scoped_cases AS (
    SELECT DISTINCT c.case_number, c.prop_street
    FROM work_items wi
    JOIN cases c ON c.case_id = wi.case_id
    WHERE wi.job_id = ANY(%(job_ids)s) AND wi.status = 'done'
),
decedents AS (
    SELECT DISTINCT ON (p.case_number)
        p.case_number, p.address, p.is_confidential
    FROM parties p
    JOIN scoped_cases sc ON sc.case_number = p.case_number
    WHERE p.role ~* 'decedent|deceased'
    ORDER BY p.case_number, p.party_ordinal DESC
)
SELECT COUNT(*)
FROM decedents d
JOIN scoped_cases sc ON sc.case_number = d.case_number
WHERE d.address IS NULL AND d.is_confidential = false
  AND sc.prop_street IS NOT NULL AND sc.prop_street <> ''
"""

# 4. Completeness denominator (D-04) -- mirrors
# src.queue.finalize._COMPLETENESS_SQL's `job_cases` CTE (cross-referenced,
# NOT imported -- see module docstring), scoped to the D-13 multi-job
# selection via ANY(%(job_ids)s) rather than finalize.py's single `job_id`.
# The INNER JOIN to `cases` (never LEFT JOIN) is what excludes a `done`
# work item with no matching `cases` row from both numerator and
# denominator.
_COMPLETENESS_DENOMINATOR_SQL = """
WITH scoped_cases AS (
    SELECT DISTINCT c.case_number
    FROM work_items wi
    JOIN cases c ON c.case_id = wi.case_id
    WHERE wi.job_id = ANY(%(job_ids)s) AND wi.status = 'done'
)
SELECT COUNT(*) FROM scoped_cases
"""

# 5-9. The five completeness numerators, one per member of
# CRM_LOAD_BEARING_FIELDS, in that exact tuple order (case_number,
# filing_date, name, role, address). Party-level fields (name/role/address)
# use the any-party rule via COALESCE(bool_or(...), false) -- a field counts
# as present if ANY parsed party carries it, not just the first (10-06's
# fix, mirrored from finalize.py's `party_presence` CTE) -- and
# `address IS NOT NULL` (never `<> ''`) so the confidential-address literal
# counts as present, matching every other presence check in this codebase.

_COMPLETENESS_NUMERATOR_CASE_NUMBER_SQL = """
WITH scoped_cases AS (
    SELECT DISTINCT c.case_number
    FROM work_items wi
    JOIN cases c ON c.case_id = wi.case_id
    WHERE wi.job_id = ANY(%(job_ids)s) AND wi.status = 'done'
)
SELECT COUNT(*) FROM scoped_cases WHERE case_number <> ''
"""

_COMPLETENESS_NUMERATOR_FILING_DATE_SQL = """
WITH scoped_cases AS (
    SELECT DISTINCT c.case_number, c.filing_date
    FROM work_items wi
    JOIN cases c ON c.case_id = wi.case_id
    WHERE wi.job_id = ANY(%(job_ids)s) AND wi.status = 'done'
)
SELECT COUNT(*) FROM scoped_cases
WHERE filing_date IS NOT NULL AND filing_date <> ''
"""

_COMPLETENESS_NUMERATOR_NAME_SQL = """
WITH scoped_cases AS (
    SELECT DISTINCT c.case_number
    FROM work_items wi
    JOIN cases c ON c.case_id = wi.case_id
    WHERE wi.job_id = ANY(%(job_ids)s) AND wi.status = 'done'
),
party_presence AS (
    SELECT sc.case_number,
        COALESCE(bool_or(p.name <> ''), false) AS has_name
    FROM scoped_cases sc
    LEFT JOIN parties p ON p.case_number = sc.case_number
    GROUP BY sc.case_number
)
SELECT COUNT(*) FROM party_presence WHERE has_name
"""

_COMPLETENESS_NUMERATOR_ROLE_SQL = """
WITH scoped_cases AS (
    SELECT DISTINCT c.case_number
    FROM work_items wi
    JOIN cases c ON c.case_id = wi.case_id
    WHERE wi.job_id = ANY(%(job_ids)s) AND wi.status = 'done'
),
party_presence AS (
    SELECT sc.case_number,
        COALESCE(bool_or(p.role <> ''), false) AS has_role
    FROM scoped_cases sc
    LEFT JOIN parties p ON p.case_number = sc.case_number
    GROUP BY sc.case_number
)
SELECT COUNT(*) FROM party_presence WHERE has_role
"""

_COMPLETENESS_NUMERATOR_ADDRESS_SQL = """
WITH scoped_cases AS (
    SELECT DISTINCT c.case_number
    FROM work_items wi
    JOIN cases c ON c.case_id = wi.case_id
    WHERE wi.job_id = ANY(%(job_ids)s) AND wi.status = 'done'
),
party_presence AS (
    SELECT sc.case_number,
        COALESCE(bool_or(p.address IS NOT NULL), false) AS has_address
    FROM scoped_cases sc
    LEFT JOIN parties p ON p.case_number = sc.case_number
    GROUP BY sc.case_number
)
SELECT COUNT(*) FROM party_presence WHERE has_address
"""

# Fixed-order lookup, compared in tests against the imported
# CRM_LOAD_BEARING_FIELDS tuple rather than a hand-typed list -- this dict's
# own literal insertion order below IS the contract order.
_COMPLETENESS_NUMERATOR_SQL_BY_FIELD: dict[str, str] = {
    "case_number": _COMPLETENESS_NUMERATOR_CASE_NUMBER_SQL,
    "filing_date": _COMPLETENESS_NUMERATOR_FILING_DATE_SQL,
    "name": _COMPLETENESS_NUMERATOR_NAME_SQL,
    "role": _COMPLETENESS_NUMERATOR_ROLE_SQL,
    "address": _COMPLETENESS_NUMERATOR_ADDRESS_SQL,
}


# ---------------------------------------------------------------------------
# job_runs / work_items reads -- D-01 restricts only `cases`/`parties`, so
# these do NOT route through `run_scalar_aggregate`. Every one of these
# function names is listed in `JOB_RUNS_WORK_ITEMS_QUERY_FUNCTIONS` so the
# AST gate stays satisfied.
# ---------------------------------------------------------------------------

_SCOPED_DONE_WORK_ITEM_COUNT_SQL = """
SELECT COUNT(*) FROM work_items
WHERE job_id = ANY(%(job_ids)s) AND status = 'done'
"""

_JOB_RUN_METADATA_SQL = """
SELECT job_id, engine, started_at, finished_at, duration_seconds
FROM job_runs
WHERE job_id = ANY(%(job_ids)s)
ORDER BY job_id
"""

_WORK_ITEM_BREAKDOWN_SQL = """
SELECT job_id,
    COUNT(*) FILTER (WHERE status = 'done')   AS done,
    COUNT(*) FILTER (WHERE status = 'failed') AS failed,
    COUNT(*) FILTER (WHERE retry_count > 0)   AS retried,
    COUNT(*) FILTER (WHERE requeue_count > 0) AS requeued
FROM work_items
WHERE job_id = ANY(%(job_ids)s)
GROUP BY job_id
ORDER BY job_id
"""

# D-04 -- the recorded (possibly NULL, pre-migration-0009) completeness
# snapshot, read for comparison only. Never backfilled, never mutated.
_RECORDED_COMPLETENESS_SQL = """
SELECT job_id, completeness_cases, completeness_case_number,
    completeness_filing_date, completeness_name, completeness_role,
    completeness_address
FROM job_runs
WHERE job_id = ANY(%(job_ids)s)
ORDER BY job_id
"""


def _fetch_scoped_done_work_item_count(conn: "Connection", job_ids: list[int]) -> int:
    """job_runs/work_items-only (no cases/parties) -- outside the choke
    point per the allowlist. Used to distinguish "job IDs matched nothing"
    from "job IDs matched real work but zero eligible cases" when a
    downstream denominator reads zero."""
    with conn.cursor() as cur:
        cur.execute(_SCOPED_DONE_WORK_ITEM_COUNT_SQL, {"job_ids": job_ids})
        (count,) = cur.fetchone()
    return count


def _fetch_job_run_metadata(conn: "Connection", job_ids: list[int]) -> list[tuple]:
    """job_runs-only -- outside the choke point per the allowlist."""
    with conn.cursor() as cur:
        cur.execute(_JOB_RUN_METADATA_SQL, {"job_ids": job_ids})
        return cur.fetchall()


def _fetch_work_item_breakdown(conn: "Connection", job_ids: list[int]) -> list[tuple]:
    """work_items-only -- outside the choke point per the allowlist."""
    with conn.cursor() as cur:
        cur.execute(_WORK_ITEM_BREAKDOWN_SQL, {"job_ids": job_ids})
        return cur.fetchall()


def _fetch_recorded_completeness(conn: "Connection", job_ids: list[int]) -> list[tuple]:
    """job_runs-only -- outside the choke point per the allowlist. Reads the
    recorded (possibly NULL) completeness snapshot for the three-state
    comparison D-04 requires; never writes."""
    with conn.cursor() as cur:
        cur.execute(_RECORDED_COMPLETENESS_SQL, {"job_ids": job_ids})
        return cur.fetchall()


# ---------------------------------------------------------------------------
# Ratio / three-state unmeasured semantics (Phase 11 D-21, D-04)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Ratio:
    """An unrounded numerator/denominator pair.

    Never a pre-rounded float -- rounding is a rendering concern owned by
    12-03's single formatting choke point, so the JSON artifact stays
    re-derivable from its own two integers.
    """

    numerator: int
    denominator: int


def _ratio_or_not_measured(numerator: int, denominator: int, scoped_work_item_count: int) -> RatioOrNotMeasured:
    """A real `Ratio(numerator, denominator)` when `denominator > 0`
    (including `Ratio(0, D)` -- a numerator of zero over a non-zero
    denominator is a real measurement, "measured as absent", never a
    `NotMeasured`).

    A zero denominator yields an explicit `NotMeasured` naming ONE of two
    distinguishable reasons (never a bare `0` or a `ZeroDivisionError`):
    `scoped_work_item_count == 0` means the selected job IDs matched no
    `done` work items at all; a non-zero `scoped_work_item_count` alongside
    a zero case-level denominator means the selection genuinely produced
    zero eligible cases despite real, terminal work existing.
    """
    if denominator > 0:
        return Ratio(numerator=numerator, denominator=denominator)
    if scoped_work_item_count == 0:
        return NotMeasured(
            "nothing to measure: no done work items matched the selected job IDs"
        )
    return NotMeasured(
        "nothing to measure: 0 eligible cases among the selected jobs' done work items"
    )


def _recorded_or_never_measured(value: object) -> Measured:
    """The recorded `job_runs` completeness column, read for comparison only
    (D-04). `NULL` (pre-migration-0009, or not yet finalized) yields an
    explicit `NotMeasured` reading "never measured" -- deliberately worded
    differently than `_ratio_or_not_measured`'s "nothing to measure", so the
    two distinct Phase-11-D-21 states are never conflated in the rendered
    report."""
    if value is None:
        return NotMeasured(
            "never measured: the recorded job_runs completeness column is NULL "
            "(pre-migration-0009, or the job has not yet finalized)"
        )
    return float(value)


# ---------------------------------------------------------------------------
# EvidenceResult -- the shape 12-03 renders.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JobBreakdown:
    """One selected job's leg of the evidence report (D-14): the two-job
    harvest split is Phase 10's D-12 session-authorization finding, not a
    scheduling accident, so it is carried per-job rather than collapsed."""

    job_id: int
    engine: str | None
    started_at: object
    finished_at: object
    duration_seconds: float | None
    done: int
    failed: int
    retried: int
    requeued: int


@dataclass(frozen=True)
class EvidenceResult:
    """A full evidence-report run: metadata, per-job breakdowns, and the
    aggregate figures -- modeled on `src.bench.runner.BenchResult`'s own
    metadata/per-leg split.

    `job_ids` is the D-13 explicit selection (never a heuristic).
    `harvest_commit` (the code that produced the data) and `report_commit`
    (HEAD at generation) are two distinct hashes (D-15) -- this module
    accepts both as parameters and derives neither.
    """

    run_date: str
    job_ids: tuple[int, ...]
    harvest_commit: str
    report_commit: str
    job_breakdowns: tuple[JobBreakdown, ...]
    probate_count: int
    total_cases: int
    enrichment_hit_rate: RatioOrNotMeasured
    completeness_cases: int
    completeness_ratios: dict[str, RatioOrNotMeasured]
    recorded_completeness: dict[int, dict[str, Measured]]


def _utc_now_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_evidence_result(
    conn: "Connection",
    job_ids: Sequence[int],
    *,
    harvest_commit: str,
    report_commit: str,
    run_date: str | None = None,
) -> EvidenceResult:
    """Build the full `EvidenceResult` for `job_ids` (D-13's explicit
    selection) over an already-built connection.

    Dependencies as parameters -- this function constructs no pool, reads no
    environment variable, and opens no file. Every `cases`/`parties` read
    routes through `run_scalar_aggregate`; every `job_runs`/`work_items`
    read routes through one of the four `JOB_RUNS_WORK_ITEMS_QUERY_FUNCTIONS`.
    """
    if not job_ids:
        raise ValueError("job_ids must be a non-empty sequence of job IDs (D-13)")

    ids = list(job_ids)
    params = {"job_ids": ids}

    scoped_done_count = _fetch_scoped_done_work_item_count(conn, ids)

    probate_count = run_scalar_aggregate(conn, _PROBATE_COUNT_SQL, params)
    total_cases = run_scalar_aggregate(conn, _COMPLETENESS_DENOMINATOR_SQL, params)

    enrichment_denominator = run_scalar_aggregate(conn, _ENRICHMENT_DENOMINATOR_SQL, params)
    enrichment_numerator = run_scalar_aggregate(conn, _ENRICHMENT_NUMERATOR_SQL, params)
    enrichment_hit_rate = _ratio_or_not_measured(
        enrichment_numerator, enrichment_denominator, scoped_done_count
    )

    completeness_cases = total_cases
    completeness_ratios: dict[str, RatioOrNotMeasured] = {}
    for field_name in CRM_LOAD_BEARING_FIELDS:
        numerator_sql = _COMPLETENESS_NUMERATOR_SQL_BY_FIELD[field_name]
        numerator = run_scalar_aggregate(conn, numerator_sql, params)
        completeness_ratios[field_name] = _ratio_or_not_measured(
            numerator, completeness_cases, scoped_done_count
        )

    job_metadata_rows = _fetch_job_run_metadata(conn, ids)
    work_item_rows = _fetch_work_item_breakdown(conn, ids)
    recorded_rows = _fetch_recorded_completeness(conn, ids)

    work_item_by_job = {row[0]: row for row in work_item_rows}

    job_breakdowns = []
    for row in job_metadata_rows:
        job_id, engine, started_at, finished_at, duration_seconds = row
        _, done, failed, retried, requeued = work_item_by_job.get(job_id, (job_id, 0, 0, 0, 0))
        job_breakdowns.append(
            JobBreakdown(
                job_id=job_id,
                engine=engine,
                started_at=started_at,
                finished_at=finished_at,
                duration_seconds=(float(duration_seconds) if duration_seconds is not None else None),
                done=done,
                failed=failed,
                retried=retried,
                requeued=requeued,
            )
        )

    recorded_completeness: dict[int, dict[str, Measured]] = {}
    for row in recorded_rows:
        (
            job_id,
            recorded_cases,
            recorded_case_number,
            recorded_filing_date,
            recorded_name,
            recorded_role,
            recorded_address,
        ) = row
        recorded_completeness[job_id] = {
            "completeness_cases": recorded_cases,
            "case_number": _recorded_or_never_measured(recorded_case_number),
            "filing_date": _recorded_or_never_measured(recorded_filing_date),
            "name": _recorded_or_never_measured(recorded_name),
            "role": _recorded_or_never_measured(recorded_role),
            "address": _recorded_or_never_measured(recorded_address),
        }

    return EvidenceResult(
        run_date=run_date or _utc_now_compact(),
        job_ids=tuple(ids),
        harvest_commit=harvest_commit,
        report_commit=report_commit,
        job_breakdowns=tuple(job_breakdowns),
        probate_count=probate_count,
        total_cases=total_cases,
        enrichment_hit_rate=enrichment_hit_rate,
        completeness_cases=completeness_cases,
        completeness_ratios=completeness_ratios,
        recorded_completeness=recorded_completeness,
    )
