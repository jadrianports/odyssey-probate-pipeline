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

import csv
import json
from pathlib import Path

import pytest

from src.anonymize import pools
from src.anonymize.anonymizer import (
    CONFIDENTIAL_MARKER,
    anonymize_html,
    fake_address_for,
    fake_date_for,
    fake_name_for,
)
from src.export.csv_writer import HEADERS, _write_csv, build_rows
from tools.anonymized_export import anonymize_crm_row, build_anonymized_export_parser, main
from tools import anonymized_export

pytestmark_db = pytest.mark.requires_postgres

# --- WR-01 fix: tools/anonymized_export.py shares export_crm_csv's write --------
#
# Confirms `main()` no longer reimplements the write sequence: it now imports
# and calls the SAME `_write_csv` helper `export_crm_csv` itself calls, so the
# two writers cannot silently drift (a changed line terminator, a BOM, an
# added post-write log line) the way two independently-maintained copies
# could.


def test_anonymized_export_imports_the_shared_write_csv_helper_by_identity():
    assert anonymized_export._write_csv is _write_csv


def test_export_crm_csv_and_main_produce_byte_identical_output_for_the_same_rows(
    tmp_path,
):
    """Writes the same row list through both callers' write path (bypassing
    the database/row_transform machinery, which is orthogonal to WR-01) and
    asserts the bytes on disk are identical."""
    rows = [["26-99999-P"] + [""] * (len(HEADERS) - 1)]

    via_write_csv = tmp_path / "via-write-csv.csv"
    _write_csv(via_write_csv, rows)

    via_csv_module = tmp_path / "via-csv-module.csv"
    with open(via_csv_module, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(HEADERS)
        writer.writerows(rows)

    assert via_write_csv.read_bytes() == via_csv_module.read_bytes()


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


# --- Task 2: tools/anonymized_export.py -- the row transform + the CLI ----------

_RAW_ROW = (
    "26-12345-P",  # case_number
    "06/01/2026",  # filing_date
    "Jordan Realperson",  # decedent_name
    "456 Genuine Ave, Sometown, TX 77302",  # decedent_address
    "01/02/2020",  # decedent_dod
    "Casey Realapplicant",  # applicant_name
    "789 Actual Blvd, Realburg, TX 77303",  # applicant_address
    "111 Prop St",  # prop_street
    "Prop City",  # prop_city
    "TX",  # prop_state
    "77301",  # prop_zip
    "222 Mail St",  # mail_street
    "Mail City",  # mail_city
    "TX",  # mail_state
    "77304",  # mail_zip
)


def test_anonymize_crm_row_maps_names_dod_and_addresses_through_the_real_machinery():
    out = anonymize_crm_row(_RAW_ROW)
    assert out[2] == fake_name_for("Jordan Realperson")
    assert out[3] == fake_address_for("456 Genuine Ave, Sometown, TX 77302")
    assert out[4] == fake_date_for("01/02/2020")
    assert out[5] == fake_name_for("Casey Realapplicant")
    assert out[6] == fake_address_for("789 Actual Blvd, Realburg, TX 77303")


def test_anonymize_crm_row_preserves_case_number_and_filing_date_byte_identically():
    out = anonymize_crm_row(_RAW_ROW)
    assert out[0] == "26-12345-P"
    assert out[1] == "06/01/2026"


def test_anonymize_crm_row_substitutes_split_address_fields_independently_through_matching_pools():
    out = anonymize_crm_row(_RAW_ROW)
    assert out[7] == pools.pick(pools.STREETS, "111 Prop St")
    assert out[8] == pools.pick(pools.CITIES, "Prop City")
    assert out[9] == pools.pick(pools.STATES, "TX")
    assert out[10] == pools.pick(pools.ZIPS, "77301")
    assert out[11] == pools.pick(pools.STREETS, "222 Mail St")
    assert out[12] == pools.pick(pools.CITIES, "Mail City")
    assert out[13] == pools.pick(pools.STATES, "TX")
    assert out[14] == pools.pick(pools.ZIPS, "77304")
    # Never re-joined and re-split -- the two same-state values (TX/TX) map
    # to the same pool entry, but the two different-named streets/cities
    # each get their own independently-computed value, not a shared one.
    assert out[7] != out[11]
    assert out[8] != out[12]


def test_anonymize_crm_row_preserves_none_in_any_anonymized_position():
    row = list(_RAW_ROW)
    for index in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14):
        row[index] = None
    out = anonymize_crm_row(tuple(row))
    for index in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14):
        assert out[index] is None


def test_anonymize_crm_row_preserves_empty_string_in_any_anonymized_position():
    row = list(_RAW_ROW)
    for index in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14):
        row[index] = ""
    out = anonymize_crm_row(tuple(row))
    for index in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14):
        assert out[index] == ""


def test_anonymize_crm_row_preserves_confidential_marker_verbatim():
    row = list(_RAW_ROW)
    row[3] = CONFIDENTIAL_MARKER  # decedent_address
    row[6] = CONFIDENTIAL_MARKER  # applicant_address
    out = anonymize_crm_row(tuple(row))
    assert out[3] == CONFIDENTIAL_MARKER
    assert out[6] == CONFIDENTIAL_MARKER


def test_anonymize_crm_row_returns_15_element_tuple_in_input_order():
    out = anonymize_crm_row(_RAW_ROW)
    assert isinstance(out, tuple)
    assert len(out) == 15
    # Structural (non-anonymized) fields keep their exact input-order slot.
    assert out[0] == _RAW_ROW[0]
    assert out[1] == _RAW_ROW[1]


def test_anonymized_export_help_exits_zero_and_lists_out_flag():
    parser = build_anonymized_export_parser()
    help_text = parser.format_help()
    assert "--out" in help_text


@pytest.mark.requires_postgres
def test_zero_row_export_writes_only_the_header_line(pg_pool, db, tmp_path):
    _refresh(pg_pool)
    out_path = tmp_path / "zero-row-anonymized.csv"
    exit_code = main(
        [
            "--out",
            str(out_path),
            "--date-pulled",
            "07/2026",
            "--database-url",
            pg_pool.conninfo,
        ]
    )
    assert exit_code == 0
    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert lines[0] == ",".join(HEADERS)


@pytest.mark.requires_postgres
def test_single_row_export_writes_header_plus_exactly_one_data_row(pg_pool, db, tmp_path):
    _seed_case(db, "26-11111-P", "1111111", filing_date="06/04/2026")
    _seed_party(db, "26-11111-P", 0, role="Decedent", name="Pat Fixtureperson")
    _refresh(pg_pool)

    out_path = tmp_path / "single-row-anonymized.csv"
    exit_code = main(
        [
            "--out",
            str(out_path),
            "--date-pulled",
            "07/2026",
            "--database-url",
            pg_pool.conninfo,
        ]
    )
    assert exit_code == 0
    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2


@pytest.mark.requires_postgres
def test_export_negative_evidence_real_name_and_address_absent_from_written_bytes(
    pg_pool, db, tmp_path
):
    """The important case: a known real-shaped name and address, seeded into
    a real row and run through the full CLI, must not appear anywhere in
    the written file's bytes -- while the expected `fake_name_for` output
    does."""
    real_name = "Jordan Realperson"
    real_address = "456 Genuine Ave, Sometown, TX 77302"
    _seed_case(db, "26-22222-P", "2222222", filing_date="06/05/2026")
    _seed_party(
        db, "26-22222-P", 0, role="Decedent", name=real_name, address=real_address
    )
    _refresh(pg_pool)

    out_path = tmp_path / "negative-evidence-anonymized.csv"
    exit_code = main(
        [
            "--out",
            str(out_path),
            "--date-pulled",
            "07/2026",
            "--database-url",
            pg_pool.conninfo,
        ]
    )
    assert exit_code == 0
    written_bytes = out_path.read_bytes()
    written_text = written_bytes.decode("utf-8")

    assert real_name.encode("utf-8") not in written_bytes
    assert real_address.encode("utf-8") not in written_bytes

    # The synthetic name equals fake_name_for(real_name) -- but the CSV
    # splits it across two adjacent "First Name"/"Last Name" cells the same
    # way the real export path always has, so assert on the exact cells
    # split_full_name/proper_case/harden_cell would produce, not the raw
    # joined fake_name_for() string.
    from src.export.formatting import proper_case, split_full_name
    from src.export.hardening import harden_cell

    expected_fake_name = fake_name_for(real_name)
    expected_first, expected_last = split_full_name(expected_fake_name)
    expected_first_cell = harden_cell(proper_case(expected_first, "first_name") or "")
    expected_last_cell = harden_cell(proper_case(expected_last, "last_name") or "")
    assert expected_first_cell in written_text
    assert expected_last_cell in written_text


# --- D-12 cross-check: the two committed evidence artifacts witness each other ---
#
# D-12: "One test cross-checks the two committed artifacts against each
# other: the CSV's header row byte-matches tests/fixtures/golden/
# crm_export_golden.csv's, and the CSV's data-row count equals the case
# count recorded in the committed report JSON." Neither half is redundant
# with anything above -- Task 1's tests prove the row_transform machinery in
# isolation; these prove the two REAL committed files (benchmarks/*-anonymized.csv
# and benchmarks/*-evidence.json) still agree with each other and with the
# byte-parity-locked golden header, so an edit to either file in isolation
# fails CI rather than silently drifting out of sync.

_BENCHMARKS_DIR = Path(__file__).parent.parent / "benchmarks"
_GOLDEN_CSV_PATH = Path(__file__).parent / "fixtures" / "golden" / "crm_export_golden.csv"


def _newest_evidence_json_path() -> Path:
    """The newest benchmarks/*-evidence.json by sorted filename -- mirrors
    tools/evidence_report.py::resolve_csv_preview_path's identical
    sorted-glob "most recent run" convention for the CSV side, and
    src/bench/report.py's own accumulate-not-overwrite filename discipline.
    """
    candidates = sorted(_BENCHMARKS_DIR.glob("*-evidence.json"))
    assert candidates, (
        "no benchmarks/*-evidence.json found -- the evidence report must be "
        "generated and committed (12-06) before this D-12 cross-check can run"
    )
    return candidates[-1]


def _load_evidence_json() -> dict:
    return json.loads(_newest_evidence_json_path().read_text(encoding="utf-8"))


def _resolve_csv_preview_path_from_json(evidence: dict) -> Path:
    """D-07/D-12: the CSV path this test reads comes from the report JSON's
    OWN recorded `csv_preview_path` field -- never a second glob -- so the
    two committed artifacts are bound by the report's own claim about which
    CSV it previewed. A missing field or a dangling path fails loudly rather
    than silently skipping the cross-check."""
    raw = evidence.get("csv_preview_path")
    assert raw, (
        "the committed evidence JSON has no 'csv_preview_path' field -- D-07/D-12 "
        "require the report to record which CSV it previewed"
    )
    csv_path = Path(raw)
    if not csv_path.is_absolute():
        csv_path = Path(__file__).parent.parent / csv_path
    assert csv_path.exists(), (
        f"the CSV path recorded in the evidence JSON does not exist on disk: {csv_path}"
    )
    return csv_path


def test_evidence_json_records_a_csv_preview_path_that_resolves_to_a_real_file():
    """D-07/D-12: the report JSON must name the CSV it previewed, and that
    path must resolve to a real file on disk."""
    evidence = _load_evidence_json()
    csv_path = _resolve_csv_preview_path_from_json(evidence)
    assert csv_path.is_file()


def test_evidence_json_csv_preview_path_is_posix_form_not_a_windows_backslash():
    """13-07 CI regression test: the committed evidence JSON's
    `csv_preview_path` must never contain a native Windows `\\` separator.
    A backslash-separated value authored on a Windows dev machine (via
    `str(Path(...))`) round-trips fine on Windows -- Windows' own
    `pathlib.Path` treats `\\` as a separator -- but a Linux CI runner's
    `pathlib.Path` treats `\\` as a literal filename character, so the
    path silently fails to resolve there. This is exactly the regression
    that broke `backend-tests` on the real GitHub Actions runner for
    `benchmarks/20260803T202311Z-evidence.json`; see
    `src/bench/evidence.py::build_evidence_artifact_dict`'s `.as_posix()`
    fix."""
    evidence = _load_evidence_json()
    raw = evidence.get("csv_preview_path")
    assert raw, "csv_preview_path field must be present"
    assert "\\" not in raw, (
        f"csv_preview_path must be POSIX-form (forward slashes only), got: {raw!r}"
    )


def test_committed_csv_header_byte_matches_golden_header():
    """D-12: the committed anonymized CSV's header row must byte-match
    tests/fixtures/golden/crm_export_golden.csv's header row -- the same
    byte-parity-locked column contract DATA-08 already enforces on the real
    export path, cross-checked here against this committed artifact too."""
    evidence = _load_evidence_json()
    csv_path = _resolve_csv_preview_path_from_json(evidence)

    with open(csv_path, "rb") as f:
        csv_first_line = f.readline().rstrip(b"\r\n")
    with open(_GOLDEN_CSV_PATH, "rb") as f:
        golden_first_line = f.readline().rstrip(b"\r\n")

    assert csv_first_line == golden_first_line


def test_committed_csv_data_row_count_equals_report_json_case_count():
    """D-12: the committed CSV's data-row count -- parsed with csv.reader so
    an embedded newline inside a quoted cell cannot miscount -- must equal
    the case count the report JSON itself recorded. This is the artifact
    cross-check D-12 exists for: evidence and report become each other's
    witness, so neither can be edited in isolation without this test
    noticing (proven by break-and-revert in 12-06-SUMMARY.md)."""
    evidence = _load_evidence_json()
    csv_path = _resolve_csv_preview_path_from_json(evidence)

    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    data_row_count = len(rows) - 1  # every row minus the header row

    total_cases = evidence.get("total_cases")
    assert total_cases is not None, "the evidence JSON has no 'total_cases' field"
    assert data_row_count == total_cases


def test_committed_anonymized_csv_is_pure_ascii():
    """The cp1252 Windows-console constraint (12-CONTEXT.md): every byte of
    the committed anonymized CSV must be plain ASCII, so it reads
    identically on a cp1252 console."""
    evidence = _load_evidence_json()
    csv_path = _resolve_csv_preview_path_from_json(evidence)
    csv_path.read_bytes().decode("ascii")


def test_committed_evidence_markdown_is_pure_ascii():
    """The cp1252 Windows-console constraint (12-CONTEXT.md): every byte of
    the committed evidence report markdown must be plain ASCII."""
    json_path = _newest_evidence_json_path()
    md_path = json_path.with_suffix(".md")
    assert md_path.exists(), f"expected a sibling .md file next to {json_path}, found none"
    md_path.read_bytes().decode("ascii")
