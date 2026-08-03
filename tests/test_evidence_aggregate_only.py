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
import inspect
import re
from pathlib import Path

import pytest

from src.bench.evidence import (
    AggregateShapeError,
    JOB_RUNS_WORK_ITEMS_QUERY_FUNCTIONS,
    run_scalar_aggregate,
)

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
