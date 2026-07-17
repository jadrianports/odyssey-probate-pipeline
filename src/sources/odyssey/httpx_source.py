"""HttpxOdysseySource — the primary browser-free transport (TRAN-01/02/03/05).

Ports the spike-proven flow (`.planning/spikes/spike_httpx.py`, measured 200
rows / 138 probate / 3.87s, zero browser) into a real module: session
establishment via the Login.aspx bounce, the node-select POST, the
VIEWSTATE-echoing Date-Filed search POST, and case-detail fetch.

**One `httpx.Client` per instance, created once at construction and reused
for that instance's lifetime — this is the single most consequential design
constraint in this module, and it is counter-intuitive.** httpx's own
`Client` is thread-safe and explicitly documented as shareable across
threads; the problem is not httpx, it is that a shared client means a shared
`ASP.NET_SessionId`, and IIS holds a per-session writer lock that serializes
those requests server-side. `.planning/spikes/spike_sessions.py` measured
this directly, over the same 10 CaseDetail pages:

    A) 1 session,  sequential : baseline
    B) 1 session,  8 threads  : 1.0x  -- no gain at all, the lock is real
    C) 8 sessions, 8 threads  : 2.8x  -- one session per worker recovers it

A design that shares one client across worker threads would measure no gain
and wrongly conclude the portal itself is slow. Phase 3's worker pool
(QUEUE-05) must create one `HttpxOdysseySource` instance per worker thread;
nothing in this module holds shared client state that would undermine that.
"""

from __future__ import annotations

import re

import httpx
from bs4 import BeautifulSoup

from src.common.dates import parse_court_date
from src.common.logging import get_logger, log_failure
from src.sources.odyssey.config import OdysseyConfig
from src.sources.odyssey.errors import (
    AuthExpiredError,
    BlockedError,
    OdysseyError,
    ParserDriftError,
    classify_response,
)
from src.sources.odyssey.forms import serialize_form
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC, InProcessTokenBucket, RateLimiter

BASE = "https://odyssey.mctx.org"
SEARCH = f"{BASE}/County/Search.aspx?ID=200"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

NODE = {
    "NodeID": "100,105,110,120,130,140,150,160,180",
    "NodeDesc": "All County Courts",
}

_CASE_ID_PATTERN = re.compile(r"^\d+$")

_SESSION_COOKIE_NAMES = ("ASP.NET_SessionId", ".ASPXFORMSPUBLICACCESS")


class HttpxOdysseySource:
    """Browser-free Odyssey transport: session, node select, search, detail.

    Satisfies the `OdysseySource` Protocol (`src/sources/odyssey/protocol.py`,
    D-24's HTML-only engine seam). Every method here returns a raw HTML
    string; no parsing happens in this module.
    """

    def __init__(
        self,
        config: OdysseyConfig | None = None,
        *,
        throttle: RateLimiter | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Construct without touching the network.

        `transport` is a test-only seam (an `httpx.MockTransport` in this
        plan's own test suite) — production callers never pass it, and the
        default `httpx.HTTPTransport` (optionally proxied per `config.mounts`)
        is what actually reaches the portal.
        """
        self._config = config or OdysseyConfig()
        self._throttle: RateLimiter = throttle or InProcessTokenBucket(
            ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST
        )
        self._logger = get_logger(__name__)

        client_kwargs: dict[str, object] = {
            "follow_redirects": True,
            "headers": {"User-Agent": self._config.user_agent},
            "timeout": self._config.timeout_s,
            "mounts": self._config.mounts,
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self.client = httpx.Client(**client_kwargs)

        self._node_soup: BeautifulSoup | None = None
        self._session_established = False

    # -- cross-cutting request seam --------------------------------------

    def _do_request(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        case_id: str | None = None,
        expect_search_form: bool = False,
    ) -> httpx.Response:
        """Throttle, send, and classify a single outbound request.

        Every network call in this class routes through here: T-01-05
        requires `RateLimiter.acquire("odyssey")` before every request, with
        no bypass path, and every response is classified before the caller
        ever sees it.

        `expect_search_form` must be `True` for the node-select and search
        POSTs: both legitimately return a page containing the Date-Filed
        search form (that IS what a successful node-select/search response
        looks like — the WebForms portal keeps the filter form on the page
        alongside its results). `classify_response`'s auth-expired marker
        for "a detail request that got the search form back" is written for
        `fetch_detail`, not for these two steps, and would false-positive on
        every successful node-select call if applied here unconditionally.
        For these two calls, only the unambiguous `Login.aspx` bounce and a
        transport-level failure are treated as classification signals; the
        structural anchor check (`DateFiledOnAfter` present) is done
        separately by the caller.
        """
        self._throttle.acquire("odyssey")
        transport_exc: httpx.TransportError | None = None
        response: httpx.Response | None = None
        try:
            response = self.client.request(method, url, data=data, headers=headers)
        except httpx.TransportError as caught:
            transport_exc = caught
        html = response.text if response is not None else ""
        try:
            if expect_search_form and transport_exc is None:
                if "Login.aspx" in html:
                    raise AuthExpiredError("session bounced to login page", case_id=case_id)
            else:
                classify_response(html, transport_exc, case_id=case_id)
        except OdysseyError as err:
            log_failure(self._logger, err, url=url)
            raise
        if response is None:
            # classify_response always raises when transport_exc is set, so
            # this branch is unreachable in practice; kept as a defensive
            # guard against ever silently returning None to a caller.
            err = BlockedError("request failed with no response and no captured exception", case_id=case_id)
            log_failure(self._logger, err, url=url)
            raise err
        return response

    # -- session establishment (TRAN-01) ----------------------------------

    def new_session(self) -> None:
        """GET the search entry point and mint the anonymous forms-auth session.

        Follows the 302 Login.aspx -> 302 default.aspx bounce (the client is
        constructed with `follow_redirects=True`) and asserts both expected
        cookie names landed in the jar.
        """
        self._do_request("GET", SEARCH)
        missing = [name for name in _SESSION_COOKIE_NAMES if name not in self.client.cookies]
        if missing:
            err = OdysseyError(
                f"session establishment did not mint expected cookie(s): {missing}"
            )
            log_failure(self._logger, err, url=SEARCH)
            raise err
        self._session_established = True

    def _ensure_session(self) -> None:
        if not self._session_established:
            self.new_session()

    # -- node select (TRAN-02) --------------------------------------------

    def _select_node(self) -> None:
        """POST the location-node selection — the "click Civil & Probate" step.

        `ID=200` (already baked into `SEARCH`) is Civil & Probate; this POST
        is what `LaunchSearch()`'s inline JS builds and submits on click.
        Retains the resulting soup: the search POST's hidden fields must be
        echoed from *this* response, not any earlier one.
        """
        response = self._do_request(
            "POST",
            SEARCH,
            data=NODE,
            headers={"Referer": f"{BASE}/County/default.aspx"},
            expect_search_form=True,
        )
        soup = BeautifulSoup(response.text, "lxml")
        if soup.select_one('input[name="DateFiledOnAfter"], #DateFiledOnAfter') is None:
            err = ParserDriftError(
                "node-select POST did not land on the Date Filed search form"
            )
            log_failure(self._logger, err, url=SEARCH)
            raise err
        self._node_soup = soup

    def _ensure_node_selected(self) -> None:
        self._ensure_session()
        if self._node_soup is None:
            self._select_node()

    # -- search (TRAN-03) ---------------------------------------------------

    def fetch_search(self, date_from: str, date_to: str) -> str:
        """Run the Date-Filed search and return the results page HTML.

        Validates both dates via `parse_court_date` before any request is
        issued — a malformed date reaching the portal would produce a
        confusing response the D-27 error taxonomy would then misclassify.
        """
        parse_court_date(date_from)
        parse_court_date(date_to)

        self._ensure_node_selected()
        assert self._node_soup is not None  # guaranteed by _ensure_node_selected

        form = serialize_form(self._node_soup)
        form.update(NODE)
        form.update(
            {
                "SearchBy": "6",
                "SearchType": "CASE",
                "SearchMode": "FILED",
                "DateFiledOnAfter": date_from,
                "DateFiledOnBefore": date_to,
                "CaseStatusType": "0",
                "StatusType": "true",
                "AllStatusTypes": "true",
                "SearchSubmit": "Search",
            }
        )
        response = self._do_request(
            "POST", SEARCH, data=form, headers={"Referer": SEARCH}, expect_search_form=True
        )
        return response.text

    # -- pagination (deferred to Plan 10) ------------------------------------

    def fetch_next_page(self, current_html: str) -> str | None:
        """Not implemented in this plan.

        No spike in this phase exercised a multi-page result set, and
        RESEARCH.md rates the `__doPostBack` prior as LOW confidence and
        portal-unconfirmed. Plan 06's live recon settles the pager's request
        shape; Plan 10 implements against the confirmed answer.
        """
        raise NotImplementedError(
            "fetch_next_page is not implemented in Phase 1 Plan 2 — pagination "
            "mechanics are portal-unconfirmed. See Plan 06's live recon and "
            "Plan 10's implementation."
        )

    # -- detail fetch (fetch half of TRAN-05) --------------------------------

    def fetch_detail(self, case_id: str) -> str:
        """GET a single case's detail page and return the HTML.

        `case_id` must match `^\\d+$` before URL interpolation (T-01-04) —
        validated before any request is issued, raising a typed error and
        touching the network zero times on failure.
        """
        if not _CASE_ID_PATTERN.match(case_id):
            err = OdysseyError(f"invalid case_id (must match ^\\d+$): {case_id!r}", case_id=case_id)
            log_failure(self._logger, err)
            raise err
        self._ensure_session()
        url = f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}"
        response = self._do_request("GET", url, case_id=case_id)
        return response.text
