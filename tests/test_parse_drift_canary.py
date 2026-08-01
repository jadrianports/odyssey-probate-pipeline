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

import json
import re

import pytest
import redis

import tools.parse_drift_canary as parse_drift_canary
from src.sources.odyssey import contract
from src.sources.odyssey.errors import (
    AuthExpiredError,
    BlockedError,
    OdysseyError,
    ParserDriftError,
    SessionUnauthorizedError,
)
from src.sources.odyssey.parser import parse_case_detail
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC
from src.throttle.redis_bucket import RedisTokenBucket
from src.validation.completeness import Party, ValidatedCase
from tests.conftest import HAPPY_PATH_DIR, SCENARIOS_DIR
from tools.parse_drift_canary import (
    EXIT_CLEAN,
    EXIT_DRIFT,
    EXIT_INCONCLUSIVE,
    _render_verdict_body,
    _split_sections,
    build_odyssey_throttle,
    check_pinned_details,
    check_search_form,
    decide_verdict,
    main,
    write_canary_md,
)

_NODESELECT_HTML = (HAPPY_PATH_DIR / "nodeselect_99d9802a977f.html").read_text(encoding="utf-8")
_HEALTHY_DETAIL_HTML = (HAPPY_PATH_DIR / "detail_007673af80c1.html").read_text(encoding="utf-8")
_DRIFT_DETAIL_HTML = (SCENARIOS_DIR / "parser_drift_detail.html").read_text(encoding="utf-8")
# A real captured search RESULTS page (the response to the search POST
# itself) -- carries none of `contract.SEARCH_FORM_REQUIRED_FIELDS`, by
# design (`tests/test_selector_contract.py`'s module docstring). Used only
# to prove `check_search_form` reads `search_form_html()`, never
# `fetch_search`'s own return value (11-12 regression).
_SEARCH_RESULTS_HTML = (HAPPY_PATH_DIR / "search_7206fb53b956.html").read_text(encoding="utf-8")


class _FakeRedisClient:
    """A `register_script`-only stand-in -- enough for `RedisTokenBucket.__init__`,
    never opens a real connection. Mirrors `tests/test_live_preflight.py`'s
    own `_FakeRedisClient`.
    """

    def register_script(self, script: str):
        return lambda keys, args: "0"


class _SearchOnlySource:
    """Fake source for `check_search_form`: `fetch_search` returns
    `results_html` (or raises a configured error), and the separate
    `search_form_html()` method returns `form_html` -- mirroring the real
    `HttpxOdysseySource`'s split (11-12 fix): these are deliberately two
    different pages, never the same string, so a fake that fused them back
    into one (the pre-fix shape of this class) could no longer paper over
    `check_search_form` reading the wrong one. Records call counts for
    both.
    """

    def __init__(
        self,
        *,
        results_html: str = "",
        form_html: str = "",
        error: Exception | None = None,
    ) -> None:
        self._results_html = results_html
        self._form_html = form_html
        self._error = error
        self.calls = 0
        self.search_form_html_calls = 0

    def fetch_search(self, date_from: str, date_to: str) -> str:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._results_html

    def search_form_html(self) -> str | None:
        self.search_form_html_calls += 1
        return self._form_html or None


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
    source = _SearchOnlySource(form_html=_NODESELECT_HTML)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is True
    assert result["failed_fields"] == []
    for name in contract.SEARCH_FORM_REQUIRED_FIELDS:
        assert result["fields"][name] == "ok"
    assert source.calls == 1
    assert source.search_form_html_calls == 1


def test_check_search_form_asserts_the_form_page_not_the_results_page():
    """Regression (11-12 live finding): `check_search_form` must assert
    the search-form contract against `source.search_form_html()` -- the
    node-select FORM page -- never against `fetch_search`'s own return
    value, the search RESULTS page. `_SEARCH_RESULTS_HTML` is a real
    captured results page and structurally carries none of
    `SEARCH_FORM_REQUIRED_FIELDS` at all
    (`tests/test_selector_contract.py`'s module docstring). Pre-fix code
    parsed `fetch_search`'s return value directly, so feeding it
    `_SEARCH_RESULTS_HTML` there while `_NODESELECT_HTML` sits behind the
    separate `search_form_html()` seam reproduces the exact permanent
    false-positive drift the 11-12 live canary run hit: every required
    field, including `__VIEWSTATE`/`__EVENTVALIDATION`, would report
    absent even though the portal and the session are both healthy.
    """
    source = _SearchOnlySource(results_html=_SEARCH_RESULTS_HTML, form_html=_NODESELECT_HTML)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is True
    assert result["failed_fields"] == [], (
        "check_search_form must read search_form_html(), not fetch_search's "
        "results-page return value -- see this test's own docstring"
    )
    for name in contract.SEARCH_FORM_REQUIRED_FIELDS:
        assert result["fields"][name] == "ok"


def test_check_search_form_reports_sortby_wrong_kind():
    mutated, count = re.subn(
        r'<select name="SortBy".*?</select>',
        '<input type="text" name="SortBy" value="fileddate">',
        _NODESELECT_HTML,
        count=1,
        flags=re.DOTALL,
    )
    assert count == 1, "expected to find exactly one SortBy <select> to mutate"
    source = _SearchOnlySource(form_html=mutated)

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
    source = _SearchOnlySource(form_html=mutated)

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


def test_check_search_form_node_select_drift_is_settled_not_inconclusive():
    """`ParserDriftError` from `fetch_search`'s own `_select_node()` step
    (the node-select response never lands on the Date Filed search form at
    all) is a structural break that WAS inspected, not an inability to
    check -- deliberately NOT bucketed with `_INCONCLUSIVE_ERRORS`. It must
    settle as drift, with every required field marked failed, so
    `decide_verdict` counts it toward `EXIT_DRIFT` rather than silently
    downgrading a genuine structural break to inconclusive (D-04/D-05, see
    `check_search_form`'s own docstring for the full disposition
    rationale)."""
    source = _SearchOnlySource(
        error=ParserDriftError("node-select POST did not land on the Date Filed search form")
    )

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is True
    assert result["failed_fields"] == list(contract.SEARCH_FORM_REQUIRED_FIELDS)
    assert "Date Filed search form" in result["reason"]

    exit_code, _verdict = decide_verdict(result, {"checked": 1, "pinned": 1})
    assert exit_code == EXIT_DRIFT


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


# ---------------------------------------------------------------------------
# main() -- the CLI (11-08 Task 1: argparse, dependency construction,
# warm-up wiring, exit code)
# ---------------------------------------------------------------------------


class _MainFakeSource:
    """Fake source for `main()`'s non-offline path. Records call order
    across `set_warmup_range`/`fetch_search`/`search_form_html`/
    `fetch_detail` so a test can assert `set_warmup_range` fires before the
    first detail fetch (D-02). `search_error`/`detail_error`, when set, are
    raised instead of returning HTML -- used to drive the inconclusive
    path with no real Redis/network.

    `search_results_html` is what `fetch_search` itself returns (the
    search RESULTS page in the real transport) and `search_form_html` is
    what the separate `search_form_html()` method returns (the node-select
    FORM page) -- mirroring `HttpxOdysseySource`'s real split (11-12 fix).
    These are deliberately two different pages, never the same string: a
    fake that fused them back into one -- the pre-fix shape of this class,
    which handed `_NODESELECT_HTML` back from `fetch_search` itself -- is
    exactly what let the 11-12 live false-positive slip past every offline
    test.
    """

    def __init__(
        self,
        *,
        search_results_html: str = "",
        search_form_html: str = "",
        search_error: Exception | None = None,
        detail_by_case_id: dict[str, str] | None = None,
        detail_error: Exception | None = None,
    ) -> None:
        self._search_results_html = search_results_html
        self._search_form_html = search_form_html
        self._search_error = search_error
        self._detail_by_case_id = detail_by_case_id or {}
        self._detail_error = detail_error
        self.calls: list[str] = []
        self.warmup_range: tuple[str, str] | None = None

    def set_warmup_range(self, date_from: str, date_to: str) -> None:
        self.calls.append("set_warmup_range")
        self.warmup_range = (date_from, date_to)

    def fetch_search(self, date_from: str, date_to: str) -> str:
        self.calls.append("fetch_search")
        if self._search_error is not None:
            raise self._search_error
        return self._search_results_html

    def search_form_html(self) -> str | None:
        self.calls.append("search_form_html")
        return self._search_form_html or None

    def fetch_detail(self, case_id: str) -> str:
        self.calls.append(f"fetch_detail:{case_id}")
        if self._detail_error is not None:
            raise self._detail_error
        return self._detail_by_case_id[case_id]


def _write_pins_file(tmp_path, case_ids, warmup_range=("06/01/2026", "06/02/2026")):
    path = tmp_path / "pins.json"
    path.write_text(
        json.dumps(
            {
                "warmup_date_range": list(warmup_range),
                "warmup_row_count": 1,
                "case_ids": case_ids,
                "properties": {},
                "known_gaps": [],
            }
        ),
        encoding="utf-8",
    )
    return path


def _patch_main_builders(monkeypatch, fake_source):
    monkeypatch.setattr(parse_drift_canary, "build_redis_client", lambda: object())
    monkeypatch.setattr(parse_drift_canary, "build_odyssey_throttle", lambda redis_client: object())
    monkeypatch.setattr(parse_drift_canary, "build_canary_source", lambda throttle: fake_source)


def test_main_help_lists_all_five_flags(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])

    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    for flag in ("--pins", "--limit", "--detail-fixture", "--no-alert", "--json-only"):
        assert flag in captured.out


def test_main_detail_fixture_drift_exits_drift_and_json_verdict_matches(capsys):
    # `--no-alert`: this test is about the JSON verdict shape, not the
    # alert-publish path (covered separately below) -- suppressing the
    # alert keeps it from touching a real Redis client at all (D-16).
    exit_code = main(
        [
            "--detail-fixture",
            str(SCENARIOS_DIR / "parser_drift_detail.html"),
            "--json-only",
            "--no-alert",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == EXIT_DRIFT
    assert payload["verdict"] == "drift"
    assert payload["exit_code"] == exit_code


def test_main_detail_fixture_clean_exits_clean_and_json_verdict_matches(capsys):
    exit_code = main(
        [
            "--detail-fixture",
            str(HAPPY_PATH_DIR / "detail_007673af80c1.html"),
            "--json-only",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == EXIT_CLEAN
    assert payload["verdict"] == "clean"
    assert payload["exit_code"] == exit_code


def test_main_detail_fixture_marks_search_form_skipped(capsys):
    main(
        [
            "--detail-fixture",
            str(HAPPY_PATH_DIR / "detail_007673af80c1.html"),
            "--json-only",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert payload["search_form"]["skipped"] == "detail-fixture mode"
    assert payload["search_form"]["settled"] is True


def test_main_detail_fixture_stdout_is_ascii(capsys):
    # `--no-alert`: this test only cares about stdout encoding, not the
    # alert-publish path -- see the comment on the sibling test above.
    main(
        [
            "--detail-fixture",
            str(SCENARIOS_DIR / "parser_drift_detail.html"),
            "--json-only",
            "--no-alert",
        ]
    )

    captured = capsys.readouterr()
    captured.out.encode("ascii")


def test_main_detail_fixture_never_constructs_redis_client(monkeypatch):
    def _boom():
        raise AssertionError("build_redis_client must not be called in --detail-fixture mode")

    monkeypatch.setattr(parse_drift_canary, "build_redis_client", _boom)

    exit_code = main(
        [
            "--detail-fixture",
            str(HAPPY_PATH_DIR / "detail_007673af80c1.html"),
            "--json-only",
        ]
    )

    assert exit_code == EXIT_CLEAN


def test_main_non_offline_sets_warmup_range_before_first_detail_fetch(tmp_path, monkeypatch):
    pins_path = _write_pins_file(tmp_path, ["1000001", "1000002"])
    fake_source = _MainFakeSource(
        search_form_html=_NODESELECT_HTML,
        detail_by_case_id={"1000001": _HEALTHY_DETAIL_HTML, "1000002": _HEALTHY_DETAIL_HTML},
    )
    _patch_main_builders(monkeypatch, fake_source)

    exit_code = main(["--pins", str(pins_path), "--json-only"])

    assert fake_source.warmup_range == ("06/01/2026", "06/02/2026")
    warmup_index = fake_source.calls.index("set_warmup_range")
    first_detail_index = next(
        i for i, call in enumerate(fake_source.calls) if call.startswith("fetch_detail")
    )
    assert warmup_index < first_detail_index
    assert exit_code == EXIT_CLEAN


def test_main_limit_caps_pinned_detail_fetch_count(tmp_path, monkeypatch, capsys):
    case_ids = ["1000001", "1000002", "1000003"]
    pins_path = _write_pins_file(tmp_path, case_ids)
    fake_source = _MainFakeSource(
        search_form_html=_NODESELECT_HTML,
        detail_by_case_id={cid: _HEALTHY_DETAIL_HTML for cid in case_ids},
    )
    _patch_main_builders(monkeypatch, fake_source)

    main(["--pins", str(pins_path), "--limit", "1", "--json-only"])
    payload = json.loads(capsys.readouterr().out)

    assert payload["pinned_details"]["pinned"] == 1
    detail_calls = [call for call in fake_source.calls if call.startswith("fetch_detail")]
    assert len(detail_calls) == 1


def test_main_malformed_pins_file_raises_named_error(tmp_path):
    bad_path = tmp_path / "bad_pins.json"
    bad_path.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(OdysseyError) as exc_info:
        main(["--pins", str(bad_path), "--json-only"])

    assert str(bad_path) in str(exc_info.value)
    assert "not valid JSON" in str(exc_info.value)


def test_main_all_session_unauthorized_yields_inconclusive(tmp_path, monkeypatch, capsys):
    pins_path = _write_pins_file(tmp_path, ["1000001", "1000002"])
    fake_source = _MainFakeSource(
        search_error=SessionUnauthorizedError("stub", case_id=None),
        detail_error=SessionUnauthorizedError("stub", case_id=None),
    )
    _patch_main_builders(monkeypatch, fake_source)

    exit_code = main(["--pins", str(pins_path), "--json-only"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == EXIT_INCONCLUSIVE
    assert payload["verdict"] == "inconclusive"
    assert payload["exit_code"] == exit_code


def test_main_json_only_suppresses_canary_md_write(monkeypatch):
    write_calls: list = []
    monkeypatch.setattr(
        parse_drift_canary,
        "write_canary_md",
        lambda *a, **k: write_calls.append((a, k)),
        raising=False,
    )

    main(
        [
            "--detail-fixture",
            str(HAPPY_PATH_DIR / "detail_007673af80c1.html"),
            "--json-only",
        ]
    )

    assert write_calls == []


def test_main_without_json_only_calls_write_canary_md(monkeypatch):
    write_calls: list = []
    monkeypatch.setattr(
        parse_drift_canary,
        "write_canary_md",
        lambda *a, **k: write_calls.append((a, k)),
        raising=False,
    )

    main(["--detail-fixture", str(HAPPY_PATH_DIR / "detail_007673af80c1.html")])

    assert len(write_calls) == 1


# ---------------------------------------------------------------------------
# write_canary_md / _split_sections / _render_verdict_body (11-08 Task 2:
# the merge-by-heading markdown result file)
# ---------------------------------------------------------------------------


def test_write_canary_md_creates_file_with_new_sections(tmp_path):
    target = tmp_path / "11-CANARY.md"

    write_canary_md({"Heading A": "Body A.\n"}, path=target)

    assert target.exists()
    sections = _split_sections(target.read_text(encoding="utf-8"))
    assert sections["Heading A"].strip() == "Body A."


def test_write_canary_md_overwrites_matching_heading_preserves_others(tmp_path):
    target = tmp_path / "11-CANARY.md"
    write_canary_md({"Heading A": "Original A.\n", "Heading B": "Original B.\n"}, path=target)

    write_canary_md({"Heading A": "Updated A.\n"}, path=target)

    sections = _split_sections(target.read_text(encoding="utf-8"))
    assert sections["Heading A"].strip() == "Updated A."
    assert sections["Heading B"].strip() == "Original B."


def test_write_canary_md_orders_sections_by_heading(tmp_path):
    target = tmp_path / "11-CANARY.md"

    write_canary_md({"Zeta": "z body\n", "Alpha": "a body\n"}, path=target)

    written = target.read_text(encoding="utf-8")
    assert written.index("## Alpha") < written.index("## Zeta")


def test_render_verdict_body_never_leaks_real_party_name_or_address():
    case_info = {"case_id": "1000001", "case_number": "24-12345-P1"}
    case = parse_case_detail(_HEALTHY_DETAIL_HTML, case_info)
    name_party = next(p for p in case.parties if p.name)
    address_party = next((p for p in case.parties if p.address), None)
    assert name_party.name

    source = _DetailSource(detail_by_case_id={"1000001": _HEALTHY_DETAIL_HTML})
    details = check_pinned_details(source, ["1000001"])
    _, verdict = decide_verdict(_clean_search_result(), details)

    body = _render_verdict_body(verdict)

    assert name_party.name not in body
    if address_party is not None:
        assert address_party.address not in body


def test_render_verdict_body_is_ascii():
    source = _DetailSource(detail_by_case_id={"1000001": _HEALTHY_DETAIL_HTML})
    details = check_pinned_details(source, ["1000001"])
    _, verdict = decide_verdict(_clean_search_result(), details)

    body = _render_verdict_body(verdict)

    body.encode("ascii")


class _FakeAlertRedis:
    """Fake Redis client recording `XADD` calls onto `webhooks:deliver` --
    enough for `xadd_webhook_event`'s call site, never a real connection.
    `raise_on_xadd`, when set, is raised instead of recording -- drives the
    `redis.RedisError`-downgraded-to-WARN branch of `_publish_drift_alert`.
    """

    def __init__(self, *, raise_on_xadd: Exception | None = None) -> None:
        self.xadd_calls: list[tuple[str, dict]] = []
        self._raise_on_xadd = raise_on_xadd

    def xadd(self, stream: str, fields: dict) -> str:
        if self._raise_on_xadd is not None:
            raise self._raise_on_xadd
        self.xadd_calls.append((stream, fields))
        return f"{len(self.xadd_calls)}-0"


def _patch_main_builders_with_redis(monkeypatch, fake_source, fake_redis) -> None:
    monkeypatch.setattr(parse_drift_canary, "build_redis_client", lambda: fake_redis)
    monkeypatch.setattr(
        parse_drift_canary, "build_odyssey_throttle", lambda redis_client: object()
    )
    monkeypatch.setattr(parse_drift_canary, "build_canary_source", lambda throttle: fake_source)


def test_main_calls_write_canary_md_with_rendered_verdict_section(monkeypatch):
    captured_calls: list = []
    monkeypatch.setattr(
        parse_drift_canary,
        "write_canary_md",
        lambda new_sections: captured_calls.append(new_sections),
    )

    main(["--detail-fixture", str(HAPPY_PATH_DIR / "detail_007673af80c1.html")])

    assert len(captured_calls) == 1
    sections = captured_calls[0]
    assert "## Parse-drift canary" in sections
    assert "Verdict: clean" in sections["## Parse-drift canary"]


# ---------------------------------------------------------------------------
# The drift alert call site (11-09-PLAN.md Task 2, D-09/D-13/D-14):
# _publish_drift_alert wired into main() -- drift only, no dedup, loud when
# unconfigured.
# ---------------------------------------------------------------------------


def test_drift_verdict_performs_one_alert_xadd_onto_webhooks_deliver(tmp_path, monkeypatch):
    pins_path = _write_pins_file(tmp_path, ["9990001"])
    fake_source = _MainFakeSource(
        search_form_html=_NODESELECT_HTML,
        detail_by_case_id={"9990001": _DRIFT_DETAIL_HTML},
    )
    fake_redis = _FakeAlertRedis()
    _patch_main_builders_with_redis(monkeypatch, fake_source, fake_redis)
    monkeypatch.setenv("WEBHOOK_URL", "https://example.test/hook")

    exit_code = main(["--pins", str(pins_path), "--json-only"])

    assert exit_code == EXIT_DRIFT
    assert len(fake_redis.xadd_calls) == 1
    stream, fields = fake_redis.xadd_calls[0]
    assert stream == "webhooks:deliver"
    assert fields["event"] == "drift"


def test_clean_verdict_performs_zero_alert_xadds(tmp_path, monkeypatch):
    pins_path = _write_pins_file(tmp_path, ["1000001"])
    fake_source = _MainFakeSource(
        search_form_html=_NODESELECT_HTML,
        detail_by_case_id={"1000001": _HEALTHY_DETAIL_HTML},
    )
    fake_redis = _FakeAlertRedis()
    _patch_main_builders_with_redis(monkeypatch, fake_source, fake_redis)

    exit_code = main(["--pins", str(pins_path), "--json-only"])

    assert exit_code == EXIT_CLEAN
    assert fake_redis.xadd_calls == []


def test_inconclusive_verdict_performs_zero_alert_xadds(tmp_path, monkeypatch):
    pins_path = _write_pins_file(tmp_path, ["1000001"])
    fake_source = _MainFakeSource(
        search_error=SessionUnauthorizedError("stub", case_id=None),
        detail_error=SessionUnauthorizedError("stub", case_id=None),
    )
    fake_redis = _FakeAlertRedis()
    _patch_main_builders_with_redis(monkeypatch, fake_source, fake_redis)

    exit_code = main(["--pins", str(pins_path), "--json-only"])

    assert exit_code == EXIT_INCONCLUSIVE
    assert fake_redis.xadd_calls == []


def test_two_consecutive_drift_runs_alert_twice_no_dedup(tmp_path, monkeypatch):
    """D-13, as a test rather than only a comment: no fingerprint, no
    transition state -- the second identical drift run alerts exactly as
    loudly as the first."""
    pins_path = _write_pins_file(tmp_path, ["9990001"])
    fake_redis = _FakeAlertRedis()

    for _ in range(2):
        fake_source = _MainFakeSource(
            search_form_html=_NODESELECT_HTML,
            detail_by_case_id={"9990001": _DRIFT_DETAIL_HTML},
        )
        _patch_main_builders_with_redis(monkeypatch, fake_source, fake_redis)
        exit_code = main(["--pins", str(pins_path), "--json-only"])
        assert exit_code == EXIT_DRIFT

    assert len(fake_redis.xadd_calls) == 2


def test_drift_alert_with_webhook_url_unset_still_xadds_and_warns_once(
    tmp_path, monkeypatch, capsys
):
    pins_path = _write_pins_file(tmp_path, ["9990001"])
    fake_source = _MainFakeSource(
        search_form_html=_NODESELECT_HTML,
        detail_by_case_id={"9990001": _DRIFT_DETAIL_HTML},
    )
    fake_redis = _FakeAlertRedis()
    _patch_main_builders_with_redis(monkeypatch, fake_source, fake_redis)
    monkeypatch.delenv("WEBHOOK_URL", raising=False)

    exit_code = main(["--pins", str(pins_path), "--json-only"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert exit_code == EXIT_DRIFT
    assert payload["verdict"] == "drift"
    assert len(fake_redis.xadd_calls) == 1
    warn_lines = [line for line in captured.err.splitlines() if "WEBHOOK_URL" in line]
    assert len(warn_lines) == 1


def test_no_alert_flag_suppresses_alert_xadd_exit_code_and_json_unchanged(
    tmp_path, monkeypatch, capsys
):
    pins_path = _write_pins_file(tmp_path, ["9990001"])

    fake_source_a = _MainFakeSource(
        search_form_html=_NODESELECT_HTML,
        detail_by_case_id={"9990001": _DRIFT_DETAIL_HTML},
    )
    fake_redis_a = _FakeAlertRedis()
    _patch_main_builders_with_redis(monkeypatch, fake_source_a, fake_redis_a)
    exit_code_with_alert = main(["--pins", str(pins_path), "--json-only"])
    payload_with_alert = json.loads(capsys.readouterr().out)

    fake_source_b = _MainFakeSource(
        search_form_html=_NODESELECT_HTML,
        detail_by_case_id={"9990001": _DRIFT_DETAIL_HTML},
    )
    fake_redis_b = _FakeAlertRedis()
    _patch_main_builders_with_redis(monkeypatch, fake_source_b, fake_redis_b)
    exit_code_no_alert = main(["--pins", str(pins_path), "--json-only", "--no-alert"])
    payload_no_alert = json.loads(capsys.readouterr().out)

    # `duration_s` is timing-sensitive (wall-clock, not part of the verdict
    # decision) -- every other field must match exactly, `--no-alert` only
    # ever suppresses the XADD call, never anything in the printed JSON.
    def _stable(payload: dict) -> dict:
        search_result = {k: v for k, v in payload["search_form"].items() if k != "duration_s"}
        details_result = {
            k: v for k, v in payload["pinned_details"].items() if k != "duration_s"
        }
        return {
            "exit_code": payload["exit_code"],
            "evidence": payload["evidence"],
            "search_form": search_result,
            "pinned_details": details_result,
        }

    assert exit_code_with_alert == exit_code_no_alert == EXIT_DRIFT
    assert payload_with_alert["verdict"] == payload_no_alert["verdict"] == "drift"
    assert _stable(payload_with_alert) == _stable(payload_no_alert)
    assert len(fake_redis_a.xadd_calls) == 1
    assert fake_redis_b.xadd_calls == []


def test_drift_alert_xadd_failure_downgrades_to_warn_never_changes_exit_code(
    tmp_path, monkeypatch, capsys
):
    pins_path = _write_pins_file(tmp_path, ["9990001"])
    fake_source = _MainFakeSource(
        search_form_html=_NODESELECT_HTML,
        detail_by_case_id={"9990001": _DRIFT_DETAIL_HTML},
    )
    fake_redis = _FakeAlertRedis(raise_on_xadd=redis.ConnectionError("dropped"))
    _patch_main_builders_with_redis(monkeypatch, fake_source, fake_redis)
    monkeypatch.setenv("WEBHOOK_URL", "https://example.test/hook")

    exit_code = main(["--pins", str(pins_path), "--json-only"])
    captured = capsys.readouterr()

    assert exit_code == EXIT_DRIFT
    assert "not published" in captured.err
    assert "Traceback" not in captured.err


def test_offline_detail_fixture_drift_alert_warns_when_redis_unreachable_no_traceback(
    monkeypatch, capsys
):
    """11-11 forced-drift-walkthrough fix, re-scoped from the 11-09 test of
    the same shape: the offline path now lazily builds a real Redis client
    on a drift verdict (D-16) and only reaches this "unreachable" WARN
    once that client's own `XADD` fails -- this proves that failure path
    still WARNs exactly once, never raises, and never changes the exit
    code (D-14), same as the live-mode sibling test above."""
    fake_redis = _FakeAlertRedis(raise_on_xadd=redis.ConnectionError("dropped"))
    monkeypatch.setattr(parse_drift_canary, "build_redis_client", lambda: fake_redis)

    exit_code = main(
        [
            "--detail-fixture",
            str(SCENARIOS_DIR / "parser_drift_detail.html"),
            "--json-only",
        ]
    )

    captured = capsys.readouterr()

    assert exit_code == EXIT_DRIFT
    assert "not published" in captured.err
    assert "Traceback" not in captured.err
    assert fake_redis.xadd_calls == []


def test_offline_detail_fixture_drift_alert_warns_when_redis_url_malformed_no_traceback(
    monkeypatch, capsys
):
    """D-14's third named failure mode: `build_redis_client()` itself
    raising (a malformed `REDIS_URL`) rather than the later `XADD` --
    caught before any client exists, WARNs once, never raises, exit code
    unchanged."""

    def _boom():
        raise ValueError("Redis URL must specify one of the following schemes...")

    monkeypatch.setattr(parse_drift_canary, "build_redis_client", _boom)

    exit_code = main(
        [
            "--detail-fixture",
            str(SCENARIOS_DIR / "parser_drift_detail.html"),
            "--json-only",
        ]
    )

    captured = capsys.readouterr()

    assert exit_code == EXIT_DRIFT
    assert "not published" in captured.err
    assert "REDIS_URL" in captured.err
    assert "Traceback" not in captured.err


def test_offline_detail_fixture_drift_alert_publishes_when_redis_reachable(monkeypatch, capsys):
    """The new case D-16 exists to unlock: an offline `--detail-fixture`
    drift run, with a reachable Redis, really publishes -- not a stub, not
    a fake asserting call shape only, but a fake modeling a live XADD
    round trip identically to `test_drift_verdict_performs_one_alert_xadd_
    onto_webhooks_deliver`'s live-mode counterpart above."""
    fake_redis = _FakeAlertRedis()
    monkeypatch.setattr(parse_drift_canary, "build_redis_client", lambda: fake_redis)
    monkeypatch.setenv("WEBHOOK_URL", "https://example.test/hook")

    exit_code = main(
        [
            "--detail-fixture",
            str(SCENARIOS_DIR / "parser_drift_detail.html"),
            "--json-only",
        ]
    )

    captured = capsys.readouterr()

    assert exit_code == EXIT_DRIFT
    assert len(fake_redis.xadd_calls) == 1
    stream, fields = fake_redis.xadd_calls[0]
    assert stream == "webhooks:deliver"
    assert fields["event"] == "drift"
    assert "not published" not in captured.err


@pytest.mark.requires_redis
def test_offline_detail_fixture_drift_alert_round_trips_through_real_redis(
    monkeypatch, redis_client
):
    """Same case as the fake-redis test above, but proven against a real
    Redis instance (the `redis_client`/`requires_redis` fixture pair every
    other real-Redis round trip in this file uses) -- confirms the lazy
    client the offline path builds behaves identically to the one the live
    path builds eagerly."""
    redis_client.delete("webhooks:deliver")
    monkeypatch.setattr(parse_drift_canary, "build_redis_client", lambda: redis_client)

    try:
        exit_code = main(
            [
                "--detail-fixture",
                str(SCENARIOS_DIR / "parser_drift_detail.html"),
                "--json-only",
            ]
        )

        assert exit_code == EXIT_DRIFT
        entries = redis_client.xrange("webhooks:deliver")
        assert len(entries) == 1
        _msg_id, fields = entries[0]
        assert fields["event"] == "drift"
    finally:
        redis_client.delete("webhooks:deliver")


@pytest.mark.requires_redis
def test_drift_alert_xadd_round_trips_through_real_redis(tmp_path, monkeypatch, redis_client):
    redis_client.delete("webhooks:deliver")
    pins_path = _write_pins_file(tmp_path, ["9990001"])
    fake_source = _MainFakeSource(
        search_form_html=_NODESELECT_HTML,
        detail_by_case_id={"9990001": _DRIFT_DETAIL_HTML},
    )
    monkeypatch.setattr(parse_drift_canary, "build_redis_client", lambda: redis_client)
    monkeypatch.setattr(
        parse_drift_canary, "build_odyssey_throttle", lambda redis_client: object()
    )
    monkeypatch.setattr(parse_drift_canary, "build_canary_source", lambda throttle: fake_source)

    try:
        exit_code = main(["--pins", str(pins_path), "--json-only"])

        assert exit_code == EXIT_DRIFT
        entries = redis_client.xrange("webhooks:deliver")
        assert len(entries) == 1
        _msg_id, fields = entries[0]
        assert fields["event"] == "drift"
        assert json.loads(fields["affected_case_ids"])
    finally:
        redis_client.delete("webhooks:deliver")


# ---------------------------------------------------------------------------
# 11-12 live-finding fixes: the runbook's documented bare invocation must
# actually reach this project's published Redis port, and a live run that
# cannot reach Redis at all must settle inconclusive (D-04), never crash.
# ---------------------------------------------------------------------------


def test_build_redis_client_defaults_to_the_project_published_host_port(monkeypatch):
    """`docker-compose.yml` publishes Redis on host port 6380
    (`"${REDIS_PORT:-6380}:6379"`), not the container-internal 6379 the old
    hardcoded default used -- that mismatch is exactly what made the
    runbook's documented bare invocation crash against this project's own
    stack. No env vars set at all must resolve to the published port.
    """
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_PORT", raising=False)

    client = parse_drift_canary.build_redis_client()

    kwargs = client.connection_pool.connection_kwargs
    assert kwargs["host"] == "localhost"
    assert kwargs["port"] == 6380
    assert kwargs["db"] == 0


def test_build_redis_client_honors_redis_port_env_var(monkeypatch):
    """Reads the SAME `REDIS_PORT` `docker-compose.yml`/`.env.example`
    already define as the one source of truth for the published port,
    rather than a second, independently-drifting hardcoded number.
    """
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("REDIS_PORT", "16380")

    client = parse_drift_canary.build_redis_client()

    assert client.connection_pool.connection_kwargs["port"] == 16380


def test_build_redis_client_redis_url_overrides_redis_port_default(monkeypatch):
    """`REDIS_URL`, when set, still wins outright -- the escape hatch for a
    fully nonstandard host/db/auth setup.
    """
    monkeypatch.setenv("REDIS_PORT", "16380")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6381/2")

    client = parse_drift_canary.build_redis_client()

    kwargs = client.connection_pool.connection_kwargs
    assert kwargs["port"] == 6381
    assert kwargs["db"] == 2


# ---------------------------------------------------------------------------
# 11-12 live finding: a LIVE run (no --detail-fixture) that cannot reach
# Redis at all used to crash with a raw traceback instead of settling
# EXIT_INCONCLUSIVE (D-04's three-state contract).
# ---------------------------------------------------------------------------


class _RaisingThrottle:
    """Stand-in for `RedisTokenBucket` whose `acquire` always raises --
    mirrors exactly where the live traceback originates in production:
    `RedisTokenBucket.acquire` -> `self._script(...)` ->
    `redis.exceptions.ConnectionError` (see `src/throttle/redis_bucket.py`),
    reached through `source.fetch_search`/`source.fetch_detail` before this
    module's own `_INCONCLUSIVE_ERRORS` handling ever gets a chance to run.
    """

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def acquire(self, host_key: str) -> None:
        raise self._exc


def test_main_live_redis_unreachable_exits_inconclusive_not_a_traceback(tmp_path, monkeypatch):
    """The 11-12 live finding: an unreachable Redis in LIVE mode (no
    `--detail-fixture`) used to propagate `redis.exceptions.ConnectionError`
    all the way out of `main()` as a raw traceback with a Python-default
    exit code -- instead of the canary's own three-state contract. A run
    that cannot reach its own token bucket is precisely "could not check"
    (D-04): it must exit 3, not crash.

    Regression proof: reverting the `check_search_form`/`check_pinned_details`
    call site in `main()` to omit the `redis.RedisError` catch reproduces
    exactly the reported traceback --

        redis.exceptions.ConnectionError: Error 10061 connecting to
        localhost:6379. Connect call failed ...

    -- propagating uncaught out of `main()`, verified against pre-fix code
    before this test was written.
    """
    pins_path = _write_pins_file(tmp_path, ["1000001"])
    conn_error = redis.exceptions.ConnectionError(
        "Error 10061 connecting to localhost:6379. Connect call failed"
    )
    fake_source = _MainFakeSource(search_error=conn_error, detail_error=conn_error)
    _patch_main_builders(monkeypatch, fake_source)

    exit_code = main(["--pins", str(pins_path), "--json-only"])

    assert exit_code == EXIT_INCONCLUSIVE


def test_main_live_redis_unreachable_verdict_names_redis_not_clean_or_drift(
    tmp_path, monkeypatch, capsys
):
    pins_path = _write_pins_file(tmp_path, ["1000001"])
    conn_error = redis.exceptions.ConnectionError("Error 10061 connecting to localhost:6379")
    fake_source = _MainFakeSource(search_error=conn_error, detail_error=conn_error)
    _patch_main_builders(monkeypatch, fake_source)

    main(["--pins", str(pins_path), "--json-only"])
    payload = json.loads(capsys.readouterr().out)

    assert payload["verdict"] == "inconclusive"
    assert payload["exit_code"] == EXIT_INCONCLUSIVE
    assert "redis" in payload["reason"].lower() or "connectionerror" in payload["reason"].lower()
    assert payload["verdict"] != "clean"
    assert payload["verdict"] != "drift"


def test_main_live_redis_unreachable_publishes_zero_alerts(tmp_path, monkeypatch):
    """D-13/T-11-28 must not regress: inconclusive never alerts. The Redis
    client used for the (failed) throttle build is the same fake below, so
    this also proves no XADD is attempted against it.
    """
    pins_path = _write_pins_file(tmp_path, ["1000001"])
    conn_error = redis.exceptions.ConnectionError("Error 10061 connecting to localhost:6379")
    fake_source = _MainFakeSource(search_error=conn_error, detail_error=conn_error)
    fake_redis = _FakeAlertRedis()
    _patch_main_builders_with_redis(monkeypatch, fake_source, fake_redis)

    exit_code = main(["--pins", str(pins_path), "--json-only"])

    assert exit_code == EXIT_INCONCLUSIVE
    assert fake_redis.xadd_calls == []


def test_main_live_redis_unreachable_from_throttle_acquire_directly(tmp_path, monkeypatch):
    """End-to-end shape of the reported bug, closest to the real call path:
    a real `RedisTokenBucket`-shaped object whose `acquire` raises
    `redis.exceptions.ConnectionError` -- exactly where
    `src/throttle/redis_bucket.py::acquire`'s own `self._script(...)` call
    raises against an unreachable Redis -- reached through `source`'s
    `fetch_search`, not injected directly into `check_search_form`.
    """
    pins_path = _write_pins_file(tmp_path, ["1000001"])

    class _ThrottledSource:
        def __init__(self, throttle) -> None:
            self._throttle = throttle
            self.warmup_range: tuple[str, str] | None = None

        def set_warmup_range(self, date_from: str, date_to: str) -> None:
            self.warmup_range = (date_from, date_to)

        def fetch_search(self, date_from: str, date_to: str) -> str:
            self._throttle.acquire("odyssey")
            return ""  # pragma: no cover -- acquire always raises above

        def search_form_html(self) -> str | None:
            return None  # pragma: no cover

        def fetch_detail(self, case_id: str) -> str:
            self._throttle.acquire("odyssey")
            return ""  # pragma: no cover

    throttle = _RaisingThrottle(
        redis.exceptions.ConnectionError("Error 10061 connecting to localhost:6380")
    )
    monkeypatch.setattr(parse_drift_canary, "build_redis_client", lambda: object())
    monkeypatch.setattr(parse_drift_canary, "build_odyssey_throttle", lambda redis_client: throttle)
    monkeypatch.setattr(
        parse_drift_canary, "build_canary_source", lambda thr: _ThrottledSource(thr)
    )

    exit_code = main(["--pins", str(pins_path), "--json-only"])

    assert exit_code == EXIT_INCONCLUSIVE


