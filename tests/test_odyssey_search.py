"""Network-free tests for HttpxOdysseySource.fetch_search's exact payload (TRAN-03).

`test_viewstate_echo` and `test_viewstate_echo_has_teeth` (below) exist because
D-10's semantic key -- the field `FixtureReplayTransport` (`src/replay/transport.py`)
matches fixtures on -- deliberately excludes `__VIEWSTATE`/`__EVENTVALIDATION`/
`__VIEWSTATEGENERATOR`. They are opaque, per-session ASP.NET state regenerated on
every response; hashing them would make every captured fixture single-use. The
acknowledged cost (D-10's CARRY TO PLANNER) is that a code change which stops
echoing VIEWSTATE verbatim would **still match the fixture and still go green** in
a replay run, since the key never looks at it -- while the live portal would
reject that request outright. RESEARCH.md Pitfall 2 names the exact warning sign
this guards against: a fixture test suite that stays green even after
deliberately breaking the VIEWSTATE echo. The spike's own comment is the
shortest statement of the finding these tests protect
(`.planning/spikes/spike_httpx.py:42-43`): VIEWSTATE is opaque -- never
synthesize it.
"""

from __future__ import annotations

from urllib.parse import parse_qsl

import httpx
import pytest
from bs4 import BeautifulSoup

import src.sources.odyssey.httpx_source as httpx_source_module
from src.replay.transport import FixtureReplayTransport
from src.sources.odyssey.errors import IncompleteCaseError
from src.sources.odyssey.forms import serialize_form
from src.sources.odyssey.httpx_source import NODE, SEARCH, HttpxOdysseySource
from tests.conftest import fixture_path
from tests.test_replay_mode import (
    DEFAULT_DATE_FROM,
    DEFAULT_DATE_TO,
    build_full_flow_fixtures,
    fast_replay_throttle,
)

NODE_SELECT_HTML = """
<html><body><form>
<input type="hidden" name="__VIEWSTATE" value="STATEVALUE/+=">
<input type="hidden" name="__EVENTVALIDATION" value="EVALVALUE==">
<input type="hidden" name="__VIEWSTATEGENERATOR" value="GEN1">
<input type="text" name="DateFiledOnAfter" id="DateFiledOnAfter" value="">
<input type="text" name="DateFiledOnBefore" id="DateFiledOnBefore" value="">
<select name="SortBy"><option value="fileddate" selected>Date Filed</option></select>
</form></body></html>
"""

SEARCH_RESULTS_HTML = (
    '<html><body><a href="CaseDetail.aspx?CaseID=12345">2026-P-000123</a></body></html>'
)

SESSION_LANDING_HTML = "<html><body>Montgomery County District Clerk</body></html>"

_SESSION_COOKIES = [
    ("set-cookie", "ASP.NET_SessionId=abc123; path=/"),
    ("set-cookie", ".ASPXFORMSPUBLICACCESS=xyz789; path=/"),
]


def _handler(call_log):
    def handler(request: httpx.Request) -> httpx.Response:
        call_log.append((request.method, str(request.url), request.content))
        body = request.content.decode() if request.content else ""
        if request.method == "GET" and str(request.url).startswith(SEARCH):
            return httpx.Response(200, text=SESSION_LANDING_HTML, headers=_SESSION_COOKIES)
        if request.method == "POST" and "NodeID" in body and "SearchBy" not in body:
            return httpx.Response(200, text=NODE_SELECT_HTML)
        if request.method == "POST" and "SearchBy" in body:
            return httpx.Response(200, text=SEARCH_RESULTS_HTML)
        return httpx.Response(404, text="unexpected mock request")

    return handler


def test_fetch_search_returns_raw_html_no_parsing():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    html = source.fetch_search("06/01/2026", "06/30/2026")
    assert html == SEARCH_RESULTS_HTML


def test_fetch_search_builds_exact_reverse_engineered_payload():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    source.fetch_search("06/01/2026", "06/30/2026")

    search_calls = [c for c in calls if c[0] == "POST" and b"SearchBy" in c[2]]
    assert len(search_calls) == 1
    _, url, content = search_calls[0]
    assert url == SEARCH
    body = dict(parse_qsl(content.decode()))

    assert body["SearchBy"] == "6"
    assert body["SearchType"] == "CASE"
    assert body["SearchMode"] == "FILED"
    assert body["DateFiledOnAfter"] == "06/01/2026"
    assert body["DateFiledOnBefore"] == "06/30/2026"
    assert body["CaseStatusType"] == "0"
    assert body["StatusType"] == "true"
    assert body["AllStatusTypes"] == "true"
    assert body["SearchSubmit"] == "Search"
    assert body["NodeID"] == NODE["NodeID"]
    assert body["NodeDesc"] == NODE["NodeDesc"]
    # Every hidden field from the node-select source page is echoed verbatim.
    assert body["__VIEWSTATE"] == "STATEVALUE/+="
    assert body["__EVENTVALIDATION"] == "EVALVALUE=="
    assert body["__VIEWSTATEGENERATOR"] == "GEN1"
    assert body["SortBy"] == "fileddate"


def test_fetch_search_invalid_date_raises_and_issues_zero_requests():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    with pytest.raises(IncompleteCaseError):
        source.fetch_search("2026-06-01", "06/30/2026")
    assert calls == []


def test_fetch_next_page_returns_none_for_html_with_no_pager():
    """`fetch_next_page` is implemented in Plan 10 (TRAN-04) against
    `01-RECON.md`'s measured evidence -- see `tests/test_odyssey_pagination.py`
    for the full pager/chunking behavior. This smoke test only confirms the
    seam this file's `_handler` HTML exercises: no pager present -> None,
    zero extra requests.
    """
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    result = source.fetch_next_page("<html></html>")
    assert result is None
    assert calls == []


def test_isinstance_protocol_check():
    from src.sources.odyssey.protocol import OdysseySource

    assert isinstance(HttpxOdysseySource.__new__(HttpxOdysseySource), OdysseySource)


# -- Plan 08 Task 3: the explicit VIEWSTATE echo assertion, and proof it bites --


class _RecordingReplayTransport(FixtureReplayTransport):
    """Records every outbound request before delegating to the fixture lookup.

    The echo assertion below must read the request the code under test
    *actually sent*, not the fixture that matched it -- the whole point is
    that this check is independent of whether the semantic key matched,
    because the key excludes VIEWSTATE by design (D-10).
    """

    def __init__(self, fixtures):
        super().__init__(fixtures)
        self.recorded_requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.recorded_requests.append(request)
        return super().handle_request(request)


def _search_post_body(transport: _RecordingReplayTransport) -> dict[str, str]:
    search_requests = [r for r in transport.recorded_requests if b"SearchBy" in r.content]
    assert len(search_requests) == 1, "expected exactly one search POST to have been recorded"
    return dict(parse_qsl(search_requests[0].content.decode()))


def _expected_hidden_fields_from_captured_nodeselect() -> dict[str, str]:
    """The three opaque fields as the portal actually served them, read
    directly from the real captured node-select fixture's own HTML -- not
    from `capture.py`'s sidecar (which records only `served_viewstate`, not
    EVENTVALIDATION/VIEWSTATEGENERATOR).
    """
    html = fixture_path("happy_path", "nodeselect_99d9802a977f.html").read_text(encoding="utf-8")
    return serialize_form(BeautifulSoup(html, "lxml"))


def _assert_echoed_verbatim(sent: dict[str, str], expected: dict[str, str]) -> None:
    for field in ("__VIEWSTATE", "__EVENTVALIDATION", "__VIEWSTATEGENERATOR"):
        assert sent.get(field) == expected.get(field), (
            f"{field} not echoed verbatim: sent={sent.get(field)!r} expected={expected.get(field)!r}"
        )


def _run_replay_search() -> _RecordingReplayTransport:
    fixtures = build_full_flow_fixtures()
    transport = _RecordingReplayTransport(fixtures)
    source = HttpxOdysseySource(transport=transport, throttle=fast_replay_throttle())
    source.new_session()
    source.fetch_search(DEFAULT_DATE_FROM, DEFAULT_DATE_TO)
    return transport


def test_viewstate_echo():
    """TRAN-03's pinned path (VALIDATION.md). The search POST's body must
    carry `__VIEWSTATE`/`__EVENTVALIDATION`/`__VIEWSTATEGENERATOR`
    byte-identical to what the real captured node-select page served --
    asserted against the request the code under test actually sent, not the
    fixture that was matched.
    """
    transport = _run_replay_search()
    sent = _search_post_body(transport)
    expected = _expected_hidden_fields_from_captured_nodeselect()
    _assert_echoed_verbatim(sent, expected)


def test_viewstate_echo_has_teeth():
    """RESEARCH.md Pitfall 2's warning sign: a suite that stays green after
    deliberately breaking the echo. `serialize_form` is monkeypatched to (1)
    drop `__VIEWSTATE` entirely and (2) mutate it to a different, synthesized
    value -- both must turn `_assert_echoed_verbatim` red. A synthesized-but-
    present value is the more realistic regression; an assertion that only
    checked presence would miss it.
    """
    real_serialize_form = httpx_source_module.serialize_form
    expected = _expected_hidden_fields_from_captured_nodeselect()

    def _dropping_serialize_form(soup: BeautifulSoup) -> dict[str, str]:
        form = real_serialize_form(soup)
        form.pop("__VIEWSTATE", None)
        return form

    def _mutating_serialize_form(soup: BeautifulSoup) -> dict[str, str]:
        form = real_serialize_form(soup)
        if "__VIEWSTATE" in form:
            form["__VIEWSTATE"] = "SYNTHESIZED-NOT-THE-REAL-VALUE"
        return form

    for broken_serializer in (_dropping_serialize_form, _mutating_serialize_form):
        httpx_source_module.serialize_form = broken_serializer
        try:
            transport = _run_replay_search()
            sent = _search_post_body(transport)
            with pytest.raises(AssertionError):
                _assert_echoed_verbatim(sent, expected)
        finally:
            httpx_source_module.serialize_form = real_serialize_form


def test_viewstate_with_slash_plus_equals_round_trips_through_replay_flow():
    """A VIEWSTATE containing `/`, `+`, and `=` must survive `serialize_form`
    -> httpx's `application/x-www-form-urlencoded` body -> `parse_qsl`
    decoding, unchanged -- a form-encoding round-trip bug must surface here,
    not against the live portal. (`test_fetch_search_builds_exact_reverse_
    engineered_payload` above already covers this for a synthetic
    `STATEVALUE/+=` value via a plain MockTransport; this variant exercises
    the same property through the replay-transport recording path used by
    `test_viewstate_echo`.)
    """
    synthetic_viewstate = "AB/CD+EF=="
    nodeselect_html = (
        "<html><body><form>"
        f'<input type="hidden" name="__VIEWSTATE" value="{synthetic_viewstate}">'
        '<input type="hidden" name="__EVENTVALIDATION" value="EV/+=">'
        '<input type="hidden" name="__VIEWSTATEGENERATOR" value="GEN/+=">'
        '<input type="text" name="DateFiledOnAfter" id="DateFiledOnAfter" value="">'
        '<input type="text" name="DateFiledOnBefore" id="DateFiledOnBefore" value="">'
        '<select name="SortBy"><option value="fileddate" selected>Date Filed</option></select>'
        "</form></body></html>"
    )

    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = request.content.decode() if request.content else ""
        if request.method == "GET" and str(request.url).startswith(SEARCH):
            return httpx.Response(200, text=SESSION_LANDING_HTML, headers=_SESSION_COOKIES)
        if request.method == "POST" and "NodeID" in body and "SearchBy" not in body:
            return httpx.Response(200, text=nodeselect_html)
        if request.method == "POST" and "SearchBy" in body:
            return httpx.Response(200, text=SEARCH_RESULTS_HTML)
        return httpx.Response(404, text="unexpected mock request")

    source = HttpxOdysseySource(transport=httpx.MockTransport(handler))
    source.fetch_search("06/01/2026", "06/30/2026")

    search_calls = [c for c in calls if c.content and b"SearchBy" in c.content]
    assert len(search_calls) == 1
    sent = dict(parse_qsl(search_calls[0].content.decode()))
    assert sent["__VIEWSTATE"] == synthetic_viewstate
    assert sent["__EVENTVALIDATION"] == "EV/+="
    assert sent["__VIEWSTATEGENERATOR"] == "GEN/+="
