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
from src.sources.odyssey.httpx_source import SEARCH, HttpxOdysseySource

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

# The real ~2,843-byte stub Odyssey's CaseDetail.aspx silently serves to a
# session that has never performed a search (10-07 retry root cause, see
# 10-FRICTION-LOG.md). Generic system-message copy, not PII -- safe to
# reproduce verbatim. It carries NEITHER of classify_response's auth-expired
# markers (`Login.aspx`, `name="DateFiledOnAfter"`), so it silently fell
# through undetected to the parser layer and masqueraded as ParserDriftError.
PUBLIC_ACCESS_ERROR_HTML = (
    "<html><body>Public Access Error - An error occurred while processing "
    "your request. Please contact your system administrator. "
    "Odyssey User Configured SiteID Configured (PROD2023) Mode ISAPI"
    "</body></html>"
)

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


def _handler_requiring_search_before_detail(call_log, searched=None):
    """Mimics the real portal's actual behavior (10-07 retry reproduction):
    `CaseDetail.aspx` serves `PUBLIC_ACCESS_ERROR_HTML` until a search POST
    has completed in this session, then serves `DETAIL_HTML` for every
    subsequent detail GET."""
    state = searched if searched is not None else {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        call_log.append((request.method, str(request.url), request.content))
        body = request.content.decode() if request.content else ""
        if request.method == "GET" and str(request.url).startswith(SEARCH):
            return httpx.Response(200, text=SESSION_LANDING_HTML, headers=_SESSION_COOKIES)
        if request.method == "POST" and "NodeID" in body and "SearchBy" not in body:
            return httpx.Response(200, text=NODE_SELECT_HTML)
        if request.method == "POST" and "SearchBy" in body:
            state["done"] = True
            return httpx.Response(200, text=SEARCH_RESULTS_HTML)
        if request.method == "GET" and "CaseDetail.aspx" in str(request.url):
            if not state["done"]:
                return httpx.Response(200, text=PUBLIC_ACCESS_ERROR_HTML)
            return httpx.Response(200, text=DETAIL_HTML)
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


def test_fetch_detail_warms_up_session_with_a_search_before_first_detail_fetch():
    """10-07 retry fix: a worker session that has never searched must not
    get the real `CaseDetail.aspx` GET rejected with the silent error-page
    stub. `fetch_detail` must perform a warm-up search first."""
    calls: list = []
    source = HttpxOdysseySource(
        transport=httpx.MockTransport(_handler_requiring_search_before_detail(calls))
    )
    html = source.fetch_detail("12345")
    assert html == DETAIL_HTML
    assert PUBLIC_ACCESS_ERROR_HTML not in html

    search_index = next(
        i for i, c in enumerate(calls) if c[0] == "POST" and b"SearchBy" in c[2]
    )
    detail_index = next(
        i for i, c in enumerate(calls) if c[0] == "GET" and "CaseDetail.aspx" in c[1]
    )
    assert search_index < detail_index


def test_warmup_search_runs_once_per_session_not_per_item():
    """The warm-up search must be a one-time per-session cost, not a
    per-item tax -- politeness budget must stay ~one search per worker
    session (~8 per run), negligible against 212 detail fetches."""
    calls: list = []
    source = HttpxOdysseySource(
        transport=httpx.MockTransport(_handler_requiring_search_before_detail(calls))
    )
    source.fetch_detail("111")
    source.fetch_detail("222")
    search_posts = [c for c in calls if c[0] == "POST" and b"SearchBy" in c[2]]
    assert len(search_posts) == 1


def test_warmup_search_reruns_after_reauth_resets_the_session():
    """A reauth mints a genuinely new session -- the prior session's search
    context does not carry over, so the warm-up must run again before the
    retried detail fetch, not just once ever."""
    calls: list = []
    state = {"done": False}
    handler = _handler_requiring_search_before_detail(calls, state)

    def reauth_aware_handler(request: httpx.Request) -> httpx.Response:
        # A second detail GET bounces to Login.aspx once, forcing exactly
        # one reauth -- simulating a genuine AuthExpiredError mid-harvest.
        if (
            request.method == "GET"
            and "CaseDetail.aspx" in str(request.url)
            and "222" in str(request.url)
            and not reauth_aware_handler.bounced
        ):
            reauth_aware_handler.bounced = True
            calls.append((request.method, str(request.url), request.content))
            state["done"] = False  # the new session has no search context yet
            return httpx.Response(200, text='<html><body>Login.aspx</body></html>')
        return handler(request)

    reauth_aware_handler.bounced = False

    source = HttpxOdysseySource(transport=httpx.MockTransport(reauth_aware_handler))
    source.fetch_detail("111")
    html = source.fetch_detail("222")
    assert html == DETAIL_HTML

    search_posts = [c for c in calls if c[0] == "POST" and b"SearchBy" in c[2]]
    # One warm-up search for the first session, one more after the reauth
    # minted a fresh session -- never zero, never per-item.
    assert len(search_posts) == 2


def test_public_access_error_stub_classifies_as_session_unauthorized_not_parser_drift():
    """Regression pin for the 10-07 retry root cause (10-FRICTION-LOG.md),
    updated for Phase 11 D-07/D-08.

    Before this fix, `classify_response` found no signal at all in the stub
    -- neither `BlockedError` nor `AuthExpiredError` -- so it fell through
    undetected all the way to the parser, where it read as
    `ParserDriftError` (no `PIr0`-id structural anchors), burning the item
    with no retry budget (`src/queue/worker.py` D-09). `classify_response`
    now recognizes the stub's two markers together
    (`_SESSION_UNAUTHORIZED_MARKERS`) and raises `SessionUnauthorizedError`
    at the transport classification seam, before any parse -- the stub no
    longer reaches the parser at all in the real `fetch_detail` path (see
    `test_detail_fetch_on_public_access_stub_does_not_reauth` below for that
    proof against the actual transport method).

    The second half below is a narrower, purely hypothetical pin: IF
    `parse_case_detail` were ever called directly on this HTML, bypassing
    `classify_response` entirely, it would still raise `ParserDriftError`
    -- the parser itself is byte-unchanged by this plan (D-08's
    auditable-by-diff claim); only the transport-layer classification
    changed.
    """
    from src.sources.odyssey.errors import SessionUnauthorizedError, classify_response

    with pytest.raises(SessionUnauthorizedError):
        classify_response(PUBLIC_ACCESS_ERROR_HTML, None, case_id="12345")

    from src.sources.odyssey.parser import parse_case_detail

    with pytest.raises(ParserDriftError):
        parse_case_detail(
            PUBLIC_ACCESS_ERROR_HTML, {"case_id": "12345", "case_number": "26-1-P"}
        )


def _handler_case_never_authorized(call_log):
    """A session that searches successfully (warm-up satisfied) but whose
    target CaseID never appeared in a rendered result -- every detail GET
    still gets the stub, regardless of warm-up state. Mirrors D-02's
    documented failure mode: a search happening is not sufficient, only a
    search whose rendered results contain the target case authorizes it."""

    def handler(request: httpx.Request) -> httpx.Response:
        call_log.append((request.method, str(request.url), request.content))
        body = request.content.decode() if request.content else ""
        if request.method == "GET" and str(request.url).startswith(SEARCH):
            return httpx.Response(200, text=SESSION_LANDING_HTML, headers=_SESSION_COOKIES)
        if request.method == "POST" and "NodeID" in body and "SearchBy" not in body:
            return httpx.Response(200, text=NODE_SELECT_HTML)
        if request.method == "POST" and "SearchBy" in body:
            return httpx.Response(200, text=SEARCH_RESULTS_HTML)
        if request.method == "GET" and "CaseDetail.aspx" in str(request.url):
            return httpx.Response(200, text=PUBLIC_ACCESS_ERROR_HTML)
        return httpx.Response(404, text="unexpected mock request")

    return handler


def test_detail_fetch_on_public_access_stub_does_not_reauth():
    """D-08 proven against the real transport method, not just
    `classify_response` in isolation: a detail fetch that receives the stub
    body raises `SessionUnauthorizedError` out of `HttpxOdysseySource`, and
    the re-auth retry does not fire -- the underlying request function is
    invoked exactly once. Confirms T-11-14's DoS mitigation: an
    unauthorized-case response cannot drive a re-auth/retry loop that burns
    requests against a public county server.
    """
    from src.sources.odyssey.errors import SessionUnauthorizedError

    calls: list = []
    source = HttpxOdysseySource(
        transport=httpx.MockTransport(_handler_case_never_authorized(calls))
    )
    source.set_warmup_range("06/01/2026", "06/30/2026")

    with pytest.raises(SessionUnauthorizedError):
        source.fetch_detail("999999")

    detail_requests = [c for c in calls if c[0] == "GET" and "CaseDetail.aspx" in c[1]]
    assert len(detail_requests) == 1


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


_WARMUP_TARGET_CASE_ID = "424242"
_CASE_SPECIFIC_SEARCH_HTML = (
    f'<html><body><a href="CaseDetail.aspx?CaseID={_WARMUP_TARGET_CASE_ID}">x</a></body></html>'
)
_EMPTY_SEARCH_HTML = "<html><body>no results</body></html>"


def _handler_authorizing_only_cases_actually_in_search_results(call_log, seen_case_ids=None):
    """Second-pass correction (10-07 retry, see 10-FRICTION-LOG.md and
    `HttpxOdysseySource.set_warmup_range`'s docstring): the real portal ties
    `CaseDetail.aspx` authorization to "this case appeared in a rendered
    search result this session", not merely "this session searched". A
    search for `WARMUP_SEARCH_DATE` (the disposable fallback -- identifiable
    by its unique year, "2015") returns zero rows and authorizes nothing;
    any other search returns `_WARMUP_TARGET_CASE_ID` and authorizes it.
    """
    seen = seen_case_ids if seen_case_ids is not None else set()

    def handler(request: httpx.Request) -> httpx.Response:
        call_log.append((request.method, str(request.url), request.content))
        body = request.content.decode() if request.content else ""
        if request.method == "GET" and str(request.url).startswith(SEARCH):
            return httpx.Response(200, text=SESSION_LANDING_HTML, headers=_SESSION_COOKIES)
        if request.method == "POST" and "NodeID" in body and "SearchBy" not in body:
            return httpx.Response(200, text=NODE_SELECT_HTML)
        if request.method == "POST" and "SearchBy" in body:
            if "2015" in body:
                return httpx.Response(200, text=_EMPTY_SEARCH_HTML)
            seen.add(_WARMUP_TARGET_CASE_ID)
            return httpx.Response(200, text=_CASE_SPECIFIC_SEARCH_HTML)
        if request.method == "GET" and "CaseDetail.aspx" in str(request.url):
            requested_case_id = str(request.url).rsplit("=", 1)[-1]
            if requested_case_id in seen:
                return httpx.Response(200, text=DETAIL_HTML)
            return httpx.Response(200, text=PUBLIC_ACCESS_ERROR_HTML)
        return httpx.Response(404, text="unexpected mock request")

    return handler


def test_disposable_fallback_date_does_not_authorize_an_arbitrary_case():
    """Pins the second-pass root cause: without `set_warmup_range`,
    `_ensure_warmed_up`'s fallback search (`WARMUP_SEARCH_DATE`, zero
    matching rows) does NOT authorize `_WARMUP_TARGET_CASE_ID` -- exactly
    what the live reproduction against the real portal showed.

    Updated for Phase 11 D-07/D-08: the stub this unauthorized fetch gets
    back now raises `SessionUnauthorizedError` out of `fetch_detail` rather
    than being returned as ordinary HTML -- the transport layer classifies
    it before the caller ever sees the body.
    """
    from src.sources.odyssey.errors import SessionUnauthorizedError

    calls: list = []
    source = HttpxOdysseySource(
        transport=httpx.MockTransport(
            _handler_authorizing_only_cases_actually_in_search_results(calls)
        )
    )
    with pytest.raises(SessionUnauthorizedError):
        source.fetch_detail(_WARMUP_TARGET_CASE_ID)


def test_set_warmup_range_authorizes_the_target_case_via_collect_all_pages():
    """`set_warmup_range` (called by `src/queue/worker.py::run_pool` with
    the job's own date range) makes `_ensure_warmed_up` run
    `collect_all_pages` over that range instead of the disposable fallback
    -- the case then appears in a rendered result and is authorized."""
    calls: list = []
    source = HttpxOdysseySource(
        transport=httpx.MockTransport(
            _handler_authorizing_only_cases_actually_in_search_results(calls)
        )
    )
    source.set_warmup_range("06/01/2026", "06/30/2026")
    html = source.fetch_detail(_WARMUP_TARGET_CASE_ID)
    assert html == DETAIL_HTML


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
