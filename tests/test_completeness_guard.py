"""Tests for the type-level completeness guard (D-14...D-19, TRAN-05/TRAN-08).

These tests exercise `validate()` directly with hand-built `raw` dicts whose
`parties` are already-constructed `Party` instances — this task does not
depend on the bs4 parser (Plan 04 Task 2 builds that on top of this guard).
"""

from __future__ import annotations

import dataclasses

import pytest

from src.sources.odyssey.errors import IncompleteCaseError, ParserDriftError
from src.validation.completeness import Party, ValidatedCase, validate

# A page with the two structural anchors D-14 requires: at least one
# th.ssTableHeader[id^='PIr0'] role header and at least one
# th.ssTableHeaderLabel cell.
ANCHORED_HTML = """
<table>
  <tr><th class="ssTableHeaderLabel">Date Filed:</th><td>06/01/2026</td></tr>
  <tr>
    <th class="ssTableHeader" id="PIr01">Applicant</th>
    <th class="ssTableHeader" id="PIr11">DOE, JANE</th>
  </tr>
</table>
"""

NO_ANCHORS_HTML = "<html><body><p>Login required.</p></body></html>"


def _party(**overrides: object) -> Party:
    defaults: dict[str, object] = {
        "role": "Applicant",
        "name": "Jane Doe",
        "address": None,
        "is_confidential": False,
        "gender": None,
        "dod": None,
        "attorney": None,
        "attorney_phone": None,
    }
    defaults.update(overrides)
    return Party(**defaults)  # type: ignore[arg-type]


def test_no_anchors_raises_parser_drift_regardless_of_field_values():
    raw = {"case_id": "C-1", "parties": [_party()]}
    with pytest.raises(ParserDriftError) as excinfo:
        validate(NO_ANCHORS_HTML, raw)
    assert excinfo.value.case_id == "C-1"


def test_anchor_check_runs_before_field_manifest_check():
    """No anchors AND no parties -> ParserDriftError, never IncompleteCaseError."""
    raw = {"case_id": "C-2", "parties": []}
    with pytest.raises(ParserDriftError):
        validate(NO_ANCHORS_HTML, raw)


def test_anchors_present_zero_parties_raises_incomplete_case_error():
    raw = {"case_id": "C-3", "parties": []}
    with pytest.raises(IncompleteCaseError) as excinfo:
        validate(ANCHORED_HTML, raw)
    assert excinfo.value.case_id == "C-3"


def test_one_role_bearing_party_validates():
    party = _party(role="Applicant")
    raw = {
        "case_id": "C-4",
        "case_number": "26-00001-P",
        "filing_date": "06/01/2026",
        "case_type": "Probate",
        "case_status": "Open",
        "parties": [party],
    }
    case = validate(ANCHORED_HTML, raw)
    assert isinstance(case, ValidatedCase)
    assert case.parties == [party]


def test_party_with_every_other_field_empty_validates():
    """Structure present + value absent = true absence, not a parse failure."""
    party = _party(
        role="Applicant",
        name="",
        address=None,
        gender=None,
        dod=None,
        attorney=None,
        attorney_phone=None,
    )
    raw = {"case_id": "C-5", "parties": [party]}
    case = validate(ANCHORED_HTML, raw)
    assert case.parties[0].address is None
    assert case.parties[0].name == ""


def test_raise_means_no_validated_case_is_constructed():
    with pytest.raises(ParserDriftError):
        validate(NO_ANCHORS_HTML, {"case_id": "C-6", "parties": []})


def test_other_unknown_party_without_decedent_validates():
    party = _party(role="Other/Unknown", name="John Roe")
    raw = {"case_id": "C-7", "parties": [party]}
    case = validate(ANCHORED_HTML, raw)
    assert case.parties[0].role == "Other/Unknown"


def test_address_is_three_valued_and_distinguishable():
    absent = _party(role="Applicant", address=None, is_confidential=False)
    confidential = _party(
        role="Decedent", address="** Confidential Address **", is_confidential=True
    )
    present = _party(role="Other/Unknown", address="123 Main St", is_confidential=False)
    assert absent.address is None and absent.is_confidential is False
    assert confidential.is_confidential is True
    assert confidential.address == "** Confidential Address **"
    assert present.address == "123 Main St" and present.is_confidential is False


def test_party_is_frozen():
    party = _party()
    with pytest.raises(dataclasses.FrozenInstanceError):
        party.role = "Decedent"  # type: ignore[misc]


def test_validated_case_is_frozen():
    case = validate(ANCHORED_HTML, {"case_id": "C-8", "parties": [_party()]})
    with pytest.raises(dataclasses.FrozenInstanceError):
        case.case_id = "other"  # type: ignore[misc]


def test_dataclasses_replace_works_on_party():
    party = _party(name="A")
    replaced = dataclasses.replace(party, name="B")
    assert replaced.name == "B"
    assert party.name == "A"


def test_parties_preserve_construction_order():
    parties = [
        _party(role="Applicant", name="A"),
        _party(role="Decedent", name="B"),
        _party(role="Other/Unknown", name="C"),
    ]
    raw = {"case_id": "C-9", "parties": parties}
    case = validate(ANCHORED_HTML, raw)
    assert [p.role for p in case.parties] == ["Applicant", "Decedent", "Other/Unknown"]
