"""Tests for `tools/canary_pins.py` (Phase 11 CNRY-01, D-02).

Runs entirely offline against the committed `tools/canary_pins.json` and
files built in `tmp_path` -- no network, no VPN, no Postgres required
(`pytest tests/test_canary_pins.py -q`). No marker decorator applied
anywhere in this module: it must run in CI's default selection.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.sources.odyssey.errors import OdysseyError
from tools.canary_pins import DEFAULT_PINS_PATH, CanaryPins, load_canary_pins


def _valid_payload(**overrides) -> dict:
    payload = {
        "note": "test fixture",
        "derived_from": "test",
        "derived_at": "2026-08-01T00:00:00Z",
        "warmup_date_range": ["06/01/2026", "06/02/2026"],
        "warmup_row_count": 13,
        "case_ids": ["1234567", "7654321"],
        "properties": {
            "confidential_address": None,
            "absent_address": "1234567",
            "three_or_more_parties": "1234567",
            "parsed_dod": "1234567",
            "non_decedent_case_type": "7654321",
        },
        "known_gaps": ["confidential_address: not present in the test fixture"],
    }
    payload.update(overrides)
    return payload


def _write(tmp_path: Path, payload: dict) -> Path:
    target = tmp_path / "pins.json"
    target.write_text(json.dumps(payload), encoding="utf-8")
    return target


def test_well_formed_file_loads_into_frozen_dataclass(tmp_path):
    target = _write(tmp_path, _valid_payload())
    pins = load_canary_pins(target)

    assert isinstance(pins, CanaryPins)
    assert pins.case_ids == ("1234567", "7654321")
    assert pins.warmup_date_range == ("06/01/2026", "06/02/2026")
    assert pins.warmup_row_count == 13
    assert pins.properties["absent_address"] == "1234567"
    assert pins.known_gaps == ("confidential_address: not present in the test fixture",)

    # Frozen: assigning to a field must raise.
    with pytest.raises(Exception):  # noqa: B017 - dataclasses.FrozenInstanceError, exact type not load-bearing here
        pins.case_ids = ("0",)  # type: ignore[misc]


def test_missing_file_raises_typed_error_naming_the_path(tmp_path):
    missing = tmp_path / "does_not_exist.json"
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(missing)
    assert str(missing) in str(exc_info.value)


def test_unparseable_json_raises_typed_error_naming_the_path(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(bad)
    assert str(bad) in str(exc_info.value)


def test_absent_case_ids_raises_typed_error_naming_field(tmp_path):
    payload = _valid_payload()
    del payload["case_ids"]
    target = _write(tmp_path, payload)
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(target)
    message = str(exc_info.value)
    assert str(target) in message
    assert "case_ids" in message


def test_empty_case_ids_raises_typed_error_naming_field(tmp_path):
    target = _write(tmp_path, _valid_payload(case_ids=[]))
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(target)
    message = str(exc_info.value)
    assert str(target) in message
    assert "case_ids" in message


def test_non_numeric_case_id_raises_typed_error_listing_offenders(tmp_path):
    target = _write(tmp_path, _valid_payload(case_ids=["1234567", "abc123", "not-a-number"]))
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(target)
    message = str(exc_info.value)
    assert "abc123" in message
    assert "not-a-number" in message


def test_duplicate_case_id_raises_typed_error_listing_duplicates(tmp_path):
    target = _write(tmp_path, _valid_payload(case_ids=["1234567", "1234567", "7654321"]))
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(target)
    assert "1234567" in str(exc_info.value)


def test_absent_warmup_date_range_raises_typed_error(tmp_path):
    payload = _valid_payload()
    del payload["warmup_date_range"]
    target = _write(tmp_path, payload)
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(target)
    message = str(exc_info.value)
    assert "warmup_date_range" in message
    assert "MM/DD/YYYY" in message


def test_wrong_length_warmup_date_range_raises_typed_error(tmp_path):
    target = _write(tmp_path, _valid_payload(warmup_date_range=["06/01/2026"]))
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(target)
    message = str(exc_info.value)
    assert "warmup_date_range" in message
    assert "MM/DD/YYYY" in message


def test_wrong_format_warmup_date_range_raises_typed_error(tmp_path):
    target = _write(tmp_path, _valid_payload(warmup_date_range=["2026-06-01", "2026-06-02"]))
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(target)
    message = str(exc_info.value)
    assert "warmup_date_range" in message
    assert "MM/DD/YYYY" in message


def test_property_value_not_in_case_ids_raises_typed_error(tmp_path):
    payload = _valid_payload()
    payload["properties"]["absent_address"] = "9999999"  # not in case_ids
    target = _write(tmp_path, payload)
    with pytest.raises(OdysseyError) as exc_info:
        load_canary_pins(target)
    message = str(exc_info.value)
    assert "9999999" in message
    assert "properties" in message


def test_loading_real_committed_file_succeeds_and_is_self_consistent():
    pins = load_canary_pins()
    assert pins.case_ids
    assert all(cid.isdigit() for cid in pins.case_ids)
    assert set(pins.properties.values()) <= set(pins.case_ids)
    assert len(pins.warmup_date_range) == 2
    assert 0 < pins.warmup_row_count < 200


def test_default_pins_path_resolves_to_the_committed_file():
    assert DEFAULT_PINS_PATH.name == "canary_pins.json"
    assert DEFAULT_PINS_PATH.parent.name == "tools"
    assert DEFAULT_PINS_PATH.exists()
