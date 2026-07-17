"""Idempotency proof for the guarded upsert (DATA-04, criterion #3).

Covers all four behaviors from 02-04-PLAN.md Task 1/Task 2 `<behavior>`
blocks against the running Postgres (`db` fixture, Plans 01/03):

- an unchanged re-run of an identical case bumps only `last_seen_at`
  (case-level and every party row);
- a single changed field bumps `updated_at` on exactly that case row,
  leaving the other content columns untouched;
- a single changed party reports `updated` and advances only that party's
  `updated_at`, leaving its siblings untouched;
- a case that shrinks from three parties to two deletes the orphaned
  trailing ordinal and leaves ordinals 0-1 intact.
"""

from __future__ import annotations

import dataclasses
import time

import pytest

from src.data.upsert import upsert_case, upsert_parties
from src.sources.odyssey.parser import parse_case_detail
from src.validation.completeness import ValidatedCase
from tests.conftest import load_fixture

pytestmark = pytest.mark.requires_postgres

CASE_INFO = {
    "case_id": "CID-1001",
    "case_number": "26-00001-P",
    "case_status": "Open",
}


def _load_three_party_case() -> ValidatedCase:
    html = load_fixture("synthetic", "case_detail_three_party.html")
    return parse_case_detail(html, CASE_INFO)


def _fetch_case_row(db, case_number):
    return db.execute(
        "SELECT case_id, filing_date, case_type, case_status, "
        "first_seen_at, last_seen_at, updated_at "
        "FROM cases WHERE case_number = %s",
        (case_number,),
    ).fetchone()


def _fetch_party_rows(db, case_number):
    return db.execute(
        "SELECT party_ordinal, role, name, address, updated_at "
        "FROM parties WHERE case_number = %s ORDER BY party_ordinal",
        (case_number,),
    ).fetchall()


def test_insert_reports_inserted_and_all_three_timestamps_equal(db):
    case = _load_three_party_case()
    result = upsert_case(db, case)

    assert result.status == "inserted"
    row = _fetch_case_row(db, case.case_number)
    first_seen_at, last_seen_at, updated_at = row[4], row[5], row[6]
    assert first_seen_at == last_seen_at == updated_at


def test_unchanged_rerun_bumps_only_last_seen_at(db):
    case = _load_three_party_case()
    upsert_case(db, case)
    upsert_parties(db, case)

    before_case = _fetch_case_row(db, case.case_number)
    before_parties = _fetch_party_rows(db, case.case_number)

    time.sleep(0.01)  # make any accidental timestamp bump observable

    result = upsert_case(db, case)
    tally = upsert_parties(db, case)

    assert result.status == "unchanged"
    after_case = _fetch_case_row(db, case.case_number)
    assert after_case[0:4] == before_case[0:4]  # case_id/filing_date/type/status unchanged
    assert after_case[6] == before_case[6]  # updated_at unchanged
    assert after_case[5] > before_case[5]  # last_seen_at strictly advanced

    assert tally.inserted == 0
    assert tally.updated == 0
    assert tally.unchanged == len(case.parties)
    assert tally.deleted == 0

    after_parties = _fetch_party_rows(db, case.case_number)
    for before_row, after_row in zip(before_parties, after_parties):
        assert after_row[4] == before_row[4]  # each party's updated_at unchanged


def test_one_field_change_bumps_updated_at_on_exactly_that_case(db):
    case = _load_three_party_case()
    upsert_case(db, case)
    before = _fetch_case_row(db, case.case_number)

    time.sleep(0.01)
    changed = dataclasses.replace(case, case_status="Closed")
    result = upsert_case(db, changed)

    assert result.status == "updated"
    after = _fetch_case_row(db, case.case_number)
    assert after[3] == "Closed"
    assert after[6] > before[6]  # updated_at advanced
    # the other content columns are untouched
    assert after[0] == before[0]
    assert after[1] == before[1]
    assert after[2] == before[2]


def test_one_party_change_reports_updated_only_for_that_party(db):
    case = _load_three_party_case()
    upsert_case(db, case)
    upsert_parties(db, case)
    before_parties = _fetch_party_rows(db, case.case_number)

    time.sleep(0.01)
    mutated = dataclasses.replace(case.parties[1], address="123 NEW ADDRESS LN, CONROE TX 77301")
    changed_case = dataclasses.replace(
        case, parties=[case.parties[0], mutated, case.parties[2]]
    )
    tally = upsert_parties(db, changed_case)

    assert tally.inserted == 0
    assert tally.updated == 1
    assert tally.unchanged == 2
    assert tally.deleted == 0

    after_parties = _fetch_party_rows(db, case.case_number)
    assert after_parties[1][3] == "123 NEW ADDRESS LN, CONROE TX 77301"
    assert after_parties[1][4] > before_parties[1][4]  # only the changed party advances
    assert after_parties[0][4] == before_parties[0][4]
    assert after_parties[2][4] == before_parties[2][4]


def test_party_shrink_from_three_to_two_deletes_orphan_ordinal(db):
    case = _load_three_party_case()
    upsert_case(db, case)
    upsert_parties(db, case)
    assert len(_fetch_party_rows(db, case.case_number)) == 3

    shrunk_case = dataclasses.replace(case, parties=case.parties[:2])
    tally = upsert_parties(db, shrunk_case)

    assert tally.deleted == 1
    remaining = _fetch_party_rows(db, case.case_number)
    assert [row[0] for row in remaining] == [0, 1]
