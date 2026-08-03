"""Tests for the anonymized-CSV path (D-08, EVID-03).

Task 1 (this file's first half) covers the two additive seams D-08 needs
before the CLI can exist: the promoted-public `fake_address_for` /
`CONFIDENTIAL_MARKER` in `src/anonymize/anonymizer.py`, and the identity-
by-default `row_transform` parameter on `src/export/csv_writer.py::build_rows`.
Task 2 (this file's second half) covers `tools/anonymized_export.py`'s row
transform and CLI.

Every "real" name/address/date used here is hand-authored and fictional --
matching `tests/test_anonymizer.py`'s own convention -- no captured fixture
and no real person's data appears in this file.
"""

from __future__ import annotations

import pytest

from src.anonymize.anonymizer import CONFIDENTIAL_MARKER, anonymize_html, fake_address_for
from src.export.csv_writer import build_rows

pytestmark_db = pytest.mark.requires_postgres

# --- Task 1: fake_address_for + CONFIDENTIAL_MARKER -----------------------------


def test_fake_address_for_returns_comma_joined_synthetic_address_in_same_shape():
    fake = fake_address_for("123 Real St, Realtown, TX 77301")
    assert isinstance(fake, str)
    assert fake.count(",") == 2
    parts = [p.strip() for p in fake.split(",")]
    assert len(parts) == 3
    street, city, state_zip = parts
    assert street and city
    state, _, zip_code = state_zip.partition(" ")
    assert len(state) == 2
    assert zip_code.isdigit()


def test_fake_address_for_is_deterministic_across_calls():
    a = fake_address_for("123 Real St, Realtown, TX 77301")
    b = fake_address_for("123 Real St, Realtown, TX 77301")
    assert a == b


def test_fake_address_for_empty_input_returns_empty_string():
    assert fake_address_for("") == ""
    assert fake_address_for("   ") == ""


def test_confidential_marker_is_public_and_matches_the_known_literal():
    assert CONFIDENTIAL_MARKER == "** Confidential Address **"


# A single party row, name cell id="PIr11" paired with role id="PIr01" --
# mirrors tests/test_anonymizer.py's own NAME_CELL_TEMPLATE.
_ADDRESS_CELL_HTML = (
    "<table><tr>"
    '<th class="ssTableHeader" id="PIr01">Decedent</th>'
    '<th class="ssTableHeader" id="PIr11">Jordan Realperson</th>'
    "<td></td><td></td><td></td>"
    "</tr>"
    "<tr><td>456 Genuine Ave, Sometown, TX 77302</td></tr>"
    "</table>"
)


def test_queue_address_rename_leaves_anonymize_html_behavior_unchanged():
    """The rename from `_fake_address_for` to `fake_address_for` (and its
    call-site update inside `_queue_address`) must not change what
    `anonymize_html` produces for the same input HTML -- the rename is a
    promotion, not a behavior change."""
    out = anonymize_html(_ADDRESS_CELL_HTML)
    assert "456 Genuine Ave, Sometown, TX 77302" not in out
    expected_fake = fake_address_for("456 Genuine Ave, Sometown, TX 77302")
    assert expected_fake in out


def test_queue_address_still_leaves_confidential_marker_verbatim():
    html = _ADDRESS_CELL_HTML.replace(
        "456 Genuine Ave, Sometown, TX 77302", CONFIDENTIAL_MARKER
    )
    out = anonymize_html(html)
    assert CONFIDENTIAL_MARKER in out


# --- Task 1: build_rows' row_transform seam --------------------------------------


def _seed_case(
    db,
    case_number,
    case_id,
    *,
    filing_date=None,
    prop_street=None,
    prop_city=None,
    prop_state=None,
    prop_zip=None,
    mailing_street=None,
    mailing_city=None,
    mailing_state=None,
    mailing_zip=None,
):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id, filing_date, prop_street, "
            "prop_city, prop_state, prop_zip, mailing_street, mailing_city, "
            "mailing_state, mailing_zip) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                case_number,
                case_id,
                filing_date,
                prop_street,
                prop_city,
                prop_state,
                prop_zip,
                mailing_street,
                mailing_city,
                mailing_state,
                mailing_zip,
            ),
        )
    db.commit()


def _seed_party(
    db,
    case_number,
    ordinal,
    *,
    role="Applicant",
    name="Seeded Party",
    address=None,
    is_confidential=False,
    dod=None,
):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO parties (case_number, party_ordinal, role, name, address, "
            "is_confidential, dod) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (case_number, ordinal, role, name, address, is_confidential, dod),
        )
    db.commit()


def _refresh(pg_pool):
    from src.data.refresh import refresh_crm_export

    assert refresh_crm_export(pg_pool) is True


@pytest.mark.requires_postgres
def test_build_rows_with_no_row_transform_is_byte_identical_to_before(pg_pool, db):
    """D-08's own additive-parameter guarantee: calling `build_rows` with no
    `row_transform` (the DATA-08 golden test's exact call shape) must be
    unaffected by this parameter existing at all."""
    _seed_case(db, "26-99999-P", "9999999", filing_date="06/01/2026")
    _seed_party(db, "26-99999-P", 0, role="Decedent", name="Pat Fixtureperson")
    _refresh(pg_pool)

    implicit = build_rows(pg_pool, "07/2026")
    explicit_none = build_rows(pg_pool, "07/2026", row_transform=None)
    assert implicit == explicit_none


@pytest.mark.requires_postgres
def test_build_rows_applies_row_transform_after_fetch_before_build_row(pg_pool, db):
    _seed_case(db, "26-88888-P", "8888888", filing_date="06/02/2026")
    _seed_party(db, "26-88888-P", 0, role="Decedent", name="Pat Fixtureperson")
    _refresh(pg_pool)

    def _swap_case_number(row: tuple) -> tuple:
        return ("SWAPPED-CASE-NUMBER",) + row[1:]

    rows = build_rows(pg_pool, "07/2026", row_transform=_swap_case_number)
    assert rows
    assert rows[0][0] == "SWAPPED-CASE-NUMBER"


@pytest.mark.requires_postgres
def test_row_transform_wrong_arity_raises_loudly_not_silently(pg_pool, db):
    _seed_case(db, "26-77777-P", "7777777", filing_date="06/03/2026")
    _seed_party(db, "26-77777-P", 0, role="Decedent", name="Pat Fixtureperson")
    _refresh(pg_pool)

    def _drop_a_field(row: tuple) -> tuple:
        return row[:-1]

    with pytest.raises(ValueError):
        build_rows(pg_pool, "07/2026", row_transform=_drop_a_field)
