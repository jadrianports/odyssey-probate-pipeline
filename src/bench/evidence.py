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
   `_fmt_measured` (12-03's rendering layer, below) is that choke point --
   every numeric cell in the rendered markdown/JSON passes through it, so
   the three-state rule cannot be applied to one column and missed on
   another.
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

**Rendering (12-03, EVID-02) is pure and touches no database.** It mirrors
`src/bench/report.py`'s own split between fetch (`build_evidence_result`,
above the rendering section below) and render: every figure the renderer
emits comes from the `EvidenceResult` object (or a caller-supplied
`csv_preview_path`/`friction_log_text`), never a hand-typed literal --
`test_no_number_is_a_literal_in_the_rendering_functions` (12-03) checks this
for real, not just by convention.
"""

from __future__ import annotations

import csv
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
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
    "EVIDENCE_LEG",
    "render_markdown",
    "build_evidence_artifact_dict",
    "write_evidence_artifact",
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
SELECT jr.job_id, jr.engine, jr.started_at, jr.finished_at, jr.duration_seconds,
    j.date_from, j.date_to
FROM job_runs jr
JOIN jobs j ON j.id = jr.job_id
WHERE jr.job_id = ANY(%(job_ids)s)
ORDER BY jr.job_id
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
    """job_runs/jobs-only (no cases/parties) -- outside the choke point per
    the allowlist. The `jobs` join is 12-03's own addition (D-14): the
    per-job breakdown table needs each selected job's own search date range
    (`jobs.date_from`/`date_to`), which `job_runs` alone does not carry."""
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
    date_from: str
    date_to: str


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
        job_id, engine, started_at, finished_at, duration_seconds, date_from, date_to = row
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
                date_from=date_from,
                date_to=date_to,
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


# ---------------------------------------------------------------------------
# Rendering (12-03, EVID-02) -- pure, touches no database. Mirrors
# `src/bench/report.py`'s own split between fetch (`build_evidence_result`,
# above) and render (below): every figure below reads from the
# `EvidenceResult` object (or a parameter the caller supplies), never a
# hand-typed literal in this module's source -- `report.py`'s own rule,
# inherited verbatim (module docstring rule 1). Decimal-precision and
# row-count constants below are structural formatting choices, not measured
# figures, so they are named module-level constants rather than literals
# inside any function that renders a figure --
# `test_no_number_is_a_literal_in_the_rendering_functions` (12-03) checks
# this for real.
# ---------------------------------------------------------------------------

EVIDENCE_LEG = "evidence"
"""The `{leg}` component of `benchmarks/{run_date}-{leg}.{md,json}` --
mirrors `src/bench/report.py`'s existing accumulate-not-overwrite filename
convention (Pattern 6, 12-RESEARCH.md)."""

_RATIO_DIGITS = 4
"""Decimal precision for a rendered ratio -- structural, matches
`migrations/0009`'s `NUMERIC(6,4)` completeness columns."""

_DURATION_UNIT = "s"
"""Unit suffix for a rendered duration -- structural, not a figure."""

_CSV_PREVIEW_ROW_COUNT = 3
"""How many data rows the inline CSV preview shows (D-07) -- a row-count
cap, not a measured figure."""

_CSV_PREVIEW_ABSENT_MARKER = (
    "no anonymized CSV was found at generation time -- this section is "
    "explicitly marked absent rather than silently omitted"
)

_NEVER_MEASURED_PREFIX = "never measured"
_NOTHING_TO_MEASURE_PREFIX = "nothing to measure"

_ENRICHMENT_DISCLOSURE = (
    "> **A failed MCAD call and a genuine no-match are indistinguishable "
    "post-hoc from the database (D-02).** `prop_street` is written only on "
    "a successful MCAD lookup (`_apply_mcad_enrichment`), so the "
    "enrichment hit-rate above is a floor on lookup success, not a "
    "measurement of true MCAD property-record coverage."
)

_COMPLETENESS_DISCLOSURE = (
    "> **Recomputed at report time, not the recorded value (D-04).** The "
    "five ratios below are recomputed fresh from this run's own "
    "work_items -> cases -> parties join chain -- they are NOT the value "
    "`job_runs` recorded at finalize time. The recorded `job_runs` "
    "completeness row for a job selected here may read NULL because it "
    "predates migration 0009, or because the job has not yet finalized; "
    "that recorded row is never backfilled or mutated by this report. The "
    "two figures are never the same measurement and must never be merged."
)

_JOB_SPLIT_NOTE = (
    "The per-job split above (when more than one job is selected) is "
    "Phase 10's D-12 session-authorization finding, not a scheduling "
    "accident: `CaseDetail.aspx` authorizes only cases in a session's "
    "most-recently-rendered search result, so the real harvest ran as two "
    "narrower jobs rather than one wide one."
)

_CSV_PREVIEW_NOTE = (
    "Rows below are synthetic substitutions produced by this project's own "
    "anonymizer (`src/anonymize/anonymizer.py`), read directly from the "
    "committed CSV file named below -- never from a second database query "
    "(D-07)."
)

_FRICTION_LOG_NOTE = (
    "Lifted verbatim from an operator-reviewed file -- not generated, "
    "summarised, or paraphrased (Phase 10 D-21, extended by D-16)."
)


def _fmt_measured(value: object, *, digits: int = _RATIO_DIGITS, unit: str = "") -> str:
    """The one formatting choke point every numeric cell in this module's
    rendered markdown passes through (mirrors `src/bench/report.py`'s own
    `_fmt_measured`) -- ratios, plain counts, and durations alike, so the
    three-state rule (Phase 11 D-21) cannot be applied to one column and
    missed on another.

    - `NotMeasured` whose `reason` begins "never measured" -> that reason
      verbatim (the recorded `job_runs` completeness column is NULL).
    - `NotMeasured` whose `reason` begins "nothing to measure" -> that
      reason verbatim (a real, zero-denominator measurement).
    - Any other `NotMeasured` -> a generic "not measured (<reason>)" form.
    - `Ratio(n, d)` -> `"<n>/<d> = <quotient>"`, from the unrounded pair, so
      a reviewer can re-derive the quotient by hand -- including
      `Ratio(0, d)` ("measured as absent"), a real number, never confused
      with either marker above.
    - A plain `bool`/`int`/`float` -> formatted with `unit` appended.

    None of the three unmeasured/measured-absent/measured-present outputs
    is ever `0`, `0.0`, `0.0000`, or an empty string.
    """
    if isinstance(value, NotMeasured):
        reason = value.reason
        if reason.startswith(_NEVER_MEASURED_PREFIX) or reason.startswith(_NOTHING_TO_MEASURE_PREFIX):
            return reason
        return f"not measured ({reason})"
    if isinstance(value, Ratio):
        quotient = value.numerator / value.denominator
        return f"{value.numerator}/{value.denominator} = {quotient:.{digits}f}"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value}{unit}"
    return f"{value:.{digits}f}{unit}"


def _total_duration_seconds(job_breakdowns: tuple["JobBreakdown", ...]) -> Measured:
    """Sum of every selected job's own `duration_seconds` -- the report's
    wall-clock headline figure. A job whose `job_runs.duration_seconds` is
    NULL makes the total `NotMeasured`, naming which job(s) lack it, rather
    than silently treating a missing duration as zero seconds.

    An EMPTY `job_breakdowns` (the operator-supplied `--job-ids` selection
    matched zero `job_runs` rows) is its own `NotMeasured` case -- checked
    FIRST, before the missing-duration check, because `sum(())` over an empty
    tuple is a plain `0`, not a `NotMeasured`, and would otherwise silently
    violate this module's own "never a literal 0" rule (see `_fmt_measured`'s
    docstring) for the one figure not already routed through `Ratio`/
    `NotMeasured`."""
    if not job_breakdowns:
        return NotMeasured(
            "nothing to measure: no job_runs rows matched the selected job IDs"
        )
    missing = [jb.job_id for jb in job_breakdowns if jb.duration_seconds is None]
    if missing:
        return NotMeasured(
            f"not measured: job_runs.duration_seconds is NULL for job(s) {missing}"
        )
    return sum(jb.duration_seconds for jb in job_breakdowns)


def _escape_markdown_cell(value: str) -> str:
    """WR-04 (13-REVIEW.md): a markdown table row is built by literally
    splicing each cell between `" | "` separators -- a cell containing a
    literal `|` (or an embedded newline that survived CSV quoting) would
    silently shift every subsequent column in that row instead of raising
    an error, corrupting the rendered table without any signal. Escape `|`
    and normalize embedded newlines/carriage returns before any value is
    joined into a table row."""
    return value.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _render_coverage_block(result: "EvidenceResult") -> str:
    lines = [f"## Evidence Report -- {EVIDENCE_LEG.upper()} leg -- {result.run_date}", ""]
    job_id_list = ", ".join(str(job_id) for job_id in result.job_ids)
    lines.append(f"- **Coverage (explicit job IDs, D-13):** job_id IN ({job_id_list})")
    lines.append(
        f"- **Harvest commit (the code that produced this data):** `{result.harvest_commit}`"
    )
    lines.append(
        "- **Report commit (HEAD at generation time -- deliberately the commit "
        f"BEFORE this report's own commit):** `{result.report_commit}`"
    )
    lines.append("")
    return "\n".join(lines) + "\n"


def _render_job_breakdown_table(result: "EvidenceResult") -> str:
    lines = ["## Per-Job Breakdown", "", _JOB_SPLIT_NOTE, ""]
    header = ["Job", "Date range", "Done", "Failed", "Retried", "Requeued", "Engine", "Duration"]
    lines.append("| " + " | ".join(_escape_markdown_cell(c) for c in header) + " |")
    lines.append("|" + "|".join(["---"] * len(header)) + "|")
    for jb in result.job_breakdowns:
        duration_cell = (
            _fmt_measured(
                NotMeasured(
                    f"not measured: job_runs.duration_seconds is NULL for job {jb.job_id}"
                )
            )
            if jb.duration_seconds is None
            else _fmt_measured(jb.duration_seconds, unit=_DURATION_UNIT)
        )
        row = [
            str(jb.job_id),
            f"{jb.date_from}-{jb.date_to}",
            str(jb.done),
            str(jb.failed),
            str(jb.retried),
            str(jb.requeued),
            jb.engine or "n/a",
            duration_cell,
        ]
        lines.append("| " + " | ".join(_escape_markdown_cell(c) for c in row) + " |")
    total_row = [
        "**Total**",
        "--",
        f"**{sum(jb.done for jb in result.job_breakdowns)}**",
        f"**{sum(jb.failed for jb in result.job_breakdowns)}**",
        f"**{sum(jb.retried for jb in result.job_breakdowns)}**",
        f"**{sum(jb.requeued for jb in result.job_breakdowns)}**",
        "--",
        _fmt_measured(_total_duration_seconds(result.job_breakdowns), unit=_DURATION_UNIT),
    ]
    lines.append("| " + " | ".join(_escape_markdown_cell(c) for c in total_row) + " |")
    lines.append("")
    return "\n".join(lines) + "\n"


def _render_headline_section(result: "EvidenceResult") -> str:
    lines = ["## Headline Figures", ""]
    lines.append(f"- **Cases discovered:** {result.total_cases}")
    lines.append(
        f"- **Probate count:** {result.probate_count} of {result.total_cases} "
        "(`case_number ~ '-P$'`, [ASSUMED] suffix convention -- see 12-01-SUMMARY.md)"
    )
    lines.append(f"- **MCAD enrichment hit-rate:** {_fmt_measured(result.enrichment_hit_rate)}")
    lines.append(_ENRICHMENT_DISCLOSURE)
    total_duration = _total_duration_seconds(result.job_breakdowns)
    lines.append(
        "- **Wall-clock duration (sum of selected jobs' own duration_seconds):** "
        f"{_fmt_measured(total_duration, unit=_DURATION_UNIT)}"
    )
    lines.append("")
    return "\n".join(lines) + "\n"


def _render_completeness_section(result: "EvidenceResult") -> str:
    lines = ["## Field Completeness (recomputed at report time)", "", _COMPLETENESS_DISCLOSURE, ""]
    header = ["Field", "Recomputed ratio", "Recorded (job_runs, per job)"]
    lines.append("| " + " | ".join(header) + " |")
    lines.append("|" + "|".join(["---"] * len(header)) + "|")
    for field_name in CRM_LOAD_BEARING_FIELDS:
        recomputed = _fmt_measured(result.completeness_ratios[field_name])
        recorded_cells = []
        for job_id in result.job_ids:
            per_job = result.recorded_completeness.get(job_id)
            recorded_value = per_job.get(field_name) if per_job is not None else None
            if recorded_value is None:
                recorded_cells.append(
                    f"job {job_id}: not measured (no recorded job_runs row for this job)"
                )
            else:
                recorded_cells.append(f"job {job_id}: {_fmt_measured(recorded_value)}")
        lines.append(f"| {field_name} | {recomputed} | {'; '.join(recorded_cells)} |")
    lines.append("")
    return "\n".join(lines) + "\n"


def _read_csv_preview(csv_path: Path | None) -> tuple[list[str], list[list[str]]] | None:
    """Read `csv_path`'s header plus its first `_CSV_PREVIEW_ROW_COUNT` data
    rows (D-07) -- never a second database query. Returns `None` when
    `csv_path` is absent or does not exist, or the file has no rows at all."""
    if csv_path is None or not csv_path.exists():
        return None
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    if not rows:
        return None
    header, *data_rows_all = rows
    return header, data_rows_all[:_CSV_PREVIEW_ROW_COUNT]


def _render_csv_preview_section(csv_path: Path | None) -> str:
    lines = ["## Anonymized CSV Preview", ""]
    preview = _read_csv_preview(csv_path)
    if preview is None:
        lines.append(f"**Absent.** {_CSV_PREVIEW_ABSENT_MARKER}")
        lines.append("")
        return "\n".join(lines) + "\n"
    header, data_rows = preview
    lines.append(_CSV_PREVIEW_NOTE)
    # .as_posix(), not an f-string over the Path directly, for the same
    # portability reason as build_evidence_artifact_dict's csv_preview_path
    # field just above in this module -- str(Path(...)) emits a native '\'
    # on Windows, which a reader following this link on any other OS would
    # not be able to resolve.
    lines.append(f"Full artifact: `{csv_path.as_posix()}`.")
    lines.append("")
    lines.append("| " + " | ".join(_escape_markdown_cell(c) for c in header) + " |")
    lines.append("|" + "|".join(["---"] * len(header)) + "|")
    for data_row in data_rows:
        lines.append("| " + " | ".join(_escape_markdown_cell(c) for c in data_row) + " |")
    lines.append("")
    return "\n".join(lines) + "\n"


def _render_friction_section(friction_log_text: str) -> str:
    lines = ["## Friction Log", "", _FRICTION_LOG_NOTE, "", friction_log_text.rstrip(), ""]
    return "\n".join(lines) + "\n"


def render_markdown(
    result: "EvidenceResult",
    *,
    csv_preview_path: Path | None,
    friction_log_text: str,
) -> str:
    """Render `result` as the full evidence-report markdown (EVID-02).

    Required section order: heading + coverage block, per-job breakdown
    table, headline figures + D-02 disclosure, recomputed completeness +
    D-04 disclosure, CSV preview (D-07), friction log (D-16). Every figure
    comes from `result` (or the caller-supplied `csv_preview_path`/
    `friction_log_text`) -- see this module's own rendering-section
    docstring rule; never a literal in this source.
    """
    sections = [
        _render_coverage_block(result),
        _render_job_breakdown_table(result),
        _render_headline_section(result),
        _render_completeness_section(result),
        _render_csv_preview_section(csv_preview_path),
        _render_friction_section(friction_log_text),
    ]
    return "\n".join(section.rstrip() + "\n" for section in sections)


def _ratio_to_jsonable(value: RatioOrNotMeasured) -> dict:
    if isinstance(value, NotMeasured):
        return {"measured": False, "reason": value.reason}
    return {
        "measured": True,
        "numerator": value.numerator,
        "denominator": value.denominator,
        "quotient": value.numerator / value.denominator,
    }


def _measured_to_jsonable(value: object) -> object:
    if isinstance(value, NotMeasured):
        return {"measured": False, "reason": value.reason}
    return value


def _job_breakdown_to_dict(jb: "JobBreakdown") -> dict:
    return {
        "job_id": jb.job_id,
        "date_from": jb.date_from,
        "date_to": jb.date_to,
        "engine": jb.engine,
        "started_at": str(jb.started_at) if jb.started_at is not None else None,
        "finished_at": str(jb.finished_at) if jb.finished_at is not None else None,
        "duration_seconds": jb.duration_seconds,
        "done": jb.done,
        "failed": jb.failed,
        "retried": jb.retried,
        "requeued": jb.requeued,
    }


def build_evidence_artifact_dict(result: "EvidenceResult", *, csv_preview_path: Path | None) -> dict:
    """The JSON artifact D-07/D-13/D-15 require -- every markdown figure
    re-derivable from this dict, and no friction prose anywhere in it
    (D-16's JSON-stays-numeric rule)."""
    return {
        "leg": EVIDENCE_LEG,
        "run_date": result.run_date,
        "job_ids": list(result.job_ids),
        "harvest_commit": result.harvest_commit,
        "report_commit": result.report_commit,
        # .as_posix(), never str(): str(Path(...)) emits a native '\' on
        # Windows, and Path() on Linux treats '\' as a literal filename
        # character rather than a separator -- a path recorded on this
        # Windows dev machine would never resolve on the Linux CI runner
        # that reads it back (see tests/test_anonymized_csv.py's
        # _resolve_csv_preview_path_from_json cross-check). .as_posix()
        # emits '/' on both platforms and Path() parses that correctly
        # everywhere, so the recorded value is portable regardless of
        # which OS generated it.
        "csv_preview_path": csv_preview_path.as_posix() if csv_preview_path is not None else None,
        "job_breakdowns": [_job_breakdown_to_dict(jb) for jb in result.job_breakdowns],
        "total_duration_seconds": _measured_to_jsonable(
            _total_duration_seconds(result.job_breakdowns)
        ),
        "probate_count": result.probate_count,
        "total_cases": result.total_cases,
        "enrichment_hit_rate": _ratio_to_jsonable(result.enrichment_hit_rate),
        "completeness_cases": result.completeness_cases,
        "completeness_ratios": {
            field_name: _ratio_to_jsonable(result.completeness_ratios[field_name])
            for field_name in CRM_LOAD_BEARING_FIELDS
        },
        "recorded_completeness": {
            str(job_id): {
                field_name: _measured_to_jsonable(value) for field_name, value in fields.items()
            }
            for job_id, fields in result.recorded_completeness.items()
        },
    }


def write_evidence_artifact(
    result: "EvidenceResult",
    directory: Path,
    *,
    csv_preview_path: Path | None,
    friction_log_text: str,
) -> tuple[Path, Path]:
    """Write `result` as the dated JSON + markdown pair (EVID-01/EVID-02),
    following `src/bench/report.py::write_artifact`'s exact convention:
    `{run_date}-{leg}.json` / `.md` under `directory`, `run_date` in the
    `_utc_now_compact()`-shaped stamp, so `benchmarks/` keeps accumulating
    and sorting chronologically. Returns `(json_path, md_path)`.
    """
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / f"{result.run_date}-{EVIDENCE_LEG}.json"
    md_path = directory / f"{result.run_date}-{EVIDENCE_LEG}.md"
    artifact = build_evidence_artifact_dict(result, csv_preview_path=csv_preview_path)
    json_path.write_text(json.dumps(artifact, indent=2), encoding="utf-8")
    markdown = render_markdown(
        result, csv_preview_path=csv_preview_path, friction_log_text=friction_log_text
    )
    md_path.write_text(markdown, encoding="utf-8")
    return json_path, md_path
