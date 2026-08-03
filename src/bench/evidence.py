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
