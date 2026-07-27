"""Tests for `ScriptedTransport` (Task 1, this file) and reactive session
renewal (Task 2, TRAN-06/D-28 -- below the Task 1/Task 2 marker).

VALIDATION.md's pinned path for TRAN-06.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

import httpx
import pytest

from src.replay.keys import SemanticKey, semantic_key
from src.replay.scripted import ScriptedTransport
from src.sources.odyssey.errors import AuthExpiredError, UnmatchedFixtureError
from src.sources.odyssey.httpx_source import BASE, NODE, SEARCH, WARMUP_SEARCH_DATE, HttpxOdysseySource
from src.sources.odyssey.parser import parse_case_detail
from src.throttle.interface import InProcessTokenBucket
from src.validation.completeness import ValidatedCase
from tests.conftest import load_happy_path_fixtures, load_scenario

# -- Task 1: ScriptedTransport -- sequenced replies, per-instance cursor -----


def _response(url: str, text: str) -> httpx.Response:
    return httpx.Response(200, request=httpx.Request("GET", url), text=text)


def test_scripted_transport_returns_steps_in_declared_order():
    url = "https://example.test/a"
    step1, step2 = _response(url, "one"), _response(url, "two")
    key = ("GET", url, ())
    transport = ScriptedTransport({key: [step1, step2]})
    request = httpx.Request("GET", url)

    assert transport.handle_request(request) is step1
    assert transport.handle_request(request) is step2


def test_scripted_transport_repeats_final_response_once_sequence_is_exhausted():
    url = "https://example.test/a"
    step1, step2 = _response(url, "one"), _response(url, "two")
    key = ("GET", url, ())
    transport = ScriptedTransport({key: [step1, step2]})
    request = httpx.Request("GET", url)

    transport.handle_request(request)  # step1
    transport.handle_request(request)  # step2
    third = transport.handle_request(request)
    fourth = transport.handle_request(request)
    assert third is step2
    assert fourth is step2


def test_scripted_transport_unmatched_key_raises_and_opens_no_socket():
    transport = ScriptedTransport({})
    request = httpx.Request("GET", "https://example.test/missing")
    with pytest.raises(UnmatchedFixtureError) as exc_info:
        transport.handle_request(request)
    message = str(exc_info.value)
    assert "GET" in message
    assert "https://example.test/missing" in message


def test_scripted_transport_two_instances_have_independent_cursors():
    url = "https://example.test/a"
    step1, step2 = _response(url, "one"), _response(url, "two")
    key = ("GET", url, ())
    first_instance = ScriptedTransport({key: [step1, step2]})
    second_instance = ScriptedTransport({key: [step1, step2]})
    request = httpx.Request("GET", url)

    assert first_instance.handle_request(request) is step1
    assert first_instance.handle_request(request) is step2
    # second_instance's own cursor was never advanced by first_instance's calls.
    assert second_instance.handle_request(request) is step1


def test_scripted_transport_single_step_sequence_repeats_forever():
    """A one-entry sequence (e.g. a reused session/node-select fixture) is
    already "exhausted" after its first return and must keep serving that
    same response -- this is how the re-auth tests below reuse a constant
    session/node-select fixture without a dedicated single-response code
    path."""
    url = "https://example.test/session"
    only_step = _response(url, "landing-page")
    key = ("GET", url, ())
    transport = ScriptedTransport({key: [only_step]})
    request = httpx.Request("GET", url)

    assert transport.handle_request(request) is only_step
    assert transport.handle_request(request) is only_step
    assert transport.handle_request(request) is only_step


# -- Task 2: reactive re-auth with in-flight retry (TRAN-06, D-28) -----------
#
# Every test below drives a real `HttpxOdysseySource` through
# `ScriptedTransport`, never a stub of the re-auth logic -- a bug in
# `_reauth`/`_with_reauth_retry` fails these tests, not a mock standing in
# for them.

_SESSION_KEY: SemanticKey = semantic_key(httpx.Request("GET", SEARCH))
_NODE_KEY: SemanticKey = semantic_key(httpx.Request("POST", SEARCH, data={"NodeID": NODE["NodeID"]}))


def _fast_throttle() -> InProcessTokenBucket:
    return InProcessTokenBucket(1000.0, 1000)


def _session_step(cookie_suffix: str) -> httpx.Response:
    """One `new_session()` GET response, built from the real captured
    landing-page HTML (Plan 07) with a synthetic Set-Cookie carrying
    `cookie_suffix` -- lets a two-step session sequence prove the retried
    request picked up a genuinely *different* session id, not just "a"
    cookie.
    """
    happy_path = load_happy_path_fixtures()
    landing_page = next(
        response
        for key, response in happy_path.items()
        if key[0] == "GET" and key[1].endswith("/default.aspx")
    )
    request = httpx.Request("GET", SEARCH)
    return httpx.Response(
        200,
        request=request,
        text=landing_page.text,
        headers=[
            ("set-cookie", f"ASP.NET_SessionId=session-{cookie_suffix}; Path=/"),
            ("set-cookie", ".ASPXFORMSPUBLICACCESS=1; Path=/"),
        ],
    )


def _node_select_step() -> httpx.Response:
    """The real captured node-select response (Plan 07) -- reused, single-entry,
    for every `_select_node()` call in these tests, including the one D-28's
    re-auth issues again after a re-established session."""
    happy_path = load_happy_path_fixtures()
    return next(
        response
        for key, response in happy_path.items()
        if key[0] == "POST" and "NodeID" in dict(key[2]) and "SearchBy" not in dict(key[2])
    )


def _detail_sequence(case_id: str, scenario_name: str = "session-expiry-then-success") -> list[httpx.Response]:
    entry = load_scenario(scenario_name)
    request = httpx.Request("GET", f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}")
    return [httpx.Response(200, request=request, text=step["html"]) for step in entry["sequence"]]


def _search_key_and_response(date_from: str, date_to: str, html: str) -> tuple[SemanticKey, httpx.Response]:
    """Build the `(semantic_key, response)` pair for a search POST over
    `[date_from, date_to]`, with every `SEMANTIC_FIELDS`-whitelisted field
    `_fetch_search_once` actually sends (`SearchBy`/`SearchType`/`SearchMode`/
    `NodeID` too, not just the date fields) -- omitting any of them would
    produce a key `ScriptedTransport` never matches against the real
    outbound request.
    """
    request = httpx.Request(
        "POST",
        SEARCH,
        data={
            "SearchBy": "6",
            "SearchType": "CASE",
            "SearchMode": "FILED",
            "DateFiledOnAfter": date_from,
            "DateFiledOnBefore": date_to,
            "NodeID": NODE["NodeID"],
        },
    )
    return semantic_key(request), httpx.Response(200, request=request, text=html)


# 10-07 retry fix: `fetch_detail` now runs `_ensure_warmed_up()` (one
# throwaway search) before its first GET on a never-searched session --
# every `fetch_detail`-only scenario below (no preceding real `fetch_search`)
# needs this key present in its scripted sequences, or the warm-up itself
# raises `UnmatchedFixtureError`. Content is immaterial; never read.
_WARMUP_KEY, _WARMUP_RESPONSE = _search_key_and_response(
    WARMUP_SEARCH_DATE,
    WARMUP_SEARCH_DATE,
    "<html><body>throwaway warm-up search results</body></html>",
)


class _RecordingScriptedTransport(ScriptedTransport):
    """Records every outbound request before delegating to the scripted
    lookup -- needed to assert the retried request's actual Cookie header,
    independent of which scripted response matched (mirrors
    `tests/test_replay_mode.py::_RecordingReplayTransport`)."""

    def __init__(self, sequences: Mapping[SemanticKey, list[httpx.Response]]) -> None:
        super().__init__(sequences)
        self.recorded_requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.recorded_requests.append(request)
        return super().handle_request(request)


def test_detail_fetch_bounce_once_then_real_page_yields_the_real_page_with_one_reauth():
    """TRAN-06's actual claim: the work item is never lost. The scripted
    `session-expiry-then-success` scenario (Plan 07, D-12) bounces once for
    CaseID 2876734, then serves the real captured detail page -- exactly
    one re-auth must occur, and `fetch_detail` must return the real page's
    HTML (parseable into a `ValidatedCase`), not raise.
    """
    case_id = "2876734"
    entry = load_scenario("session-expiry-then-success")
    detail_key = semantic_key(httpx.Request("GET", f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}"))
    sequences: dict[SemanticKey, list[httpx.Response]] = {
        _SESSION_KEY: [_session_step("old"), _session_step("new")],
        _NODE_KEY: [_node_select_step()],
        _WARMUP_KEY: [_WARMUP_RESPONSE],
        detail_key: _detail_sequence(case_id),
    }
    transport = _RecordingScriptedTransport(sequences)
    source = HttpxOdysseySource(transport=transport, throttle=_fast_throttle())

    html = source.fetch_detail(case_id)

    assert html == entry["sequence"][1]["html"]
    case = parse_case_detail(html, {"case_id": case_id})
    assert isinstance(case, ValidatedCase)
    assert case.case_id == case_id
    assert case.parties

    detail_requests = [r for r in transport.recorded_requests if "CaseDetail.aspx" in str(r.url)]
    assert len(detail_requests) == 2, "the original fetch plus exactly one retry"

    session_requests = [
        r for r in transport.recorded_requests if r.method == "GET" and str(r.url) == SEARCH
    ]
    assert len(session_requests) == 2, "the initial new_session() plus exactly one re-auth"


def test_retried_request_carries_the_new_sessions_cookies_not_the_expired_ones():
    case_id = "2876734"
    detail_key = semantic_key(httpx.Request("GET", f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}"))
    sequences: dict[SemanticKey, list[httpx.Response]] = {
        _SESSION_KEY: [_session_step("old"), _session_step("new")],
        _NODE_KEY: [_node_select_step()],
        _WARMUP_KEY: [_WARMUP_RESPONSE],
        detail_key: _detail_sequence(case_id),
    }
    transport = _RecordingScriptedTransport(sequences)
    source = HttpxOdysseySource(transport=transport, throttle=_fast_throttle())

    source.fetch_detail(case_id)

    detail_requests = [r for r in transport.recorded_requests if "CaseDetail.aspx" in str(r.url)]
    assert len(detail_requests) == 2
    first_cookie = detail_requests[0].headers.get("cookie", "")
    retried_cookie = detail_requests[1].headers.get("cookie", "")
    assert "session-old" in first_cookie
    assert "session-new" in retried_cookie
    assert "session-old" not in retried_cookie


def test_two_consecutive_auth_expired_responses_raise_rather_than_retry_a_third_time():
    """A second consecutive `AuthExpiredError` after a fresh re-auth means
    something other than a TTL expiry is happening -- retried once, then
    raised, never retried a third time (T-01-05: no retry storm against a
    public server)."""
    case_id = "2876734"
    always_bounces = load_scenario("auth-expired")["sequence"][0]["html"]
    detail_request = httpx.Request("GET", f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}")
    detail_key = semantic_key(detail_request)
    sequences: dict[SemanticKey, list[httpx.Response]] = {
        _SESSION_KEY: [_session_step("old"), _session_step("new")],
        _NODE_KEY: [_node_select_step()],
        _WARMUP_KEY: [_WARMUP_RESPONSE],
        detail_key: [
            httpx.Response(200, request=detail_request, text=always_bounces),
            httpx.Response(200, request=detail_request, text=always_bounces),
        ],
    }
    transport = _RecordingScriptedTransport(sequences)
    source = HttpxOdysseySource(transport=transport, throttle=_fast_throttle())

    with pytest.raises(AuthExpiredError):
        source.fetch_detail(case_id)

    detail_requests = [r for r in transport.recorded_requests if "CaseDetail.aspx" in str(r.url)]
    assert len(detail_requests) == 2, "one original attempt plus exactly one retry, never a third"
    session_requests = [
        r for r in transport.recorded_requests if r.method == "GET" and str(r.url) == SEARCH
    ]
    assert len(session_requests) == 2, "exactly one re-auth, not a retry storm"


def test_mid_pagination_expiry_reauths_and_the_collected_row_set_is_complete():
    """A chunk fetch bouncing mid-`collect_all_pages` must not drop that
    chunk's rows -- re-auth resumes it, and the final row set is complete
    across both chunks."""
    full = ("01/01/2026", "01/04/2026")
    chunk1 = ("01/01/2026", "01/02/2026")
    chunk2 = ("01/03/2026", "01/04/2026")

    truncated_key, truncated_response = _search_key_and_response(
        *full,
        "<html><body>--- The search resulted in too many matches to display. "
        "Narrow the search by entering more precise criteria. ---</body></html>",
    )
    chunk1_key, chunk1_response = _search_key_and_response(
        *chunk1, '<html><body><a href="CaseDetail.aspx?CaseID=100">100</a></body></html>'
    )
    chunk2_key, chunk2_response = _search_key_and_response(
        *chunk2, '<html><body><a href="CaseDetail.aspx?CaseID=200">200</a></body></html>'
    )
    auth_bounce_html = load_scenario("auth-expired")["sequence"][0]["html"]
    chunk1_bounce_response = httpx.Response(200, request=chunk1_response.request, text=auth_bounce_html)

    sequences: dict[SemanticKey, list[httpx.Response]] = {
        _SESSION_KEY: [_session_step("old"), _session_step("new")],
        _NODE_KEY: [_node_select_step()],
        truncated_key: [truncated_response],
        chunk1_key: [chunk1_bounce_response, chunk1_response],
        chunk2_key: [chunk2_response],
    }
    transport = _RecordingScriptedTransport(sequences)
    source = HttpxOdysseySource(transport=transport, throttle=_fast_throttle())

    pages = source.collect_all_pages(*full)

    assert pages == [chunk1_response.text, chunk2_response.text]
    assert "CaseID=100" in pages[0]
    assert "CaseID=200" in pages[1]

    session_requests = [
        r for r in transport.recorded_requests if r.method == "GET" and str(r.url) == SEARCH
    ]
    assert len(session_requests) == 2, "one re-auth mid-pagination, not more"


# -- Task 3: passive session-age instrumentation (D-18, LIVE-02) ------------
#
# Verifies HttpxOdysseySource.session_age_s and the two log fields it feeds
# (`session_age_s` on establishment, `expired_session_age_s` on re-auth)
# without altering a single control-flow decision -- every test above this
# marker must keep passing unmodified.


class _FakeClock:
    """Returns each value from a fixed sequence in order, repeating the final
    value once exhausted -- deterministic, no wall-clock wait, mirrors the
    plan's `time_fn` injection seam (`McadTokenAccessor`'s own pattern)."""

    def __init__(self, values: list[float]) -> None:
        self._values = list(values)

    def __call__(self) -> float:
        if len(self._values) > 1:
            return self._values.pop(0)
        return self._values[0]


def test_session_age_s_is_none_before_establishment():
    source = HttpxOdysseySource(transport=ScriptedTransport({}), throttle=_fast_throttle())
    assert source.session_age_s is None


def test_session_age_s_reflects_injected_time_fn_advance():
    clock = _FakeClock([100.0, 1400.0])
    sequences: dict[SemanticKey, list[httpx.Response]] = {_SESSION_KEY: [_session_step("one")]}
    transport = ScriptedTransport(sequences)
    source = HttpxOdysseySource(transport=transport, throttle=_fast_throttle(), time_fn=clock)

    source.new_session()

    assert source.session_age_s == 1300
    assert isinstance(source.session_age_s, int)


def test_new_session_logs_one_record_with_session_age_s_field(caplog):
    sequences: dict[SemanticKey, list[httpx.Response]] = {_SESSION_KEY: [_session_step("one")]}
    transport = ScriptedTransport(sequences)
    source = HttpxOdysseySource(transport=transport, throttle=_fast_throttle())

    with caplog.at_level(logging.INFO, logger="src.sources.odyssey.httpx_source"):
        source.new_session()

    established = [r for r in caplog.records if r.msg == "odyssey session established"]
    assert len(established) == 1
    assert established[0].session_age_s == 0


def test_reauth_logs_expired_session_age_s_captured_before_reset(caplog):
    case_id = "2876734"
    detail_key = semantic_key(httpx.Request("GET", f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}"))
    sequences: dict[SemanticKey, list[httpx.Response]] = {
        _SESSION_KEY: [_session_step("old"), _session_step("new")],
        _NODE_KEY: [_node_select_step()],
        _WARMUP_KEY: [_WARMUP_RESPONSE],
        detail_key: _detail_sequence(case_id),
    }
    transport = _RecordingScriptedTransport(sequences)
    clock = _FakeClock([100.0, 1500.0, 1500.0])
    source = HttpxOdysseySource(transport=transport, throttle=_fast_throttle(), time_fn=clock)

    with caplog.at_level(logging.WARNING, logger="src.sources.odyssey.httpx_source"):
        source.fetch_detail(case_id)

    reauth_records = [r for r in caplog.records if r.msg == "session re-authenticated"]
    assert len(reauth_records) == 1
    assert reauth_records[0].expired_session_age_s == 1400
    assert isinstance(reauth_records[0].expired_session_age_s, int)


def test_no_log_record_leaks_a_session_cookie_name(caplog):
    case_id = "2876734"
    detail_key = semantic_key(httpx.Request("GET", f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}"))
    sequences: dict[SemanticKey, list[httpx.Response]] = {
        _SESSION_KEY: [_session_step("old"), _session_step("new")],
        _NODE_KEY: [_node_select_step()],
        _WARMUP_KEY: [_WARMUP_RESPONSE],
        detail_key: _detail_sequence(case_id),
    }
    transport = _RecordingScriptedTransport(sequences)
    source = HttpxOdysseySource(transport=transport, throttle=_fast_throttle())

    with caplog.at_level(logging.INFO, logger="src.sources.odyssey.httpx_source"):
        source.fetch_detail(case_id)

    forbidden = ("ASP.NET_SessionId", ".ASPXFORMSPUBLICACCESS")
    for record in caplog.records:
        assert not any(name in str(record.msg) for name in forbidden)
        for value in record.__dict__.values():
            assert not any(name in str(value) for name in forbidden)
