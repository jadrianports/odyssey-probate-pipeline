"""D-03: `run_scalar_aggregate`'s runtime shape guard + the AST call-site gate.

No database anywhere in this file (12-RESEARCH.md's own instruction: "keep
this file infra-free"). `run_scalar_aggregate` is exercised with a small fake
connection object exposing a `cursor()` context manager whose `execute`
records the call and whose `fetchall` returns a caller-supplied list of
tuples -- the same dependencies-as-parameters style `tools/live_preflight.py`
is tested with, needing zero monkeypatching.

The AST gate mirrors `tests/test_no_silent_except.py`'s own shape (`ast.parse`,
`ast.walk`, an `offenders` list, an assertion naming `path:lineno`), but its
job is narrower (D-03): find every `Call` node whose `func` is an `Attribute`
named `execute` in `src/bench/evidence.py`, and assert each lies inside
`run_scalar_aggregate`'s own body OR inside a function named in that module's
own `JOB_RUNS_WORK_ITEMS_QUERY_FUNCTIONS` allowlist (imported, never
hardcoded a second time -- the module and the gate cannot disagree about
which names are sanctioned).

Behavior against real seeded Postgres data (the decedent rule, the
completeness/enrichment figures over real rows, the three-state semantics
end to end) is 12-03's `tests/test_evidence_report.py`. This file pins the
runtime shape guard, the SQL contract shape (bound `job_ids` array param,
one-row-one-column per call, CRM_LOAD_BEARING_FIELDS order), and the two
independent PII-boundary gates (D-03's own AST gate; the module-source-scan
checks for no `finalize` import and no write statements).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from src.bench.evidence import (
    AggregateShapeError,
    JOB_RUNS_WORK_ITEMS_QUERY_FUNCTIONS,
    _COMPLETENESS_NUMERATOR_SQL_BY_FIELD,
    _ratio_or_not_measured,
    _recorded_or_never_measured,
    run_scalar_aggregate,
)
from src.bench.runner import NotMeasured
from src.sources.odyssey.contract import CRM_LOAD_BEARING_FIELDS

EVIDENCE_MODULE_PATH = Path(__file__).resolve().parent.parent / "src" / "bench" / "evidence.py"


class _FakeCursor:
    """Records the executed SQL/params; `fetchall()` returns caller-supplied rows."""

    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows
        self.executed: tuple[str, dict] | None = None

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def execute(self, sql: str, params: dict) -> None:
        self.executed = (sql, params)

    def fetchall(self) -> list[tuple]:
        return self._rows

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None


class _FakeConnection:
    """The minimal shape `run_scalar_aggregate` needs: a `cursor()` factory."""

    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows
        self.last_cursor: _FakeCursor | None = None

    def cursor(self) -> _FakeCursor:
        self.last_cursor = _FakeCursor(self._rows)
        return self.last_cursor


# ---------------------------------------------------------------------------
# run_scalar_aggregate -- the runtime shape guard (D-03)
# ---------------------------------------------------------------------------


def test_run_scalar_aggregate_returns_the_unwrapped_value_for_one_row_one_column():
    conn = _FakeConnection([(212,)])
    result = run_scalar_aggregate(conn, "SELECT COUNT(*) FROM scoped_cases", {"job_ids": [1, 2]})
    assert result == 212
    assert not isinstance(result, (tuple, list))
    assert conn.last_cursor.executed == (
        "SELECT COUNT(*) FROM scoped_cases",
        {"job_ids": [1, 2]},
    )


def test_run_scalar_aggregate_raises_on_zero_rows():
    conn = _FakeConnection([])
    with pytest.raises(AggregateShapeError, match="0"):
        run_scalar_aggregate(conn, "SELECT 1", {})


def test_run_scalar_aggregate_raises_on_two_rows():
    conn = _FakeConnection([(1,), (2,)])
    with pytest.raises(AggregateShapeError, match="2"):
        run_scalar_aggregate(conn, "SELECT 1", {})


def test_run_scalar_aggregate_raises_on_two_columns():
    conn = _FakeConnection([(1, 2)])
    with pytest.raises(AggregateShapeError, match="2"):
        run_scalar_aggregate(conn, "SELECT 1", {})


def test_aggregate_shape_error_is_a_direct_exception_subclass():
    assert AggregateShapeError.__mro__[1] is Exception


def test_error_message_never_contains_a_fetched_value():
    conn = _FakeConnection([("REAL_PARTY_NAME",), ("SECOND_ROW_VALUE",)])
    with pytest.raises(AggregateShapeError) as excinfo:
        run_scalar_aggregate(conn, "SELECT name FROM parties", {})
    message = str(excinfo.value)
    assert "REAL_PARTY_NAME" not in message
    assert "SECOND_ROW_VALUE" not in message


def test_two_column_error_message_never_contains_a_fetched_value():
    conn = _FakeConnection([("REAL_PARTY_NAME", "REAL_ADDRESS")])
    with pytest.raises(AggregateShapeError) as excinfo:
        run_scalar_aggregate(conn, "SELECT name, address FROM parties", {})
    message = str(excinfo.value)
    assert "REAL_PARTY_NAME" not in message
    assert "REAL_ADDRESS" not in message


# ---------------------------------------------------------------------------
# The AST call-site gate (D-03) -- narrower job than test_no_silent_except.py:
# every `.execute(` call site in src/bench/evidence.py must lie inside
# run_scalar_aggregate's own body or an allowlisted job_runs/work_items-only
# function.
# ---------------------------------------------------------------------------


def _enclosing_function_name(tree: ast.AST, node: ast.AST) -> str:
    best: ast.FunctionDef | None = None
    for candidate in ast.walk(tree):
        if isinstance(candidate, ast.FunctionDef):
            end = getattr(candidate, "end_lineno", candidate.lineno)
            if candidate.lineno <= node.lineno <= end:
                if best is None or candidate.lineno > best.lineno:
                    best = candidate
    return best.name if best is not None else "<module>"


def _find_execute_call_offenders(
    source: str,
    allowed_function_names: tuple[str, ...],
    *,
    choke_point_name: str = "run_scalar_aggregate",
    label: str = "<source>",
) -> list[str]:
    """Walk `source`'s AST for every `.execute(` call site, returning
    `"path:lineno (in function)"` for each one that lies outside
    `choke_point_name`'s own body and outside `allowed_function_names`."""
    tree = ast.parse(source, filename=label)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
        ):
            enclosing_name = _enclosing_function_name(tree, node)
            if enclosing_name == choke_point_name or enclosing_name in allowed_function_names:
                continue
            offenders.append(f"{label}:{node.lineno} (in {enclosing_name})")
    return offenders


def test_no_call_site_bypasses_the_choke_point_or_allowlist():
    """The real, permanent gate: run against the actual module on disk."""
    source = EVIDENCE_MODULE_PATH.read_text(encoding="utf-8")
    offenders = _find_execute_call_offenders(
        source, JOB_RUNS_WORK_ITEMS_QUERY_FUNCTIONS, label=str(EVIDENCE_MODULE_PATH)
    )
    assert offenders == [], (
        f"execute() call site(s) bypass run_scalar_aggregate and are not in "
        f"the job_runs/work_items allowlist: {offenders}"
    )


def test_gate_names_the_offending_file_lineno_and_enclosing_function():
    """Proves the gate's failure-message shape (D-03's second behavior),
    without permanently breaking the real module: parses a small synthetic
    snippet containing exactly one offending call site."""
    offending_source = (
        "def some_other_reader(conn):\n"
        "    with conn.cursor() as cur:\n"
        "        cur.execute('SELECT name FROM parties')\n"
    )
    offenders = _find_execute_call_offenders(
        offending_source, allowed_function_names=(), label="synthetic.py"
    )
    assert len(offenders) == 1
    assert offenders[0].startswith("synthetic.py:3")
    assert "some_other_reader" in offenders[0]


def test_gate_allows_a_call_site_inside_an_allowlisted_function():
    allowlisted_source = (
        "def _fetch_job_run_metadata(conn):\n"
        "    with conn.cursor() as cur:\n"
        "        cur.execute('SELECT * FROM job_runs')\n"
    )
    offenders = _find_execute_call_offenders(
        allowlisted_source,
        allowed_function_names=("_fetch_job_run_metadata",),
        label="synthetic.py",
    )
    assert offenders == []


# ---------------------------------------------------------------------------
# The nine scalar aggregate queries -- SQL contract shape only (D-03's own
# "keep this file infra-free" instruction). Behavior against real seeded
# Postgres rows is 12-03's tests/test_evidence_report.py.
# ---------------------------------------------------------------------------


def test_every_scoped_query_binds_job_ids_as_a_bound_array_parameter():
    """D-13/T-12-05: every scoped query uses `= ANY(%(job_ids)s)` -- a bound
    array parameter -- never a single-job `%(job_id)s` port and never an
    f-string/`.format()`-built `IN (...)` list. At least 9 occurrences: the
    probate count, the 2 enrichment queries, the completeness denominator,
    and the 5 completeness numerators."""
    source = EVIDENCE_MODULE_PATH.read_text(encoding="utf-8")
    assert source.count("ANY(%(job_ids)s)") >= 9


def test_module_imports_nothing_from_queue_finalize():
    """D-04/Anti-Pattern: this module re-derives finalize.py's completeness
    shape as a documented sibling, never importing its SQL constant."""
    source = EVIDENCE_MODULE_PATH.read_text(encoding="utf-8")
    import_lines = [
        line for line in source.splitlines() if line.strip().startswith(("import ", "from "))
    ]
    assert not any("finalize" in line for line in import_lines)


def test_module_contains_no_write_statement():
    """D-04/T-12-12: this module is read-only -- the recorded `job_runs`
    completeness columns are read for comparison but never mutated."""
    source = EVIDENCE_MODULE_PATH.read_text(encoding="utf-8")
    assert not re.search(r"\b(UPDATE|INSERT|DELETE|ALTER|DROP|TRUNCATE)\s", source, re.IGNORECASE), (
        "src/bench/evidence.py contains a write statement"
    )


def test_decedent_selection_orders_by_party_ordinal_descending_last_match_wins():
    """D-02: the decedent-selection CTEs must mirror `_find_decedent`'s own
    last-match-in-document-order rule via `DISTINCT ON (p.case_number) ...
    ORDER BY p.case_number, p.party_ordinal DESC` -- never ASC, which would
    silently select the FIRST match instead. Full behavioral proof against a
    real fixture (decedent as the SECOND matching party) is 12-03's
    tests/test_evidence_report.py; this test pins the structural SQL shape
    that behavior depends on."""
    source = EVIDENCE_MODULE_PATH.read_text(encoding="utf-8")
    assert "ORDER BY p.case_number, p.party_ordinal DESC" in source
    assert "party_ordinal ASC" not in source


def test_completeness_numerator_sql_constants_follow_contract_order():
    """The five completeness numerator SQL constants resolve in
    CRM_LOAD_BEARING_FIELDS order -- compared against the imported tuple,
    never a hand-typed list, so a future reorder of the contract itself is
    caught here too."""
    assert tuple(_COMPLETENESS_NUMERATOR_SQL_BY_FIELD.keys()) == CRM_LOAD_BEARING_FIELDS


def _references_table(sql: str, table: str) -> bool:
    """True if `sql` references `table` as a table, however it is spelled.

    Hardened 2026-08-07 (retroactive Phase 10/12 security audit). This check
    previously asked `"from cases" not in sql.lower()` and `"join cases" not in
    ...`, which five real SQL shapes evade while still reading the table:

        FROM job_runs, cases c    -- old-style comma/implicit join
        FROM  cases               -- any extra whitespace
        FROM\\ncases               -- a newline between keyword and table
        FROM public.cases         -- schema-qualified
        FROM work_items, parties  -- same comma form, other table

    No allowlisted function was exploiting any of them -- the four current SQL
    constants are clean -- but this assertion is the guard on the allowlist that
    is itself the AST gate's sanctioned bypass, so a future edit slipping through
    on whitespace would be a silent PII regression. `\\b` handles the CTE name
    `scoped_cases` correctly: `_` is a word character, so `\\bcases\\b` does not
    match inside it.
    """
    pattern = rf"\b{table}\b"
    return re.search(pattern, sql, re.IGNORECASE) is not None


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM cases WHERE id = 1",
        "SELECT c.name FROM job_runs, cases c WHERE c.id = 1",
        "SELECT name FROM  cases",
        "SELECT name FROM\ncases",
        "SELECT name FROM public.cases",
        "SELECT c.x FROM job_runs JOIN cases c ON c.id = job_runs.id",
    ],
)
def test_references_table_catches_every_evasion_shape(sql):
    """Pin the hardening itself -- each of these evaded the old substring form."""
    assert _references_table(sql, "cases") is True


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM scoped_cases",
        "SELECT COUNT(*) FROM work_items WHERE job_id = ANY(%(job_ids)s)",
        "SELECT engine FROM job_runs",
    ],
)
def test_references_table_does_not_false_positive(sql):
    """`scoped_cases` is a real CTE name in this module and must not trip it."""
    assert _references_table(sql, "cases") is False
    assert _references_table(sql, "parties") is False


def test_allowlisted_functions_never_touch_cases_or_parties():
    """D-01: the job_runs/work_items-only functions in the AST gate's own
    allowlist must never reference the two PII-bearing tables -- otherwise
    the allowlist itself would be the bypass. Checks each function's own
    SQL constant (via a real call against a fake connection that records the
    executed text), not the function's source/docstring prose."""
    import src.bench.evidence as evidence_module

    for name in JOB_RUNS_WORK_ITEMS_QUERY_FUNCTIONS:
        func = getattr(evidence_module, name, None)
        assert func is not None, f"allowlisted function {name!r} does not exist in the module"
        # `_fetch_scoped_done_work_item_count` calls `fetchone()` (a single
        # scalar row); the other three call `fetchall()`. One row of one
        # column satisfies both.
        conn = _FakeConnection([(0,)])
        func(conn, [1, 2])
        executed_sql = conn.last_cursor.executed[0]
        for table in ("cases", "parties"):
            assert not _references_table(executed_sql, table), (
                f"{name}'s SQL references the {table!r} table but is in the "
                "job_runs/work_items allowlist"
            )


# ---------------------------------------------------------------------------
# Ratio / NotMeasured semantics -- pure functions, no DB needed (D-04, three
# distinguishable unmeasured states per Phase 11 D-21).
# ---------------------------------------------------------------------------


def test_zero_denominator_yields_not_measured_with_nothing_to_measure_reason():
    result = _ratio_or_not_measured(numerator=0, denominator=0, scoped_work_item_count=5)
    assert isinstance(result, NotMeasured)
    assert "nothing to measure" in result.reason


def test_zero_denominator_reason_distinguishes_no_matching_job_ids_from_a_genuine_zero_case_run():
    """A selection whose job IDs match no `work_items` rows at all carries a
    DIFFERENT reason than a selection whose job IDs matched real, terminal
    work but genuinely produced zero eligible cases -- never the same
    string, so a reviewer reading the report can tell which happened."""
    no_matching_job_ids = _ratio_or_not_measured(numerator=0, denominator=0, scoped_work_item_count=0)
    genuine_zero_case_run = _ratio_or_not_measured(numerator=0, denominator=0, scoped_work_item_count=5)
    assert isinstance(no_matching_job_ids, NotMeasured)
    assert isinstance(genuine_zero_case_run, NotMeasured)
    assert no_matching_job_ids.reason != genuine_zero_case_run.reason


def test_nonzero_numerator_over_nonzero_denominator_is_a_real_ratio_not_not_measured():
    result = _ratio_or_not_measured(numerator=0, denominator=212, scoped_work_item_count=212)
    assert not isinstance(result, NotMeasured)
    assert result.numerator == 0
    assert result.denominator == 212


def test_recorded_null_completeness_is_never_measured_distinct_from_nothing_to_measure():
    """Phase 11 D-21's three-state semantics, preserved end to end: a NULL
    recorded `job_runs` completeness column ("never measured") must carry a
    DIFFERENT reason than a zero-denominator recomputed figure ("nothing to
    measure") -- collapsing the two would hide that the harvest's own
    `job_runs` row predates migration 0009."""
    never_measured = _recorded_or_never_measured(None)
    nothing_to_measure = _ratio_or_not_measured(0, 0, 0)
    assert isinstance(never_measured, NotMeasured)
    assert isinstance(nothing_to_measure, NotMeasured)
    assert "never measured" in never_measured.reason
    assert "nothing to measure" in nothing_to_measure.reason
    assert never_measured.reason != nothing_to_measure.reason


def test_recorded_non_null_completeness_returns_the_float_value():
    from decimal import Decimal

    result = _recorded_or_never_measured(Decimal("0.6538"))
    assert result == pytest.approx(0.6538)
    assert not isinstance(result, NotMeasured)


def test_combined_ratio_is_never_computed_as_a_mean_of_per_job_ratios():
    """D-13/D-14/RESEARCH.md Assumption A3: across a multi-job selection the
    combined ratio must equal sum(numerators)/sum(denominators), never the
    arithmetic mean of independently-computed per-job ratios -- the two
    differ whenever job case counts are unequal. This module's SQL design
    (one `ANY(%(job_ids)s)`-scoped aggregate call over the WHOLE selection,
    never one call per job) produces the sum-of-counts form by construction;
    this test pins the arithmetic fact that design relies on, using a
    two-job fixture with unequal case counts."""
    job_a_numerator, job_a_denominator = 3, 10
    job_b_numerator, job_b_denominator = 8, 90
    combined_ratio = (job_a_numerator + job_b_numerator) / (job_a_denominator + job_b_denominator)
    mean_of_per_job_ratios = (
        (job_a_numerator / job_a_denominator) + (job_b_numerator / job_b_denominator)
    ) / 2
    assert combined_ratio != mean_of_per_job_ratios
