"""Network-free tests for `tools/parse_drift_canary.py`'s decision core
(11-06: D-01, D-04, D-05, CNRY-01/02).

No `live`, `requires_postgres` or `requires_redis` marker -- every test
here runs in CI with no network and no services
(`pytest tests/test_parse_drift_canary.py -q`). Every check function under
test takes its dependencies (`source`, `parse_fn`, `validate_fn`) as
parameters, so a fake stands in for the real `HttpxOdysseySource`/parser
with zero monkeypatching of module internals -- mirrors
`tests/test_live_preflight.py`'s own style.
"""

from __future__ import annotations

import re

import pytest

from src.sources.odyssey import contract
from src.sources.odyssey.errors import (
    AuthExpiredError,
    BlockedError,
    SessionUnauthorizedError,
)
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC
from src.throttle.redis_bucket import RedisTokenBucket
from src.validation.completeness import Party, ValidatedCase
from tests.conftest import HAPPY_PATH_DIR, SCENARIOS_DIR
from tools.parse_drift_canary import (
    EXIT_CLEAN,
    EXIT_DRIFT,
    EXIT_INCONCLUSIVE,
    build_odyssey_throttle,
    check_pinned_details,
    check_search_form,
    decide_verdict,
)

_NODESELECT_HTML = (HAPPY_PATH_DIR / "nodeselect_99d9802a977f.html").read_text(encoding="utf-8")
_HEALTHY_DETAIL_HTML = (HAPPY_PATH_DIR / "detail_007673af80c1.html").read_text(encoding="utf-8")
_DRIFT_DETAIL_HTML = (SCENARIOS_DIR / "parser_drift_detail.html").read_text(encoding="utf-8")


class _FakeRedisClient:
    """A `register_script`-only stand-in -- enough for `RedisTokenBucket.__init__`,
    never opens a real connection. Mirrors `tests/test_live_preflight.py`'s
    own `_FakeRedisClient`.
    """

    def register_script(self, script: str):
        return lambda keys, args: "0"


class _SearchOnlySource:
    """Fake source for `check_search_form`: `fetch_search` returns a fixed
    HTML body or raises a configured error. Records call count.
    """

    def __init__(self, *, html: str = "", error: Exception | None = None) -> None:
        self._html = html
        self._error = error
        self.calls = 0

    def fetch_search(self, date_from: str, date_to: str) -> str:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._html


class _DetailSource:
    """Fake source for `check_pinned_details`: `fetch_detail` returns
    per-case HTML from `detail_by_case_id`, or raises a per-case error from
    `detail_errors`. Every call recorded in `calls`, in order.
    """

    def __init__(
        self,
        *,
        detail_by_case_id: dict[str, str] | None = None,
        detail_errors: dict[str, Exception] | None = None,
    ) -> None:
        self._detail_by_case_id = detail_by_case_id or {}
        self._detail_errors = detail_errors or {}
        self.calls: list[str] = []

    def fetch_detail(self, case_id: str) -> str:
        self.calls.append(case_id)
        if case_id in self._detail_errors:
            raise self._detail_errors[case_id]
        return self._detail_by_case_id[case_id]


def _case(case_id: str, **overrides) -> ValidatedCase:
    defaults: dict = dict(
        case_number="24-12345-P1",
        case_id=case_id,
        filing_date="06/01/2026",
        case_type="Probate",
        case_status="Open",
        parties=[Party(role="Decedent", name="Jane Doe", address="123 Main St, Conroe, TX 77301")],
    )
    defaults.update(overrides)
    return ValidatedCase(**defaults)


def _parse_fn_from_map(cases: dict[str, ValidatedCase]):
    def _parse_fn(html: str, case_info: dict) -> ValidatedCase:
        return cases[case_info["case_id"]]

    return _parse_fn


def _clean_search_result() -> dict:
    return {
        "name": "search_form",
        "settled": True,
        "fields": {name: "ok" for name in contract.SEARCH_FORM_REQUIRED_FIELDS},
        "failed_fields": [],
        "duration_s": 0.001,
    }


def _unsettled_search_result(reason: str = "[session-unauthorized] test") -> dict:
    return {
        "name": "search_form",
        "settled": False,
        "reason": reason,
        "fields": {},
        "failed_fields": [],
        "duration_s": 0.001,
    }


# ---------------------------------------------------------------------------
# D-04 -- exit contract
# ---------------------------------------------------------------------------


def test_exit_codes_are_distinct_integers_excluding_one():
    codes = {EXIT_CLEAN, EXIT_DRIFT, EXIT_INCONCLUSIVE}
    assert codes == {0, 2, 3}
    assert 1 not in codes


# ---------------------------------------------------------------------------
# check_search_form (D-05)
# ---------------------------------------------------------------------------


def test_check_search_form_healthy_page_reports_every_field_ok():
    source = _SearchOnlySource(html=_NODESELECT_HTML)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is True
    assert result["failed_fields"] == []
    for name in contract.SEARCH_FORM_REQUIRED_FIELDS:
        assert result["fields"][name] == "ok"
    assert source.calls == 1


def test_check_search_form_reports_sortby_wrong_kind():
    mutated, count = re.subn(
        r'<select name="SortBy".*?</select>',
        '<input type="text" name="SortBy" value="fileddate">',
        _NODESELECT_HTML,
        count=1,
        flags=re.DOTALL,
    )
    assert count == 1, "expected to find exactly one SortBy <select> to mutate"
    source = _SearchOnlySource(html=mutated)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is True
    assert result["fields"]["SortBy"] == "wrong-kind"
    assert "SortBy" in result["failed_fields"]


def test_check_search_form_reports_absent_field():
    mutated, count = re.subn(
        r'<input[^>]*name="__EVENTVALIDATION"[^>]*/?>',
        "",
        _NODESELECT_HTML,
        count=1,
    )
    assert count == 1, "expected to find exactly one __EVENTVALIDATION input to remove"
    source = _SearchOnlySource(html=mutated)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is True
    assert result["fields"]["__EVENTVALIDATION"] == "absent"
    assert "__EVENTVALIDATION" in result["failed_fields"]


@pytest.mark.parametrize(
    "error",
    [
        SessionUnauthorizedError("public access error", case_id=None),
        AuthExpiredError("session bounced", case_id=None),
        BlockedError("timeout", case_id=None),
    ],
    ids=["session-unauthorized", "auth-expired", "blocked"],
)
def test_check_search_form_inconclusive_errors_never_raise_and_name_the_code(error):
    source = _SearchOnlySource(error=error)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is False
    assert error.error_code in result["reason"]
    assert result["fields"] == {}
    assert result["failed_fields"] == []


def test_build_odyssey_throttle_wires_the_shipped_constants():
    throttle = build_odyssey_throttle(_FakeRedisClient())

    assert isinstance(throttle, RedisTokenBucket)
    assert throttle._rate is ODYSSEY_RATE_PER_SEC
    assert throttle._burst is ODYSSEY_BURST


# ---------------------------------------------------------------------------
# check_pinned_details / decide_verdict (D-01, D-04, CNRY-01)
# ---------------------------------------------------------------------------


def test_check_pinned_details_all_healthy_yields_clean_verdict():
    case_ids = ["1000001", "1000002", "1000003"]
    cases = {cid: _case(cid) for cid in case_ids}
    source = _DetailSource(detail_by_case_id={cid: _HEALTHY_DETAIL_HTML for cid in case_ids})

    details = check_pinned_details(source, case_ids, parse_fn=_parse_fn_from_map(cases))

    assert details["checked"] == 3
    assert details["unchecked"] == 0
    assert details["anchor_absent"] == []
    assert details["absent_by_field"] == {}

    exit_code, verdict = decide_verdict(_clean_search_result(), details)
    assert exit_code == EXIT_CLEAN
    assert verdict["verdict"] == "clean"
    assert verdict["evidence"] == "full"


def test_field_absent_across_whole_checked_set_is_drift_and_names_field_and_caseids():
    case_ids = ["1000001", "1000002", "1000003"]
    cases = {
        cid: _case(cid, parties=[Party(role="Decedent", name="Jane Doe", address=None)])
        for cid in case_ids
    }
    source = _DetailSource(detail_by_case_id={cid: _HEALTHY_DETAIL_HTML for cid in case_ids})

    details = check_pinned_details(source, case_ids, parse_fn=_parse_fn_from_map(cases))
    assert details["checked"] == 3
    assert details["absent_by_field"]["address"] == case_ids

    exit_code, verdict = decide_verdict(_clean_search_result(), details)
    assert exit_code == EXIT_DRIFT
    assert verdict["verdict"] == "drift"
    assert "address" in verdict["reason"]


def test_field_absent_in_exactly_two_of_three_is_clean_and_still_recorded():
    case_ids = ["1000001", "1000002", "1000003"]
    cases = {
        "1000001": _case(
            "1000001", parties=[Party(role="Decedent", name="Jane Doe", address=None)]
        ),
        "1000002": _case(
            "1000002", parties=[Party(role="Decedent", name="Jane Doe", address=None)]
        ),
        "1000003": _case("1000003"),
    }
    source = _DetailSource(detail_by_case_id={cid: _HEALTHY_DETAIL_HTML for cid in case_ids})

    details = check_pinned_details(source, case_ids, parse_fn=_parse_fn_from_map(cases))
    assert details["checked"] == 3
    assert details["absent_by_field"]["address"] == ["1000001", "1000002"]

    exit_code, verdict = decide_verdict(_clean_search_result(), details)
    assert exit_code == EXIT_CLEAN
    assert verdict["pinned_details"]["absent_by_field"]["address"] == ["1000001", "1000002"]


def test_boundary_absent_count_equal_to_checked_is_drift_one_less_is_clean():
    """The exact D-01 severity boundary, both sides in one named test."""
    case_ids = ["a1", "a2", "a3"]

    all_absent = {
        cid: _case(cid, parties=[Party(role="Decedent", name="Jane Doe", address=None)])
        for cid in case_ids
    }
    source_all = _DetailSource(detail_by_case_id={cid: _HEALTHY_DETAIL_HTML for cid in case_ids})
    details_all = check_pinned_details(
        source_all, case_ids, parse_fn=_parse_fn_from_map(all_absent)
    )
    exit_all, verdict_all = decide_verdict(_clean_search_result(), details_all)
    assert exit_all == EXIT_DRIFT
    assert verdict_all["pinned_details"]["absent_by_field"]["address"] == case_ids

    one_present = dict(all_absent)
    one_present["a3"] = _case("a3")
    source_partial = _DetailSource(
        detail_by_case_id={cid: _HEALTHY_DETAIL_HTML for cid in case_ids}
    )
    details_partial = check_pinned_details(
        source_partial, case_ids, parse_fn=_parse_fn_from_map(one_present)
    )
    exit_partial, verdict_partial = decide_verdict(_clean_search_result(), details_partial)
    assert exit_partial == EXIT_CLEAN
    assert verdict_partial["pinned_details"]["absent_by_field"]["address"] == ["a1", "a2"]


def test_drift_fixture_case_forces_drift_even_with_healthy_siblings():
    case_ids = ["healthy1", "drift1", "healthy2"]
    cases = {cid: _case(cid) for cid in ["healthy1", "healthy2"]}
    source = _DetailSource(
        detail_by_case_id={
            "healthy1": _HEALTHY_DETAIL_HTML,
            "drift1": _DRIFT_DETAIL_HTML,
            "healthy2": _HEALTHY_DETAIL_HTML,
        }
    )

    details = check_pinned_details(source, case_ids, parse_fn=_parse_fn_from_map(cases))
    assert details["anchor_absent"] == ["drift1"]
    assert details["checked"] == 3

    exit_code, verdict = decide_verdict(_clean_search_result(), details)
    assert exit_code == EXIT_DRIFT
    assert verdict["verdict"] == "drift"


def test_all_cases_session_unauthorized_yields_inconclusive_with_no_drift_signal():
    case_ids = ["1000001", "1000002"]
    errors = {cid: SessionUnauthorizedError("stub", case_id=cid) for cid in case_ids}
    source = _DetailSource(detail_errors=errors)

    details = check_pinned_details(source, case_ids)
    assert details["checked"] == 0
    assert details["unchecked"] == 2
    assert details["anchor_absent"] == []

    exit_code, verdict = decide_verdict(_clean_search_result(), details)
    assert exit_code == EXIT_INCONCLUSIVE
    assert verdict["verdict"] == "inconclusive"
    assert verdict["pinned_details"]["anchor_absent"] == []
    assert verdict["pinned_details"]["absent_by_field"] == {}


def test_partial_session_unauthorized_evaluates_checked_subset_with_partial_evidence():
    case_ids = ["1000001", "1000002", "1000003"]
    cases = {"1000002": _case("1000002"), "1000003": _case("1000003")}
    source = _DetailSource(
        detail_by_case_id={"1000002": _HEALTHY_DETAIL_HTML, "1000003": _HEALTHY_DETAIL_HTML},
        detail_errors={"1000001": SessionUnauthorizedError("stub", case_id="1000001")},
    )

    details = check_pinned_details(source, case_ids, parse_fn=_parse_fn_from_map(cases))
    assert details["checked"] == 2
    assert details["unchecked"] == 1
    assert details["pinned"] == 3

    exit_code, verdict = decide_verdict(_clean_search_result(), details)
    assert exit_code == EXIT_CLEAN
    assert verdict["evidence"] == "partial"


def test_unsettled_search_form_forces_inconclusive_regardless_of_details():
    case_ids = ["1000001", "1000002", "1000003"]
    cases = {
        cid: _case(cid, parties=[Party(role="Decedent", name="Jane Doe", address=None)])
        for cid in case_ids
    }
    source = _DetailSource(detail_by_case_id={cid: _HEALTHY_DETAIL_HTML for cid in case_ids})
    details = check_pinned_details(source, case_ids, parse_fn=_parse_fn_from_map(cases))

    exit_code, verdict = decide_verdict(_unsettled_search_result(), details)

    assert exit_code == EXIT_INCONCLUSIVE
    assert verdict["verdict"] == "inconclusive"


def test_verdict_always_carries_both_check_results_even_on_short_circuit():
    details = check_pinned_details(_DetailSource(), [])

    exit_code, verdict = decide_verdict(_unsettled_search_result(), details)

    assert exit_code == EXIT_INCONCLUSIVE
    assert "search_form" in verdict
    assert "pinned_details" in verdict
    assert verdict["search_form"]["settled"] is False
    assert verdict["pinned_details"]["pinned"] == 0


def test_absent_by_field_follows_crm_load_bearing_fields_order():
    case_ids = ["1000001"]
    case = _case(
        "1000001",
        case_number="",
        filing_date="",
        parties=[Party(role="", name="Jane Doe", address="123 Main St")],
    )
    source = _DetailSource(detail_by_case_id={"1000001": _HEALTHY_DETAIL_HTML})

    details = check_pinned_details(
        source, case_ids, parse_fn=_parse_fn_from_map({"1000001": case})
    )

    assert list(details["absent_by_field"]) == ["case_number", "filing_date", "role"]


def test_cases_preserve_pinned_file_order_in_absent_by_field():
    case_ids = ["3000003", "1000001", "2000002"]  # deliberately not numeric order
    cases = {
        cid: _case(cid, parties=[Party(role="Decedent", name="Jane Doe", address=None)])
        for cid in case_ids
    }
    source = _DetailSource(detail_by_case_id={cid: _HEALTHY_DETAIL_HTML for cid in case_ids})

    details = check_pinned_details(source, case_ids, parse_fn=_parse_fn_from_map(cases))

    assert details["absent_by_field"]["address"] == case_ids
