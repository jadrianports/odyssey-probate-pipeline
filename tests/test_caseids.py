"""Tests for `src/bench/caseids.py` (D-04, TRAN-04/TRAN-13 support).

Runs entirely offline against the committed `tests/fixtures/benchmark_caseids.json`
-- no network, no VPN required (`pytest tests/test_caseids.py -x -q`).
"""

from __future__ import annotations

import json

import pytest

from src.bench.caseids import load_benchmark_caseids
from src.sources.odyssey.errors import OdysseyError
from tests.conftest import fixture_path

_PROVENANCE_KEYS = ("case_ids", "date_range", "captured_at", "count", "filter", "source")


def _committed_payload() -> dict:
    return json.loads(fixture_path("benchmark_caseids.json").read_text(encoding="utf-8"))


def test_load_returns_nonempty_list_of_numeric_ids():
    ids = load_benchmark_caseids()
    assert ids
    assert all(cid.isdigit() for cid in ids)


def test_load_has_no_duplicates_and_preserves_committed_order():
    ids = load_benchmark_caseids()
    assert len(ids) == len(set(ids))
    assert ids == _committed_payload()["case_ids"]


def test_committed_file_carries_provenance():
    payload = _committed_payload()
    for key in _PROVENANCE_KEYS:
        assert key in payload, f"missing provenance key: {key}"
    assert payload["count"] == len(payload["case_ids"])
    assert payload["count"] > 0


def test_every_id_corresponds_to_a_probate_case_number():
    # The pin step (tools/recon_portal.py --pin-caseids) filters to "-P" in
    # the link text before extracting CaseIDs -- the committed filter
    # provenance field records that this filter was applied.
    payload = _committed_payload()
    assert "-P" in payload["filter"]


def test_same_file_and_loader_used_by_benchmark_and_fixture_tests():
    # D-04: "both engines and both the live and replay legs use the same
    # set" is only real if there is one loader and one file -- this test
    # pins that DEFAULT_CASEIDS_PATH resolves to the committed fixture path,
    # not a private copy.
    from src.bench.caseids import DEFAULT_CASEIDS_PATH

    assert DEFAULT_CASEIDS_PATH.resolve() == fixture_path("benchmark_caseids.json").resolve()


def test_missing_file_raises_typed_error_naming_the_file(tmp_path):
    missing = tmp_path / "does_not_exist.json"
    with pytest.raises(OdysseyError) as exc_info:
        load_benchmark_caseids(missing)
    assert str(missing) in str(exc_info.value)


def test_empty_case_ids_raises_typed_error_naming_the_file(tmp_path):
    empty = tmp_path / "empty.json"
    empty.write_text(
        json.dumps(
            {
                "case_ids": [],
                "date_range": {"from": "06/01/2026", "to": "06/30/2026"},
                "captured_at": "2026-07-17T00:00:00Z",
                "count": 0,
                "filter": "-P probate case numbers",
                "source": "test fixture",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(OdysseyError) as exc_info:
        load_benchmark_caseids(empty)
    assert str(empty) in str(exc_info.value)


def test_malformed_json_raises_typed_error_naming_the_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(OdysseyError) as exc_info:
        load_benchmark_caseids(bad)
    assert str(bad) in str(exc_info.value)


def test_non_numeric_id_raises_typed_error(tmp_path):
    bad = tmp_path / "bad_ids.json"
    bad.write_text(
        json.dumps(
            {
                "case_ids": ["123", "abc"],
                "date_range": {"from": "06/01/2026", "to": "06/30/2026"},
                "captured_at": "2026-07-17T00:00:00Z",
                "count": 2,
                "filter": "-P probate case numbers",
                "source": "test fixture",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(OdysseyError, match="non-numeric"):
        load_benchmark_caseids(bad)
