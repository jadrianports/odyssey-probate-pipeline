"""MV pivot round-trip proof (DATA-06 + DATA-01, 02-05-PLAN.md Task 3).

Parties are inserted directly (raw `cases`/`parties` INSERTs, not through
`upsert_case`/`upsert_parties`) so this test isolates the MV's own SQL from
the upsert layer, which `tests/test_upsert_idempotency.py` and
`tests/test_upsert_completeness_guard.py` already cover.

Legacy's role->slot rule (`montgomery_probate_odyssey_mctx_org.py:654-670`,
`_extract_parties`) picks the LAST applicant/decedent in document order and
silently drops any third role. `migrations/0004_create_crm_export_mv.sql`
encodes the exact same rule in SQL (`role_slots` + `DISTINCT ON ... ORDER BY
party_ordinal DESC`); these tests assert the MV's output against that rule
while separately confirming every party -- including a role that matches
neither slot ("Other/Unknown") -- survives, unabridged, in the base
`parties` table (DATA-01's "store everything" half of the round-trip).
"""

from __future__ import annotations

import pytest

from src.data.refresh import refresh_crm_export

pytestmark = pytest.mark.requires_postgres


def _insert_case(db, case_number: str, case_id: str) -> None:
    db.execute(
        "INSERT INTO cases (case_number, case_id, filing_date, case_type, case_status) "
        "VALUES (%s, %s, %s, %s, %s)",
        (case_number, case_id, "01/01/2026", "Probate", "Open"),
    )


def _insert_party(
    db,
    case_number: str,
    ordinal: int,
    role: str,
    name: str,
    address: str | None = None,
    dod: str | None = None,
) -> None:
    db.execute(
        "INSERT INTO parties (case_number, party_ordinal, role, name, address, dod) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (case_number, ordinal, role, name, address, dod),
    )


def _fetch_crm_row(db, case_number: str):
    return db.execute(
        "SELECT decedent_name, decedent_address, decedent_dod, applicant_name, applicant_address "
        "FROM crm_export WHERE case_number = %s",
        (case_number,),
    ).fetchone()


def test_stores_all_n_parties(db, pg_pool):
    """A 3-party case (incl. Other/Unknown) stores all 3 in `parties`, yet
    `crm_export` shows exactly one decedent slot and one applicant slot, and
    drops the Other/Unknown row from the flat columns (DATA-01 + DATA-06)."""
    case_number = "26-95001-P"
    _insert_case(db, case_number, "CID-95001")
    _insert_party(db, case_number, 0, "Decedent", "Jane Doe", "1 MAIN ST, CONROE TX 77301", "01/01/2025")
    _insert_party(db, case_number, 1, "Applicant", "John Doe", "2 MAIN ST, CONROE TX 77301")
    _insert_party(db, case_number, 2, "Other/Unknown", "Some Attorney", "3 MAIN ST, CONROE TX 77301")
    db.commit()

    all_parties = db.execute(
        "SELECT role FROM parties WHERE case_number = %s ORDER BY party_ordinal", (case_number,)
    ).fetchall()
    assert [row[0] for row in all_parties] == ["Decedent", "Applicant", "Other/Unknown"]

    assert refresh_crm_export(pg_pool) is True

    decedent_name, decedent_address, decedent_dod, applicant_name, applicant_address = _fetch_crm_row(
        db, case_number
    )
    assert decedent_name == "Jane Doe"
    assert decedent_address == "1 MAIN ST, CONROE TX 77301"
    assert decedent_dod == "01/01/2025"
    assert applicant_name == "John Doe"
    assert applicant_address == "2 MAIN ST, CONROE TX 77301"

    # the Other/Unknown party is stored but never surfaces in the flat CRM
    # columns -- only decedent_name/applicant_name are exposed by the view.
    row_count = db.execute(
        "SELECT count(*) FROM crm_export WHERE case_number = %s", (case_number,)
    ).fetchone()[0]
    assert row_count == 1  # one row per case -- the LEFT JOINs never fan out


def test_n_equals_2_round_trip(db, pg_pool):
    """One applicant + one decedent (N=2) map correctly to the flat columns."""
    case_number = "26-95002-P"
    _insert_case(db, case_number, "CID-95002")
    _insert_party(db, case_number, 0, "Decedent", "Alice Smith", "10 OAK ST, CONROE TX 77301", "02/02/2025")
    _insert_party(db, case_number, 1, "Applicant", "Bob Smith", "11 OAK ST, CONROE TX 77301")
    db.commit()

    assert refresh_crm_export(pg_pool) is True

    decedent_name, _, decedent_dod, applicant_name, _ = _fetch_crm_row(db, case_number)
    assert decedent_name == "Alice Smith"
    assert decedent_dod == "02/02/2025"
    assert applicant_name == "Bob Smith"


def test_n_equals_3_two_applicants_last_ordinal_wins(db, pg_pool):
    """With two applicants, the higher-ordinal (last-in-document-order) one
    wins the applicant slot -- D-03 last-match-wins."""
    case_number = "26-95003-P"
    _insert_case(db, case_number, "CID-95003")
    _insert_party(db, case_number, 0, "Decedent", "Carol Jones", "20 ELM ST, CONROE TX 77301")
    _insert_party(db, case_number, 1, "Applicant", "First Applicant")
    _insert_party(db, case_number, 2, "Petitioner", "Second Applicant")  # "petitioner" also maps to applicant slot
    db.commit()

    assert refresh_crm_export(pg_pool) is True

    decedent_name, _, _, applicant_name, _ = _fetch_crm_row(db, case_number)
    assert decedent_name == "Carol Jones"
    assert applicant_name == "Second Applicant"  # last in document order (ordinal 2) wins


def test_only_other_unknown_party_yields_null_slots_but_case_row_survives(db, pg_pool):
    """A case whose only party is Other/Unknown produces NULL decedent/
    applicant slots but still appears as a `crm_export` row -- the party is
    stored, just not projected."""
    case_number = "26-95004-P"
    _insert_case(db, case_number, "CID-95004")
    _insert_party(db, case_number, 0, "Other/Unknown", "Mystery Person")
    db.commit()

    assert refresh_crm_export(pg_pool) is True

    stored_parties = db.execute(
        "SELECT count(*) FROM parties WHERE case_number = %s", (case_number,)
    ).fetchone()[0]
    assert stored_parties == 1

    decedent_name, _, _, applicant_name, _ = _fetch_crm_row(db, case_number)
    assert decedent_name is None
    assert applicant_name is None
