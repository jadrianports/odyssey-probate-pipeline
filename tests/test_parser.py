"""Tests for the shared bs4 parser (TRAN-05, TRAN-08, ROADMAP Success Criteria 3 & 4).

`test_three_party_case` is the VALIDATION.md-pinned test name for TRAN-05.
"""

from __future__ import annotations

import logging

import pytest

from src.sources.odyssey import metrics
from src.sources.odyssey.errors import ParserDriftError
from src.sources.odyssey.parser import _parse_name, parse_case_detail
from tests.conftest import load_fixture

CASE_INFO = {
    "case_id": "CID-1001",
    "case_number": "26-00001-P",
    "case_status": "Open",
}


def test_three_party_case():
    html = load_fixture("synthetic", "case_detail_three_party.html")
    case = parse_case_detail(html, CASE_INFO)
    assert len(case.parties) == 3
    assert [p.role for p in case.parties] == ["Applicant", "Decedent", "Other/Unknown"]


def test_other_unknown_role_string_stored_verbatim_with_slash():
    html = load_fixture("synthetic", "case_detail_three_party.html")
    case = parse_case_detail(html, CASE_INFO)
    other = case.parties[2]
    assert other.role == "Other/Unknown"
    assert "/" in other.role


def test_three_party_case_metadata_and_field_values():
    html = load_fixture("synthetic", "case_detail_three_party.html")
    case = parse_case_detail(html, CASE_INFO)
    assert case.filing_date == "06/01/2026"
    assert case.case_type == "Probate - Dependent Administration"

    applicant, decedent, other = case.parties
    assert applicant.attorney == "Al T. Attorney"
    assert applicant.attorney_phone == "555-201-0199"
    assert applicant.address == "100 Fixture Ln, Faketown TX 77000"

    assert decedent.gender == "Female"
    assert decedent.dod == "03/14/2019"
    # \xa0 inside the address cell must become a plain space, and internal
    # whitespace collapses -- matching the legacy address cleaner exactly.
    assert decedent.address == "200 Fixture Ln, Faketown TX 77001"
    assert "\xa0" not in decedent.address

    assert other.address == "300 Fixture Ln, Faketown TX 77002"


def test_duplicate_role_both_kept():
    html = """
    <table>
      <tr><th class="ssTableHeaderLabel">Date Filed:</th><td>06/03/2026</td></tr>
      <tr>
        <th class="ssTableHeader" id="PIr01">Applicant</th>
        <th class="ssTableHeader" id="PIr11">SAMPLEPERSON, ZETA</th>
        <td></td><td></td><td></td>
      </tr>
      <tr><td>400 Fixture Ln, Faketown TX 77003</td></tr>
      <tr>
        <th class="ssTableHeader" id="PIr02">Applicant</th>
        <th class="ssTableHeader" id="PIr12">SAMPLEPERSON, ETA</th>
        <td></td><td></td><td></td>
      </tr>
      <tr><td>500 Fixture Ln, Faketown TX 77004</td></tr>
    </table>
    """
    case_info = {"case_id": "CID-1002", "case_number": "26-00002-P"}
    case = parse_case_detail(html, case_info)
    applicants = [p for p in case.parties if p.role == "Applicant"]
    assert len(applicants) == 2
    assert applicants[0].name != applicants[1].name


def test_confidential_and_absent_address_states():
    html = load_fixture("synthetic", "case_detail_confidential.html")
    case_info = {"case_id": "CID-1003", "case_number": "26-00003-P"}
    case = parse_case_detail(html, case_info)
    assert len(case.parties) == 2

    confidential_party = next(p for p in case.parties if p.is_confidential)
    assert confidential_party.address == "** Confidential Address **"

    absent_party = next(p for p in case.parties if not p.is_confidential)
    assert absent_party.address is None


def test_drifted_page_raises_parser_drift_error():
    html = load_fixture("synthetic", "case_detail_drifted.html")
    case_info = {"case_id": "CID-1004", "case_number": "26-00004-P"}
    with pytest.raises(ParserDriftError):
        parse_case_detail(html, case_info)


def test_fallback_invocation_emits_one_warn_and_increments_counter(caplog):
    """A page where the PIr0X/PIr1X id pairing has broken down for a role
    header (role id present, but the paired name id is missing) still has
    the structural anchor (an id^='PIr0' header exists) -- the fallback's
    broader plain-text scan can recover the name from the un-id'd header
    next to it, letting the case validate.
    """
    html = """
    <table>
      <tr><th class="ssTableHeaderLabel">Date Filed:</th><td>06/05/2026</td></tr>
      <tr>
        <th class="ssTableHeader" id="PIr01">Applicant</th>
        <th class="ssTableHeader">SAMPLEPERSON, THETA</th>
        <td></td><td></td><td></td>
      </tr>
      <tr><td>600 Fixture Ln, Faketown TX 77005</td></tr>
    </table>
    """
    case_info = {"case_id": "CID-1005", "case_number": "26-00005-P"}

    metrics.reset()
    with caplog.at_level(logging.WARNING):
        case = parse_case_detail(html, case_info)

    assert len(case.parties) == 1
    assert case.parties[0].role == "Applicant"

    warn_records = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warn_records) == 1
    assert "CID-1005" in warn_records[0].getMessage()
    assert metrics.snapshot()["fallback_hits"] == 1


def test_parsing_same_fixture_twice_yields_equal_party_ordering():
    html = load_fixture("synthetic", "case_detail_three_party.html")
    first = parse_case_detail(html, CASE_INFO)
    second = parse_case_detail(html, CASE_INFO)
    assert [p.role for p in first.parties] == [p.role for p in second.parties]


def test_parse_name_matches_legacy_byte_for_byte():
    assert _parse_name("SMITH, JOHN Also Known As JOHNNY") == ("JOHN", "SMITH")


def test_parse_name_standard_format():
    assert _parse_name("JANE DOE") == ("JANE", "DOE")


def test_ci_scan_reports_zero_findings_over_synthetic_fixtures():
    """FIX-03's CI scan must find zero real-PII patterns in these hand-built,
    provably-synthetic fixtures. Skipped when the anonymizer module (Plan 03,
    a separate parallel plan) has not been merged into this checkout yet --
    the scan is exercised directly via `python -m src.anonymize.ci_scan` in
    this plan's <verify> block once Plan 03 lands.
    """
    ci_scan = pytest.importorskip(
        "src.anonymize.ci_scan",
        reason="src/anonymize/ci_scan.py is owned by Plan 03 (parallel wave)",
    )
    result = ci_scan.scan_directory("tests/fixtures/synthetic")
    assert result == [] or result is None or not result
