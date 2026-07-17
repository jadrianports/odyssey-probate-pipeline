"""Tests for Odyssey pagination (TRAN-04) -- pager detection and date-range
chunking against the truncation-cap signal.

`01-RECON.md` § Pagination Mechanics (Plan 06's live measurement) is the
measured truth this module is built against, not RESEARCH.md's `__doPostBack`
hypothesis: the Date-Filed search (`SearchBy=6`/`SearchMode=FILED`) does not
paginate via a WebForms pager at all -- it hard-caps at 200 rows and serves
the literal truncation warning below in place of a pager. `is_truncated`'s
"real captured evidence" test reads that warning straight out of a real
captured search fixture (`tests/fixtures/happy_path/search_bcf4f7431282.html`),
not a hand-built literal, so the signal this module keys on is proven against
what the portal actually said.

`find_next_page`/`fetch_next_page`'s generic WebForms-pager mechanism is
still exercised here with hand-built pager HTML (per this plan's own
action text) -- it is defensive/portal-agnostic, never triggered for the
real search type this phase covers, but must behave correctly if a future
search type or portal update ever does paginate this way.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl

import httpx
import pytest

from src.sources.odyssey.errors import IncompleteCaseError
from src.sources.odyssey.httpx_source import SEARCH, HttpxOdysseySource, _split_date_range
from src.sources.odyssey.pager import (
    TRUNCATION_WARNING,
    NextPageRequest,
    PaginationLoopError,
    find_next_page,
    is_truncated,
)
from tests.conftest import load_fixture

# -- shared fixtures/handlers -------------------------------------------------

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

SESSION_LANDING_HTML = "<html><body>Montgomery County District Clerk</body></html>"

_SESSION_COOKIES = [
    ("set-cookie", "ASP.NET_SessionId=abc123; path=/"),
    ("set-cookie", ".ASPXFORMSPUBLICACCESS=xyz789; path=/"),
]

ZERO_RESULT_HTML = "<html><body><b>No Records Found</b></body></html>"

_CASE_ID_RE = re.compile(r"CaseID=(\d+)")


def _case_ids(html: str) -> list[str]:
    return _CASE_ID_RE.findall(html)


def _search_page(case_ids: list[str], *, truncated: bool = False) -> str:
    anchors = "".join(f'<a href="CaseDetail.aspx?CaseID={cid}">{cid}</a>' for cid in case_ids)
    warning = f"<tr><td>--- {TRUNCATION_WARNING} ---</td></tr>" if truncated else ""
    return f"<html><body>{warning}{anchors}</body></html>"


def _paginated_handler(search_responses: dict, calls: list, pager_response: str | None = None):
    """Route requests to canned responses keyed by (DateFiledOnAfter, DateFiledOnBefore).

    `pager_response`, when set, answers any POST carrying `__EVENTTARGET`
    (a `fetch_next_page` postback) with that fixed HTML -- used to exercise
    the generic WebForms-pager path independently of date-range chunking.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        body = request.content.decode() if request.content else ""
        if request.method == "GET" and str(request.url).startswith(SEARCH):
            return httpx.Response(200, text=SESSION_LANDING_HTML, headers=_SESSION_COOKIES)
        if request.method == "POST" and "__EVENTTARGET" in body and pager_response is not None:
            return httpx.Response(200, text=pager_response)
        if request.method == "POST" and "NodeID" in body and "SearchBy" not in body:
            return httpx.Response(200, text=NODE_SELECT_HTML)
        if request.method == "POST" and "SearchBy" in body:
            fields = dict(parse_qsl(body))
            key = (fields.get("DateFiledOnAfter"), fields.get("DateFiledOnBefore"))
            html = search_responses.get(key)
            if html is None:
                return httpx.Response(404, text=f"unexpected mock search range {key}")
            return httpx.Response(200, text=html)
        return httpx.Response(404, text="unexpected mock request")

    return handler


def _search_call_count(calls: list) -> int:
    return sum(1 for _, _, content in calls if content and b"SearchBy" in content)


# -- find_next_page: pure-function tests over hand-built pager HTML ----------


def test_find_next_page_returns_none_when_no_pager_element_present():
    html = "<html><body><a href=\"CaseDetail.aspx?CaseID=1\">1</a></body></html>"
    assert find_next_page(html) is None


def test_find_next_page_returns_none_when_pager_has_no_next_link():
    html = (
        "<html><body>"
        '<a class="PagerHyperlinkStyle" '
        "href=\"javascript:__doPostBack('ctl00$gvResults','Page$0')\">Previous</a>"
        "</body></html>"
    )
    assert find_next_page(html) is None


def test_find_next_page_returns_request_params_when_next_link_present():
    html = (
        "<html><body>"
        '<a class="PagerHyperlinkStyle" '
        "href=\"javascript:__doPostBack('ctl00$gvResults','Page$2')\">Next</a>"
        "</body></html>"
    )
    result = find_next_page(html)
    assert result == NextPageRequest(event_target="ctl00$gvResults", event_argument="Page$2")


# -- is_truncated: the actual TRAN-04 signal, proven against real evidence ---


def test_is_truncated_true_against_real_captured_truncation_fixture():
    """The measured evidence, not a hand-built literal: this real captured
    search fixture is one of `01-RECON.md`'s five measured date-range
    widths that hit the 200-row cap.
    """
    html = load_fixture("happy_path", "search_bcf4f7431282.html")
    assert is_truncated(html)


def test_is_truncated_false_when_warning_absent():
    assert not is_truncated(_search_page(["1", "2", "3"]))


def test_is_truncated_false_on_zero_result_page():
    assert not is_truncated(ZERO_RESULT_HTML)


# -- fetch_next_page: the generic WebForms-pager mechanism -------------------


def test_fetch_next_page_returns_none_and_issues_zero_requests_when_no_pager():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_paginated_handler({}, calls)))
    result = source.fetch_next_page(_search_page(["1"]))
    assert result is None
    assert calls == []


def test_fetch_next_page_builds_eventtarget_and_echoes_hidden_fields():
    calls: list = []
    pager_html = (
        "<html><body><form>"
        '<input type="hidden" name="__VIEWSTATE" value="PAGE1STATE/+=">'
        '<input type="hidden" name="__EVENTVALIDATION" value="PAGE1EVAL==">'
        '<input type="hidden" name="__VIEWSTATEGENERATOR" value="PAGE1GEN">'
        '<a class="PagerHyperlinkStyle" '
        "href=\"javascript:__doPostBack('ctl00$gvResults','Page$2')\">Next</a>"
        "</form></body></html>"
    )
    page2_html = _search_page(["999"])
    source = HttpxOdysseySource(
        transport=httpx.MockTransport(_paginated_handler({}, calls, pager_response=page2_html))
    )
    result = source.fetch_next_page(pager_html)
    assert result == page2_html

    pager_calls = [c for c in calls if c[2] and b"__EVENTTARGET" in c[2]]
    assert len(pager_calls) == 1
    sent = dict(parse_qsl(pager_calls[0][2].decode()))
    assert sent["__EVENTTARGET"] == "ctl00$gvResults"
    assert sent["__EVENTARGUMENT"] == "Page$2"
    assert sent["__VIEWSTATE"] == "PAGE1STATE/+="
    assert sent["__EVENTVALIDATION"] == "PAGE1EVAL=="
    assert sent["__VIEWSTATEGENERATOR"] == "PAGE1GEN"


# -- collect_all_pages: the actual TRAN-04 mechanism (date-range chunking) ---


def test_collect_all_pages_zero_result_yields_zero_rows_and_one_request():
    calls: list = []
    responses = {("06/01/2026", "06/30/2026"): ZERO_RESULT_HTML}
    source = HttpxOdysseySource(transport=httpx.MockTransport(_paginated_handler(responses, calls)))
    pages = source.collect_all_pages("06/01/2026", "06/30/2026")
    assert pages == [ZERO_RESULT_HTML]
    assert _case_ids("".join(pages)) == []
    assert _search_call_count(calls) == 1


def test_collect_all_pages_single_page_under_cap_issues_no_extra_request():
    calls: list = []
    html = _search_page(["10", "11", "12"])
    responses = {("06/01/2026", "06/30/2026"): html}
    source = HttpxOdysseySource(transport=httpx.MockTransport(_paginated_handler(responses, calls)))
    pages = source.collect_all_pages("06/01/2026", "06/30/2026")
    assert pages == [html]
    assert _search_call_count(calls) == 1


def test_collect_all_pages_exactly_at_cap_but_not_truncated_issues_no_extra_request():
    """No truncation warning present is the whole signal -- a large row
    count alone must not trigger chunking (01-RECON.md: it's the literal
    warning that matters, not a row-count heuristic)."""
    calls: list = []
    html = _search_page([str(i) for i in range(200)], truncated=False)
    responses = {("06/01/2026", "06/30/2026"): html}
    source = HttpxOdysseySource(transport=httpx.MockTransport(_paginated_handler(responses, calls)))
    pages = source.collect_all_pages("06/01/2026", "06/30/2026")
    assert pages == [html]
    assert _search_call_count(calls) == 1


def test_collect_all_pages_truncated_range_chunks_by_date_and_concatenates_in_order():
    full = ("01/01/2026", "01/04/2026")
    chunk1 = ("01/01/2026", "01/02/2026")
    chunk2 = ("01/03/2026", "01/04/2026")
    # Guard the test's own fixture data against a future change to the split
    # algorithm silently making these hand-picked date ranges wrong.
    assert _split_date_range(*full) == (chunk1[1], chunk2[0])

    truncated_html = _search_page(["1", "2"], truncated=True)
    chunk1_html = _search_page(["100", "101"])
    chunk2_html = _search_page(["200", "201"])
    calls: list = []
    responses = {
        full: truncated_html,
        chunk1: chunk1_html,
        chunk2: chunk2_html,
    }
    source = HttpxOdysseySource(transport=httpx.MockTransport(_paginated_handler(responses, calls)))
    pages = source.collect_all_pages(*full)

    assert pages == [chunk1_html, chunk2_html]
    all_ids = _case_ids("".join(pages))
    assert all_ids == ["100", "101", "200", "201"], "page-1 (earlier chunk) rows must precede page-2 rows"
    assert _search_call_count(calls) == 3  # the truncated top-level fetch + the two narrowed chunks


def test_collect_all_pages_single_day_still_truncated_raises_typed_error_not_infinite_loop():
    calls: list = []
    responses = {("06/15/2026", "06/15/2026"): _search_page(["1"], truncated=True)}
    source = HttpxOdysseySource(transport=httpx.MockTransport(_paginated_handler(responses, calls)))
    with pytest.raises(PaginationLoopError):
        source.collect_all_pages("06/15/2026", "06/15/2026")
    assert _search_call_count(calls) == 1  # fails fast, does not recurse forever


def test_collect_all_pages_non_terminating_generic_pager_raises_typed_error():
    """A next-page response identical to the page that produced it must
    raise rather than loop forever (T-01-05) -- exercised through the
    generic WebForms-pager path, since 01-RECON.md confirms this search
    type never actually presents one."""
    calls: list = []
    looping_page = (
        "<html><body><form>"
        '<input type="hidden" name="__VIEWSTATE" value="LOOP/+=">'
        '<input type="hidden" name="__EVENTVALIDATION" value="LOOPEVAL==">'
        '<input type="hidden" name="__VIEWSTATEGENERATOR" value="LOOPGEN">'
        '<a class="PagerHyperlinkStyle" '
        "href=\"javascript:__doPostBack('ctl00$gvResults','Page$2')\">Next</a>"
        "</form></body></html>"
    )
    responses = {("06/01/2026", "06/30/2026"): looping_page}
    source = HttpxOdysseySource(
        transport=httpx.MockTransport(
            _paginated_handler(responses, calls, pager_response=looping_page)
        )
    )
    with pytest.raises(PaginationLoopError):
        source.collect_all_pages("06/01/2026", "06/30/2026")


def test_collect_all_pages_invalid_date_raises_and_issues_zero_requests():
    calls: list = []
    source = HttpxOdysseySource(transport=httpx.MockTransport(_paginated_handler({}, calls)))
    with pytest.raises(IncompleteCaseError):
        source.collect_all_pages("2026-06-01", "06/30/2026")
    assert calls == []


def test_every_pagination_request_is_throttled():
    class _CountingThrottle:
        def __init__(self) -> None:
            self.calls = 0

        def acquire(self, host_key: str) -> None:
            assert host_key == "odyssey"
            self.calls += 1

    calls: list = []
    full = ("01/01/2026", "01/04/2026")
    chunk1 = ("01/01/2026", "01/02/2026")
    chunk2 = ("01/03/2026", "01/04/2026")
    responses = {
        full: _search_page(["1"], truncated=True),
        chunk1: _search_page(["100"]),
        chunk2: _search_page(["200"]),
    }
    throttle = _CountingThrottle()
    source = HttpxOdysseySource(
        transport=httpx.MockTransport(_paginated_handler(responses, calls)), throttle=throttle
    )
    source.collect_all_pages(*full)
    # session GET + node-select POST + 3 search POSTs (truncated top-level + 2 chunks)
    assert throttle.calls == len(calls) == 5
