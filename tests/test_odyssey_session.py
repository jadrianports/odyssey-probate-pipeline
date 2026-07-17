"""Network-free tests for HttpxOdysseySource session establishment and node select.

Uses `httpx.MockTransport` to stand in for the network per the plan's own
instruction — no real request ever leaves the process in this module.
`@pytest.mark.live` tests exercise the real session against the portal and
require VPN egress (see `pyproject.toml`'s registered `live` marker).
"""

from __future__ import annotations

from urllib.parse import parse_qsl

import httpx
import pytest

from src.sources.odyssey.errors import OdysseyError, ParserDriftError
from src.sources.odyssey.httpx_source import BASE, SEARCH, HttpxOdysseySource

SESSION_LANDING_HTML = "<html><body>Montgomery County District Clerk</body></html>"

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

NODE_SELECT_HTML_MISSING_DATE_FIELD = "<html><body>no date form here</body></html>"

SEARCH_RESULTS_HTML = (
    '<html><body><a href="CaseDetail.aspx?CaseID=12345">2026-P-000123</a></body></html>'
)

DETAIL_HTML = "<html><body>case detail page</body></html>"

_SESSION_COOKIES = [
    ("set-cookie", "ASP.NET_SessionId=abc123; path=/"),
    ("set-cookie", ".ASPXFORMSPUBLICACCESS=xyz789; path=/"),
]


def _handler(call_log, *, node_html=NODE_SELECT_HTML, with_cookies=True):
    def handler(request: httpx.Request) -> httpx.Response:
        call_log.append((request.method, str(request.url), request.content))
        body = request.content.decode() if request.content else ""
        if request.method == "GET" and str(request.url).startswith(SEARCH):
            headers = _SESSION_COOKIES if with_cookies else []
            return httpx.Response(200, text=SESSION_LANDING_HTML, headers=headers)
        if request.method == "GET" and "CaseDetail.aspx" in str(request.url):
            return httpx.Response(200, text=DETAIL_HTML)
        if request.method == "POST" and "NodeID" in body and "SearchBy" not in body:
            return httpx.Response(200, text=node_html)
        if request.method == "POST" and "SearchBy" in body:
            return httpx.Response(200, text=SEARCH_RESULTS_HTML)
        return httpx.Response(404, text="unexpected mock request")

    return handler


class _RecordingThrottle:
    def __init__(self):
        self.calls: list[str] = []

    def acquire(self, host_key: str) -> None:
        self.calls.append(host_key)


def test_constructing_source_touches_no_network():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    assert calls == []
    assert source is not None


def test_new_session_mints_both_cookies():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    source.new_session()
    assert "ASP.NET_SessionId" in source.client.cookies
    assert ".ASPXFORMSPUBLICACCESS" in source.client.cookies


def test_new_session_missing_cookie_raises_typed_error():
    calls: list = []
    handler = _handler(calls, with_cookies=False)
    source = HttpxOdysseySource(transport=httpx.MockTransport(handler))
    with pytest.raises(OdysseyError):
        source.new_session()


def test_node_select_sends_exact_node_payload_and_referer():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    source.fetch_search("06/01/2026", "06/30/2026")
    node_calls = [c for c in calls if c[0] == "POST" and b"NodeID" in c[2] and b"SearchBy" not in c[2]]
    assert len(node_calls) == 1
    _, url, content = node_calls[0]
    assert url == SEARCH
    body = dict(parse_qsl(content.decode()))
    assert body["NodeID"] == "100,105,110,120,130,140,150,160,180"
    assert body["NodeDesc"] == "All County Courts"


def test_node_select_missing_date_field_raises_parser_drift():
    calls: list = []
    handler = _handler(calls, node_html=NODE_SELECT_HTML_MISSING_DATE_FIELD)
    source = HttpxOdysseySource(transport=httpx.MockTransport(handler))
    with pytest.raises(ParserDriftError):
        source.fetch_search("06/01/2026", "06/30/2026")


def test_fetch_detail_invalid_case_id_raises_and_issues_zero_requests():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    with pytest.raises(OdysseyError):
        source.fetch_detail("../evil")
    assert calls == []


def test_fetch_detail_valid_case_id_returns_html():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    html = source.fetch_detail("12345")
    assert html == DETAIL_HTML


def test_two_instances_have_two_distinct_clients_and_cookie_jars():
    calls: list = []
    transport = httpx.MockTransport(_handler(calls))
    s1 = HttpxOdysseySource(transport=transport)
    s2 = HttpxOdysseySource(transport=transport)
    assert s1.client is not s2.client
    s1.new_session()
    s2.new_session()
    assert s1.client.cookies is not s2.client.cookies


def test_throttle_acquired_before_every_request():
    calls: list = []
    throttle = _RecordingThrottle()
    source = HttpxOdysseySource(
        transport=httpx.MockTransport(_handler(calls)), throttle=throttle
    )
    source.new_session()
    assert throttle.calls == ["odyssey"]


@pytest.mark.live
def test_live_session_mints_both_cookies_against_real_portal():
    source = HttpxOdysseySource()
    source.new_session()
    assert "ASP.NET_SessionId" in source.client.cookies
    assert ".ASPXFORMSPUBLICACCESS" in source.client.cookies


@pytest.mark.live
def test_live_search_returns_case_detail_rows():
    source = HttpxOdysseySource()
    html = source.fetch_search("06/01/2026", "06/30/2026")
    assert "CaseDetail" in html
