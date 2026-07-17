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

CURRENT STATUS -- xfail (strict), not skip: the golden test DID its job. It
caught two real, pre-existing bugs in the Phase 1 BeautifulSoup parser
(`src/sources/odyssey/parser.py`, out of this plan's `files_modified`
scope) that legacy's Playwright `inner_text()` never had, PLUS one policy
interaction between DATA-08 and DATA-09 in this specific anonymized fixture
set. See `.planning/phases/02-.../deferred-items.md` and
`02-07-SUMMARY.md` for full root-cause analysis. Left `strict=True`
deliberately: the moment the upstream parser bug is fixed this becomes an
XPASS failure, forcing whoever fixes it to notice and remove this marker
rather than an already-fixed bug silently going unnoticed.

1. `.get_text()`/`.get_text(strip=True)` calls in `_extract_address` and
   `_extract_parties` join adjacent text fragments with NO separator, so a
   `<br />` tag boundary inside an address cell, or an `<i>Also Known
   As</i>` tag inside a name cell, collapses to nothing instead of the
   space/comma legacy's Playwright `inner_text()` renders there. 9/11 rows
   lose a comma inside a concatenated address; 3/11 rows retain an
   un-stripped "Also Known As ..." suffix in the name.
2. `harden_cell(is_zip_field=True)` (correctly, per DATA-09) prefixes an
   apostrophe on the two anonymization-pool ZIPs that carry a leading zero
   (`06510`, `08540` -- `src/anonymize/pools.py::ZIPS`), which legacy never
   escapes. D-04 assumed "real Montgomery data is 77xxx ZIPs ... zero cells
   fire on real/anonymized fixtures" -- true for real Montgomery data, but
   this specific anonymization pool includes non-Montgomery ZIPs for
   diversity, so that assumption doesn't hold for 2/11 rows here.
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


@pytest.mark.xfail(
    reason=(
        "Blocked by two pre-existing Phase 1 parser bugs (get_text() calls "
        "missing a separator, dropping a comma/space at <br>/<i> tag "
        "boundaries -- see module docstring and deferred-items.md) plus one "
        "DATA-08/DATA-09 policy interaction on two leading-zero anonymized "
        "ZIPs. Not an src/export/ bug -- csv_writer.py's row-building was "
        "manually verified to differ from the golden ONLY on the exact "
        "cells those two upstream issues touch."
    ),
    strict=True,
)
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
