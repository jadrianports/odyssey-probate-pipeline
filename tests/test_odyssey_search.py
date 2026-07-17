"""Network-free tests for HttpxOdysseySource.fetch_search's exact payload (TRAN-03)."""

from __future__ import annotations

from urllib.parse import parse_qsl

import httpx
import pytest

from src.sources.odyssey.errors import IncompleteCaseError
from src.sources.odyssey.httpx_source import NODE, SEARCH, HttpxOdysseySource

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


def test_fetch_next_page_raises_not_implemented():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_handler(calls)))
    with pytest.raises(NotImplementedError):
        source.fetch_next_page("<html></html>")


def test_isinstance_protocol_check():
    from src.sources.odyssey.protocol import OdysseySource

    assert isinstance(HttpxOdysseySource.__new__(HttpxOdysseySource), OdysseySource)
