"""HttpxOdysseySource — the primary browser-free transport (TRAN-01/02/03/05).

Ports the spike-proven flow (`.planning/spikes/spike_httpx.py`, measured 200
rows / 138 probate / 3.87s, zero browser) into a real module: session
establishment via the Login.aspx bounce, the node-select POST, the
VIEWSTATE-echoing Date-Filed search POST, pagination, reactive session
renewal, and case-detail fetch.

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

**Pagination (TRAN-04) implements what `01-RECON.md` measured, not what
RESEARCH.md hypothesized.** The Date-Filed search does not paginate via a
WebForms pager at all — it hard-caps at 200 rows and serves a truncation
warning instead (see `src/sources/odyssey/pager.py`'s module docstring for
the full measured evidence). `collect_all_pages` therefore chunks the date
range against that signal; `fetch_next_page`/`find_next_page` retain a
generic WebForms-pager fallback that is defensive, not the primary
mechanism, and will always return `None` for this search type.

**Reactive session renewal (TRAN-06, D-28).** `AuthExpiredError` is the only
trigger for re-authentication — nothing in this module runs ahead of time on
its own clock, because a time-based renewal assumes absolute TTL semantics
and would discard warm sessions under sliding ones (`01-RECON.md` § Session
TTL was deliberately left unmeasured this run; the reactive design does not
depend on the answer). A fetch that hits the auth-expired signal
re-establishes the session, refreshes the node-select page if one had been
selected, and retries the same request exactly once — see
`_with_reauth_retry`/`_reauth`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TypeVar

import httpx
from bs4 import BeautifulSoup
from tenacity import Retrying, RetryCallState, retry_if_exception_type, stop_after_attempt

from src.common.dates import CHICAGO, parse_court_date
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
from src.sources.odyssey.pager import PaginationLoopError, find_next_page, is_truncated
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC, InProcessTokenBucket, RateLimiter

_T = TypeVar("_T")

# T-01-05: a chunk-narrowing recursion or a WebForms pager-follow loop must
# never grow unbounded against a public server. 30 chunks covers even a
# pathological every-other-day-over-11-years split many times over; hitting
# it means something is genuinely wrong, not merely a wide date range.
_MAX_PAGINATION_DEPTH = 30

# 10-07 retry fix: CaseDetail.aspx silently serves a stub "Public Access
# Error" page (no structural anchors, no auth-expired marker either -- see
# `_ensure_warmed_up`'s docstring) to any session that has never performed a
# search. KNOWN INSUFFICIENT on its own for the real portal (10-07 retry,
# second pass): a single disposable day with zero matching rows does not
# authorize an arbitrary CaseID -- only a search whose rendered results
# contain the target case does. Production callers must call
# `HttpxOdysseySource.set_warmup_range` with the job's real date range;
# this constant only backs the fallback path for callers that never do
# (every unit test in this module, and any caller that already performs a
# real fetch_search/collect_all_pages before fetch_detail).
#
# Deliberately public (not `_`-prefixed): `src/replay/happy_path.py`,
# `src/bench/runner.py`, and `tests/test_replay_mode.py` each widen their own
# fixture mapping with one aliased warm-up-search entry, mirroring the
# existing session-cookie alias each of those modules already carries -- they
# need this exact value to build a matching semantic key.
WARMUP_SEARCH_DATE = "01/01/2015"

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
_DATE_FORMAT = "%m/%d/%Y"


def _split_date_range(date_from: str, date_to: str) -> tuple[str, str]:
    """Split an inclusive `[date_from, date_to]` range at its midpoint into
    two non-overlapping, gap-free halves: `(first_half_end, second_half_start)`.

    Both `DateFiledOnAfter`/`DateFiledOnBefore` are inclusive of their
    boundary day (`01-RECON.md` § Date-Boundary Inclusivity), so the split
    must land on adjacent days — `second_half_start` is exactly
    `first_half_end + 1 day` — or the recursive chunking in
    `HttpxOdysseySource._collect_range` would either double-count or skip a
    filing day. Caller guarantees `date_from != date_to`.
    """
    start = datetime.strptime(date_from, _DATE_FORMAT).replace(tzinfo=CHICAGO)
    end = datetime.strptime(date_to, _DATE_FORMAT).replace(tzinfo=CHICAGO)
    midpoint_days = (end - start).days // 2
    first_half_end = start + timedelta(days=midpoint_days)
    second_half_start = first_half_end + timedelta(days=1)
    return first_half_end.strftime(_DATE_FORMAT), second_half_start.strftime(_DATE_FORMAT)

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
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        """Construct without touching the network.

        `transport` is a test-only seam (an `httpx.MockTransport` in this
        plan's own test suite) — production callers never pass it, and the
        default `httpx.HTTPTransport` (optionally proxied per `config.mounts`)
        is what actually reaches the portal.

        `time_fn` is a test-only seam mirroring `McadTokenAccessor.__init__`'s
        own injectable `time_fn` (`src/sources/mcad/token.py`) — it backs
        `session_age_s`'s arithmetic so a test can advance it deterministically
        instead of sleeping for real.
        """
        self._config = config or OdysseyConfig()
        self._throttle: RateLimiter = throttle or InProcessTokenBucket(
            ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST
        )
        self._logger = get_logger(__name__)
        self._time_fn = time_fn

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
        self._session_established_at: float | None = None
        self._warmed_up = False
        self._warmup_range: tuple[str, str] | None = None

    # -- session-age instrumentation (D-18 passive half, LIVE-02) ---------

    @property
    def session_age_s(self) -> int | None:
        """Whole seconds since this instance's session was last (re-)established.

        `None` before `new_session()` has ever succeeded. Deliberately an
        `int`, not a float: the value only ever feeds a categorical
        classification (`tools/live_ttl_probe.py::classify_ttl_kind`), and
        reporting sub-second precision would invite a threshold comparison
        where none belongs.
        """
        if self._session_established_at is None:
            return None
        return int(self._time_fn() - self._session_established_at)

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
                # This is the one call site the detail-fetch path routes
                # through (`expect_search_form=False`), upstream of every
                # `parse_case_detail` call — Phase 11 D-08's
                # session-authorization stub check (`classify_response`'s
                # third branch) lands here automatically, before any parse.
                # No new detection code needed in this module.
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

        On success, logs one INFO record carrying `session_age_s`: the age
        of the session just replaced (0 on a first establishment), captured
        before the new timestamp overwrites it -- D-18's passive half, the
        measurement that answers whether the 20-minute TTL bites in practice.
        Never logs a cookie name or value.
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
        # A freshly minted session (first ever, or post-reauth) carries no
        # search context yet -- see `_ensure_warmed_up`. Reset unconditionally
        # here, the single choke point for every new session, so a reauth
        # mid-harvest re-arms the warm-up exactly as a first establishment
        # would (10-07 retry fix).
        self._warmed_up = False
        prior_age = self.session_age_s or 0
        self._session_established_at = self._time_fn()
        self._logger.info("odyssey session established", extra={"session_age_s": prior_age})

    def _ensure_session(self) -> None:
        if not self._session_established:
            self.new_session()

    # -- search warm-up (10-07 retry fix, second pass) ----------------------

    def set_warmup_range(self, date_from: str, date_to: str) -> None:
        """Record the date range `_ensure_warmed_up` must search (once, and
        again after any reauth) instead of the disposable placeholder date.

        **Second-pass correction (10-07 retry, see 10-FRICTION-LOG.md).**
        The first-pass fix (any throwaway search satisfies the session)
        looked right against a mocked session-establishment repro, but a
        second live reproduction against the real portal disproved it:
        `fetch_search(WARMUP_SEARCH_DATE, WARMUP_SEARCH_DATE)` -- a single
        disposable day with zero matching rows -- does NOT unlock an
        arbitrary `CaseID`; `CaseDetail.aspx` still 302-redirected to
        `ErrorOccured.aspx` and served the same ~2,843-byte stub. A search
        for a real, non-matching range (results present, but not THIS case)
        also failed to unlock it. Only a search whose RENDERED results
        actually contain the target `CaseID` succeeded. Odyssey ties
        `CaseDetail.aspx` authorization to "this case appeared in a search
        result this session rendered," not merely "this session searched."

        The caller that actually knows which cases a session will fetch is
        `src/queue/worker.py`'s `run_pool` (the job's own `date_from`/
        `date_to`, the exact range discovery already searched to produce
        every `work_items` row for this job) -- it calls this method once,
        right after building each worker's source (QUEUE-05: still once per
        session, never per item), before entering the claim loop.
        `_ensure_warmed_up` then runs `collect_all_pages` over that range --
        the SAME recursive 200-cap chunking discovery itself uses -- so
        every case in the job is guaranteed to have appeared in a rendered
        result at least once, regardless of how many chunks that took.
        """
        self._warmup_range = (date_from, date_to)

    def _ensure_warmed_up(self) -> None:
        """Run a search in this session if it has not already searched, so
        `CaseDetail.aspx` will actually serve the real page for cases in
        `self._warmup_range`.

        Runs `collect_all_pages(*self._warmup_range)` when a range has been
        set via `set_warmup_range` (the production path -- see that
        method's docstring for the corrected root cause and why a single
        disposable-date search is not sufficient). Falls back to one
        throwaway single-day search when no range was set -- this fallback
        establishes "a search happened" but is KNOWN INSUFFICIENT to
        authorize an arbitrary `CaseID` against the real portal; it exists
        only so a caller that never calls `set_warmup_range` (every unit
        test in this module, and any caller that already performs its own
        real `fetch_search`/`collect_all_pages` before `fetch_detail`, e.g.
        `tools/live_preflight.py::check_dry_run`, which satisfies this via
        `_fetch_search_once`'s own `_warmed_up = True` side effect before
        `_ensure_warmed_up` is ever reached) does not raise on construction.

        Idempotent per session either way. `new_session` resets the flag so
        a reauth mid-harvest re-warms exactly once before its retry, using
        the SAME stored range -- never re-run per item.
        """
        if self._warmed_up:
            return
        if self._warmup_range is not None:
            self.collect_all_pages(*self._warmup_range)
        else:
            self.fetch_search(WARMUP_SEARCH_DATE, WARMUP_SEARCH_DATE)

    # -- reactive re-auth with in-flight retry (TRAN-06, D-28) -------------

    def _reauth(self, retry_state: RetryCallState) -> None:
        """Re-establish this instance's session, refresh the node-select
        page if one had been selected, and log the event without ever
        leaking a session id (T-01-01).

        Called only by `_with_reauth_retry`'s `before_sleep` hook — i.e.
        only in reaction to a caught `AuthExpiredError` — never on any
        clock- or interval-driven trigger (D-28 explicitly rejects renewing
        ahead of an actual failure: that approach assumes absolute TTL
        semantics and would discard warm sessions under sliding ones;
        reactive is correct under both, which is why it was chosen over
        guessing at `01-RECON.md`'s unmeasured TTL kind).

        Refreshing the node-select page matters even though `fetch_detail`
        never needs it: the search POST echoes hidden fields (including
        `__VIEWSTATE`) from *that specific* node-select response, and a new
        session's VIEWSTATE will not validate against an old session's
        node-select page. Skipped when no node-select had happened yet —
        forcing one for a pure detail-fetch retry would be an unrequested
        extra request against a public server.

        Also records `expired_session_age_s`, the age (in whole seconds) of
        the session that just raised `AuthExpiredError`, captured before
        `new_session()` resets the timestamp -- D-18's passive measurement of
        whether the 20-minute TTL bites in practice. This does not make
        renewal clock-driven: the field is observational only, recorded
        because a re-auth is already happening, never a trigger for one.
        """
        outcome = retry_state.outcome
        exc = outcome.exception() if outcome is not None else None
        case_id = getattr(exc, "case_id", None)
        expired_age = self.session_age_s
        self._logger.warning(
            "session re-authenticated",
            extra={
                "trigger": "auth-expired",
                "case_id": case_id,
                "expired_session_age_s": expired_age,
            },
        )
        had_node_selected = self._node_soup is not None
        self._session_established = False
        self._node_soup = None
        self.new_session()
        if had_node_selected:
            self._select_node()

    def _with_reauth_retry(self, fn: Callable[[], _T]) -> _T:
        """Call `fn`, catching `AuthExpiredError` once: re-authenticate via
        `_reauth` and retry `fn` exactly one more time.

        `stop_after_attempt(2)` + `reraise=True` is the whole contract: a
        second consecutive `AuthExpiredError` after a fresh re-auth means
        something other than a TTL expiry is happening, and retrying
        forever would hammer a public server with a request that will never
        succeed — the original `AuthExpiredError` is raised, not wrapped in
        a `RetryError`. Composed with `tenacity` (CLAUDE.md-mandated)
        rather than a hand-rolled loop — RESEARCH.md's Don't Hand-Roll notes
        that hand-rolled retry loops miss jitter and retry non-idempotent
        operations by accident; every fetch this wraps (search, detail) is
        an idempotent GET/read POST.

        `SessionUnauthorizedError` (Phase 11 D-07/D-08) deliberately does
        NOT subclass `AuthExpiredError`, so `retry_if_exception_type` below
        does not match it and it is never retried here: re-minting a
        session cannot authorize a case that never appeared in this
        session's rendered search results, so a retry would only burn a
        second request against the portal for a failure a fresh session
        cannot fix.
        """
        retrying = Retrying(
            retry=retry_if_exception_type(AuthExpiredError),
            stop=stop_after_attempt(2),
            before_sleep=self._reauth,
            reraise=True,
        )
        return retrying(fn)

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

    def search_form_html(self) -> str | None:
        """Return the node-select response HTML -- the Date-Filed search
        FORM page (`SearchBy`, `SearchType`, `SortBy`, the `__VIEWSTATE`/
        `__EVENTVALIDATION` hidden-field echo, ...) captured by
        `_select_node()` -- never issuing a request of its own.

        This is deliberately NOT the same page `fetch_search` returns.
        `fetch_search` returns the search RESULTS page (the response to the
        search POST itself), which structurally carries none of the
        search-form field names at all
        (`tests/test_selector_contract.py`'s module docstring documents
        this from the fixture corpus by inspection). Before the 11-12 live
        fix, `tools/parse_drift_canary.py::check_search_form` asserted
        the search-form contract against `fetch_search`'s own return
        value, which is the exact page that never carries those fields --
        a permanent false-positive drift signal on every live run. This
        method is the corrected seam: `check_search_form` calls
        `fetch_search` first (still needed regardless, for the session
        warm-up side effect — `_select_node()` is one of its steps), then
        reads this method afterward, so asserting the contract costs zero
        extra live requests.

        `None` only if no node has ever been selected in this session yet
        (i.e. before the first `fetch_search`/`collect_all_pages` call).
        Every real caller invokes this after a successful `fetch_search`,
        at which point `_select_node()` has either populated
        `self._node_soup` or already raised `ParserDriftError` trying —
        `fetch_search` would have propagated that error, so a caller past
        a successful `fetch_search` call is guaranteed a non-`None` result.
        """
        return str(self._node_soup) if self._node_soup is not None else None

    # -- search (TRAN-03) ---------------------------------------------------

    def fetch_search(self, date_from: str, date_to: str) -> str:
        """Run the Date-Filed search and return the results page HTML.

        Validates both dates via `parse_court_date` before any request is
        issued — a malformed date reaching the portal would produce a
        confusing response the D-27 error taxonomy would then misclassify.
        Wrapped in `_with_reauth_retry` (TRAN-06): an auth-expired signal on
        either the node-select POST or the search POST itself re-authenticates
        and retries this whole method body once, re-selecting the node fresh
        so the retried search POST echoes a VIEWSTATE that matches the new
        session.
        """
        parse_court_date(date_from)
        parse_court_date(date_to)
        self._ensure_session()
        return self._with_reauth_retry(lambda: self._fetch_search_once(date_from, date_to))

    def _fetch_search_once(self, date_from: str, date_to: str) -> str:
        if self._node_soup is None:
            self._select_node()
        assert self._node_soup is not None  # guaranteed by the check above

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
        # Any real search (warm-up or a genuine discovery search) satisfies
        # `_ensure_warmed_up` -- see that method's docstring.
        self._warmed_up = True
        return response.text

    # -- pagination (TRAN-04) -------------------------------------------------

    def fetch_next_page(self, current_html: str) -> str | None:
        """Fetch the next results page given the current page's HTML, or
        `None` when `find_next_page` finds no pager Next link.

        `01-RECON.md` confirms the Date-Filed search never presents one, so
        this returns `None` in every production call for this phase — see
        `src/sources/odyssey/pager.py`'s module docstring. Retained as the
        generic WebForms-pager mechanism (defensive, portal-agnostic) rather
        than removed, per the `OdysseySource` Protocol's declared seam.
        """
        next_page = find_next_page(current_html)
        if next_page is None:
            return None
        soup = BeautifulSoup(current_html, "lxml")
        form = serialize_form(soup)
        form["__EVENTTARGET"] = next_page.event_target
        form["__EVENTARGUMENT"] = next_page.event_argument
        response = self._do_request(
            "POST", SEARCH, data=form, headers={"Referer": SEARCH}, expect_search_form=True
        )
        return response.text

    def collect_all_pages(self, date_from: str, date_to: str) -> list[str]:
        """Collect every result page's HTML for a Date-Filed search range.

        `01-RECON.md` § Pagination Mechanics: this search type has no
        WebForms pager — a result set wider than the portal's 200-row
        display cap serves the literal truncation warning instead of a
        pager. The actual TRAN-04 mechanism is therefore date-range
        chunking against `is_truncated`, not pager-following: a truncated
        chunk is split at its midpoint into two non-overlapping,
        gap-free sub-ranges (both `DateFiledOnAfter`/`DateFiledOnBefore`
        are inclusive per `01-RECON.md` § Date-Boundary Inclusivity, so the
        split must not double-count or skip the midpoint day) and each half
        is collected recursively. A chunk that is still truncated at a
        single day's width cannot be narrowed further and raises
        `PaginationLoopError` rather than looping forever (T-01-05).

        A result set exactly filling the cap with no truncation warning, a
        zero-result search, and a single-page-under-cap search all return
        exactly one page and issue zero extra pagination requests — no
        phantom next-page request is ever made speculatively.
        """
        pages: list[str] = []
        self._collect_range(date_from, date_to, pages, depth=0)
        return pages

    def _collect_range(self, date_from: str, date_to: str, pages: list[str], depth: int) -> None:
        if depth > _MAX_PAGINATION_DEPTH:
            raise PaginationLoopError(
                f"date-range narrowing exceeded {_MAX_PAGINATION_DEPTH} chunks "
                f"without clearing the truncation cap ({date_from}..{date_to})"
            )
        html = self.fetch_search(date_from, date_to)
        if is_truncated(html):
            if date_from == date_to:
                raise PaginationLoopError(
                    f"cannot narrow further: {date_from} alone exceeds the display cap"
                )
            first_half_end, second_half_start = _split_date_range(date_from, date_to)
            self._collect_range(date_from, first_half_end, pages, depth + 1)
            self._collect_range(second_half_start, date_to, pages, depth + 1)
            return
        pages.append(html)
        self._follow_generic_pager(html, pages)

    def _follow_generic_pager(self, first_page_html: str, pages: list[str]) -> None:
        """Follow a genuine WebForms pager, if one is ever present.

        Defensive-only for the search type this phase covers (never
        exercised in production per `01-RECON.md`); guards against a
        non-terminating pager by raising `PaginationLoopError` when a
        next-page response equals the page that produced it.
        """
        current = first_page_html
        seen = {current}
        while True:
            next_page = find_next_page(current)
            if next_page is None:
                return
            next_html = self.fetch_next_page(current)
            if next_html is None or next_html in seen:
                raise PaginationLoopError(
                    "pager's next-page response repeated a page already seen — "
                    "refusing to loop forever"
                )
            seen.add(next_html)
            pages.append(next_html)
            current = next_html

    # -- detail fetch (fetch half of TRAN-05) --------------------------------

    def fetch_detail(self, case_id: str) -> str:
        """GET a single case's detail page and return the HTML.

        `case_id` must match `^\\d+$` before URL interpolation (T-01-04) —
        validated before any request is issued, raising a typed error and
        touching the network zero times on failure. Wrapped in
        `_with_reauth_retry` (TRAN-06): a Login-bounce response
        re-authenticates and retries this same detail fetch once — the work
        item is never lost.
        """
        if not _CASE_ID_PATTERN.match(case_id):
            err = OdysseyError(f"invalid case_id (must match ^\\d+$): {case_id!r}", case_id=case_id)
            log_failure(self._logger, err)
            raise err
        return self._with_reauth_retry(lambda: self._fetch_detail_once(case_id))

    def _fetch_detail_once(self, case_id: str) -> str:
        # Both calls are inside the retried callable, not `fetch_detail`
        # itself: a reauth resets `_session_established`/`_warmed_up`
        # (`new_session`), and the retry re-invokes this whole method, so
        # the retried attempt re-establishes AND re-warms before its GET --
        # not just the very first attempt (10-07 retry fix).
        self._ensure_session()
        self._ensure_warmed_up()
        url = f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}"
        response = self._do_request("GET", url, case_id=case_id)
        return response.text
