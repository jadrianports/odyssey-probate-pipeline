"""Byte-parity golden-file test (DATA-08, criterion #1, 02-07-PLAN.md Task 3).

Ingests the happy-path fixtures (Plan 06's `ingest_fixtures`) into a clean
Postgres, refreshes the `crm_export` MV, exports via `export_crm_csv` with
`date_pulled` pinned to the SAME frozen constant
`tools/capture_golden_csv.py` used to capture the golden
(`tests/fixtures/golden/crm_export_golden.csv`), and asserts the output is
BYTE-IDENTICAL to that committed golden.

This is the golden doing its job as an independent witness (D-02): the
golden was captured by driving the real, unmodified legacy extraction and
formatting code against the same fixtures; this exporter is a from-scratch
reimplementation reading from the normalized `cases`/`parties` schema via
the `crm_export` pivot. A divergence between the Phase 1 parser path and
legacy's own extraction surfaces here as a failing test, not a shared blind
spot.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.data.ingest import ingest_fixtures
from src.data.refresh import refresh_crm_export
from src.export.csv_writer import export_crm_csv

pytestmark = pytest.mark.requires_postgres

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "golden" / "crm_export_golden.csv"

# Must match tools/capture_golden_csv.py's DATE_PULLED exactly -- the golden
# was captured with this frozen "Date Pulled" value so the byte-parity
# comparison never breaks on a calendar-month rollover (RESEARCH.md
# Pitfall 5).
DATE_PULLED = "07/2026"


def _first_differing_line(actual: str, expected: str) -> str:
    actual_lines = actual.splitlines()
    expected_lines = expected.splitlines()
    for index, (a_line, e_line) in enumerate(zip(actual_lines, expected_lines)):
        if a_line != e_line:
            return (
                f"line {index + 1} differs:\n"
                f"  actual:   {a_line!r}\n"
                f"  expected: {e_line!r}"
            )
    if len(actual_lines) != len(expected_lines):
        return (
            f"row count differs: actual has {len(actual_lines)} lines, "
            f"expected has {len(expected_lines)} lines"
        )
    return "byte content differs but no differing line was found (line-ending mismatch?)"


def test_exported_csv_is_byte_identical_to_golden(pg_pool, db, tmp_path):
    ingest_fixtures(pg_pool, engine="replay")
    assert refresh_crm_export(pg_pool) is True

    out_path = tmp_path / "crm_export.csv"
    row_count = export_crm_csv(pg_pool, out_path, date_pulled=DATE_PULLED)

    actual_bytes = out_path.read_bytes()
    expected_bytes = GOLDEN_PATH.read_bytes()

    assert row_count == 11

    if actual_bytes != expected_bytes:
        actual_text = actual_bytes.decode("utf-8")
        expected_text = expected_bytes.decode("utf-8")
        diff_report = _first_differing_line(actual_text, expected_text)
        pytest.fail(f"exported CSV is not byte-identical to the golden.\n{diff_report}")
