"""SQL-level completeness-guard proof (DATA-05, criterion #4).

`ValidatedCase` (Phase 1, `src/validation/completeness.py`) already makes an
incomplete parse unrepresentable in Python -- but D-13 requires a second,
independent guard at the SQL layer, because the #1 named cross-cutting risk
(ROADMAP § Risk Notes / STATE.md) is `ON CONFLICT DO UPDATE` blanking a good
row, and the type layer alone is only as strong as every call site that
remembers to use it.

This test feeds a blank payload DIRECTLY to `_run_case_upsert` -- the raw
params doorway `upsert_case` itself delegates to -- deliberately bypassing
`ValidatedCase` construction entirely. It only passes because the SQL's
`COALESCE(NULLIF(EXCLUDED.col, ''), cases.col)` belt exists; if the belt
were removed, this test would fail even though every Python type check
still holds.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.data.upsert import _run_case_upsert, upsert_case
from src.sources.odyssey.parser import parse_case_detail
from src.validation.completeness import ValidatedCase
from tests.conftest import load_fixture

pytestmark = pytest.mark.requires_postgres

CASE_INFO = {
    "case_id": "CID-2001",
    "case_number": "26-00002-P",
    "case_status": "Open",
}


def _load_populated_case() -> ValidatedCase:
    html = load_fixture("synthetic", "case_detail_three_party.html")
    return parse_case_detail(html, CASE_INFO)


def _fetch_case_row(db, case_number):
    return db.execute(
        "SELECT case_type, case_status, filing_date, updated_at "
        "FROM cases WHERE case_number = %s",
        (case_number,),
    ).fetchone()


def test_blank_payload_fed_directly_to_sql_leaves_populated_row_untouched(db):
    case = _load_populated_case()
    upsert_case(db, case)

    before = _fetch_case_row(db, case.case_number)
    assert before[0]  # sanity: genuinely populated to start with
    assert before[1]
    assert before[2]

    # Hand-crafted params dict, bypassing ValidatedCase entirely -- this is
    # exactly the shape a bug that skipped `validate()` could produce.
    blank_params = {
        "case_number": case.case_number,
        "case_id": case.case_id,
        "filing_date": "",
        "case_type": "",
        "case_status": "",
        # Strictly after the stored `updated_at` BY CONSTRUCTION, rather than by
        # racing the clock. `_run_case_upsert` classifies "unchanged" by the
        # returned `updated_at` not matching the `ts` this call passed in, and
        # `datetime.now()` here is `GetSystemTimeAsFileTime()` with a 15.625ms
        # resolution -- so a plain `now()` lands in the SAME tick as the seeding
        # `upsert_case` above often enough to matter (measured: 20 collisions in
        # 60 runs, each one misreading the belt's correct no-op as an "updated").
        # The sibling assertion in test_upsert_idempotency.py guards the same
        # race with a `time.sleep`; deriving the value is deterministic instead
        # of merely probable, and costs no wall-clock time.
        "ts": before[3] + timedelta(milliseconds=1),
    }
    result = _run_case_upsert(db, blank_params)

    assert result.status == "unchanged"
    after = _fetch_case_row(db, case.case_number)
    assert after[0] == before[0]  # case_type retained
    assert after[1] == before[1]  # case_status retained
    assert after[2] == before[2]  # filing_date retained
    assert after[3] == before[3]  # updated_at NOT bumped


def test_blank_payload_for_a_brand_new_case_still_inserts(db):
    # The belt guards against *overwriting* a populated row -- it must not
    # block a legitimate first sighting that happens to have blank fields.
    blank_params = {
        "case_number": "26-00099-P",
        "case_id": "CID-9901",
        "filing_date": "",
        "case_type": "",
        "case_status": "",
        "ts": datetime.now(timezone.utc),
    }
    result = _run_case_upsert(db, blank_params)

    assert result.status == "inserted"
    row = db.execute(
        "SELECT case_type, case_status, filing_date FROM cases WHERE case_number = %s",
        ("26-00099-P",),
    ).fetchone()
    # A fresh INSERT (no conflict, nothing prior to protect) writes the raw
    # incoming values verbatim -- the COALESCE belt only fires on the
    # ON CONFLICT DO UPDATE branch, where there is a stored value to guard.
    assert row == ("", "", "")
