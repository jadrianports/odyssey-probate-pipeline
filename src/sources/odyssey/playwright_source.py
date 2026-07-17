"""PlaywrightOdysseySource — the retained control engine for the benchmark (D-24, D-03).

This is a deliberate **narrowing** of the legacy Playwright pattern
(`montgomery_probate_odyssey_mctx_org.py:375-401` the search loop, `:455-505`
`_phase_details`), not a straight port. D-24 makes the parser shared between
engines: this file's entire job is `navigate` + `page.content()`. It must not
grow a BeautifulSoup selector call, or any locator-based
*reading* of page content — the primary/fallback party-and-metadata extraction
functions stay in `src/sources/odyssey/parser.py`, which both engines feed
identically. If this
file ever starts interpreting the DOM, the benchmark stops measuring what it
claims to measure (transport), and starts measuring two parsers that can
silently drift apart.

**Per-instance browser context, mirroring httpx's one-client-per-worker
rule.** D-03 requires Playwright be a real opponent, not a strawman: equal
worker count, a browser context per worker exactly as `HttpxOdysseySource`
gets a client per worker
(`spike_sessions.py`'s measured 2.8x session-isolation finding). A design
sharing one context across workers would understate httpx's real advantage
and would be exactly the strawman D-03 forbids.

**Construction is deliberately lazy.** `sync_playwright().start()` and
`browser.launch()` do not happen in `__init__` — they happen on first use
(the first `fetch_search`/`fetch_detail` call), inside `_ensure_context()`.
This keeps `build_source("playwright", ...)` (Task 2's factory) a cheap,
network-free, browser-free construction step — matching `HttpxOdysseySource`,
whose own constructor never opens a socket either — and it means a missing
chromium binary is only ever discovered when the engine is actually asked to
navigate, not merely selected. The context, once created, is reused for the
rest of the instance's lifetime, exactly as planned.

**Every failure mode gets its own typed error, not a swallow.** The legacy's
bare-`Exception`-swallow wrapping the pager-click block (`:398-399`) and the
bare-`Exception`-swallow inside the page-close `finally` block (`:497-501`)
are exactly the silent-failure pattern TRAN-14 replaces. A navigation timeout
maps to `BlockedError` (D-27: the portal drops packets, and Playwright
surfaces that as a timeout), a bounce to `Login.aspx` maps to
`AuthExpiredError`, and a `page.close()` failure raises its own typed error
rather than being swallowed in a `finally`. A missing chromium binary raises
a typed error naming `playwright install chromium`, not a raw Playwright
exception.

**Pagination.** `01-RECON.md` Pagination Mechanics measured, positively (a
raw substring count of `__doPostBack`/`Pager`, not a missed CSS-selector
match), that the Date-Filed search never paginates at all — zero pager
anchors across five date-range widths from below the 200-row display cap up
to an 11-year span. `fetch_next_page` therefore checks `current_html` for the
legacy's pager marker (`a.PagerHyperlinkStyle:has-text('Next')`,
`montgomery_probate_odyssey_mctx_org.py:391`) via a plain text/regex check —
not a DOM query, since D-24 forbids this module from interpreting the DOM at
all — and returns `None` whenever it is absent, which the recon proves is
always. If a pager marker were ever found (a search type this phase never
exercises), there is no live-verified click mechanics to implement against,
so that branch raises rather than guessing.
"""

from __future__ import annotations

import re

from playwright.sync_api import Browser, BrowserContext, Error as PlaywrightError, sync_playwright

from src.common.dates import parse_court_date
from src.common.logging import get_logger, log_failure
from src.sources.odyssey.config import OdysseyConfig
from src.sources.odyssey.errors import AuthExpiredError, BlockedError, OdysseyError
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC, InProcessTokenBucket, RateLimiter

BASE = "https://odyssey.mctx.org"
SEARCH = f"{BASE}/County/Search.aspx?ID=200"

_CASE_ID_PATTERN = re.compile(r"^\d+$")

_NAV_TIMEOUT_MS = 30000

# The legacy's own pager click target (`montgomery_probate_odyssey_mctx_org.py:391`),
# used here only as a text-level presence check per D-24 (no DOM interpretation).
_PAGER_NEXT_RE = re.compile(
    r'class="[^"]*PagerHyperlinkStyle[^"]*"[^>]*>\s*Next\s*<', re.IGNORECASE
)


class PlaywrightOdysseySource:
    """Playwright control engine: navigate and return HTML, nothing else.

    Satisfies the `OdysseySource` Protocol (`src/sources/odyssey/protocol.py`,
    D-24's HTML-only engine seam). See the module docstring for the
    narrowing rationale, the lazy-construction seam, and the typed-error
    mapping.

    **Thread-affine, like `HttpxOdysseySource`.** Playwright's sync API binds
    its dispatcher to the OS thread that started it — an instance must be
    constructed, used, and closed from the *same* worker thread for its
    entire lifetime (confirmed: two instances launched from two different
    threads get two independent contexts cleanly; starting a second
    `sync_playwright()` session in a thread that already has one raises;
    closing an instance from a thread other than the one that created it
    raises a `greenlet` cross-thread-switch error). This is the same
    one-instance-per-worker-thread contract `HttpxOdysseySource` already
    requires (D-03), just enforced more strictly by the underlying library.
    """

    def __init__(
        self,
        config: OdysseyConfig | None = None,
        *,
        throttle: RateLimiter | None = None,
    ) -> None:
        """Construct without touching the network or launching a browser.

        `context` starts `None` and is created lazily by `_ensure_context()`
        on first use — see module docstring.
        """
        self._config = config or OdysseyConfig()
        self._throttle: RateLimiter = throttle or InProcessTokenBucket(
            ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST
        )
        self._logger = get_logger(__name__)

        self._playwright = None
        self._browser: Browser | None = None
        self.context: BrowserContext | None = None

    # -- lazy browser/context construction ---------------------------------

    def _ensure_context(self) -> None:
        """Launch chromium and create this instance's browser context, once.

        A missing chromium binary raises a typed error naming
        `playwright install chromium` rather than a raw Playwright exception
        — RESEARCH.md's Environment Availability confirms the Python package
        (1.60.0) is installed but did not verify the browser binary itself.
        """
        if self.context is not None:
            return
        self._playwright = sync_playwright().start()
        try:
            self._browser = self._playwright.chromium.launch(headless=True)
        except PlaywrightError as exc:
            self._playwright.stop()
            self._playwright = None
            err = OdysseyError(
                "chromium browser binary not found or failed to launch — run "
                f"`playwright install chromium` and retry ({exc})"
            )
            log_failure(self._logger, err)
            raise err from exc
        self.context = self._browser.new_context(user_agent=self._config.user_agent)

    # -- cross-cutting navigation seam --------------------------------------

    def _assert_not_login_bounce(self, page, *, case_id: str | None, url: str) -> None:
        """Raise `AuthExpiredError` if the current page is the login bounce (D-27)."""
        if "Login.aspx" in page.url:
            err = AuthExpiredError("session bounced to login page", case_id=case_id)
            log_failure(self._logger, err, url=url)
            raise err

    def _goto(self, page, url: str, *, case_id: str | None = None) -> None:
        """Throttle, navigate, and classify a single `page.goto()` call.

        Every navigation in this class routes through here or `_click_and_wait`:
        T-01-05 requires `RateLimiter.acquire("odyssey")` before every
        navigation, with no bypass path.
        """
        self._throttle.acquire("odyssey")
        try:
            page.goto(url, wait_until="networkidle", timeout=_NAV_TIMEOUT_MS)
        except PlaywrightError as exc:
            err = BlockedError(str(exc), case_id=case_id)
            log_failure(self._logger, err, url=url)
            raise err from exc
        self._assert_not_login_bounce(page, case_id=case_id, url=url)

    def _click_and_wait(self, page, locator, *, case_id: str | None = None, url_hint: str = "") -> None:
        """Throttle, click a navigation-causing control, and classify the result."""
        self._throttle.acquire("odyssey")
        try:
            locator.click()
            page.wait_for_load_state("networkidle", timeout=_NAV_TIMEOUT_MS)
        except PlaywrightError as exc:
            err = BlockedError(str(exc), case_id=case_id)
            log_failure(self._logger, err, url=url_hint or page.url)
            raise err from exc
        self._assert_not_login_bounce(page, case_id=case_id, url=url_hint or page.url)

    def _close_page(self, page) -> None:
        """Close a page; a close failure raises rather than being swallowed.

        Replaces the legacy's page-close `finally` block that swallows any
        close failure with a bare `Exception` catch
        (`montgomery_probate_odyssey_mctx_org.py:497-501`) — TRAN-14's target.
        """
        try:
            page.close()
        except PlaywrightError as exc:
            err = OdysseyError(f"failed to close Playwright page: {exc}")
            log_failure(self._logger, err)
            raise err from exc

    # -- search (mirrors TRAN-03's httpx counterpart) -----------------------

    def fetch_search(self, date_from: str, date_to: str) -> str:
        """Run the Date-Filed search by driving the real UI, return the results HTML.

        Validates both dates via `parse_court_date` before any navigation —
        matching `HttpxOdysseySource.fetch_search` exactly, so a malformed
        date fails identically on both engines. Navigates the search flow
        the way a browser does: `goto` the search page, click into
        Civil & Probate, select the Date Filed tab, fill both date fields,
        and submit — letting the page's own JavaScript build the postback.
        Returns `page.content()` only; performs no parsing (D-24).
        """
        parse_court_date(date_from)
        parse_court_date(date_to)

        self._ensure_context()
        assert self.context is not None  # guaranteed by _ensure_context

        page = self.context.new_page()
        try:
            self._goto(page, f"{BASE}/County/default.aspx")
            self._click_and_wait(
                page, page.get_by_role("link", name="Civil & Probate Case Records")
            )
            page.get_by_text("Date Filed", exact=True).click()

            on_or_after = page.get_by_label("On or After", exact=True)
            on_or_after.click()
            on_or_after.fill(date_from)
            on_or_after.press("Tab")

            on_or_before = page.get_by_label("On or Before", exact=True)
            on_or_before.click()
            on_or_before.fill(date_to)

            self._click_and_wait(
                page, page.get_by_role("button", name="Search"), url_hint=SEARCH
            )
            return page.content()
        finally:
            self._close_page(page)

    # -- pagination -----------------------------------------------------------

    def fetch_next_page(self, current_html: str) -> str | None:
        """Return the next results page's HTML, or `None` if there is no pager.

        `01-RECON.md`'s Pagination Mechanics section measured, positively,
        that the Date-Filed search never paginates (zero pager anchors across
        five widths up to 11 years) — so this check on `current_html` always
        returns `None` in practice. Checked as text (not a DOM query — D-24
        forbids this module from interpreting the DOM), matching
        `a.PagerHyperlinkStyle:has-text('Next')`
        (`montgomery_probate_odyssey_mctx_org.py:391`). If a pager marker
        were ever found, there is no live-verified click mechanics for this
        search type to implement against, so that branch raises rather than
        guessing at behavior no spike or recon run ever exercised.
        """
        if not _PAGER_NEXT_RE.search(current_html):
            return None
        raise NotImplementedError(
            "a pager link matching PagerHyperlinkStyle/'Next' was found in "
            "current_html, but 01-RECON.md's live measurement found the "
            "Date-Filed search never paginates (0 pager anchors across 5 "
            "date-range widths up to 11 years) -- this branch has no "
            "live-verified click mechanics to implement against. See "
            "01-RECON.md Pagination Mechanics."
        )

    # -- detail fetch (mirrors the other half of TRAN-05) --------------------

    def fetch_detail(self, case_id: str) -> str:
        """Navigate to a single case's detail page and return its HTML.

        `case_id` is validated against `^\\d+$` before any navigation
        (T-01-04), matching `HttpxOdysseySource.fetch_detail` exactly, and
        the source performs zero navigations (does not even launch a
        browser) when validation fails.
        """
        if not _CASE_ID_PATTERN.match(case_id):
            err = OdysseyError(f"invalid case_id (must match ^\\d+$): {case_id!r}", case_id=case_id)
            log_failure(self._logger, err)
            raise err

        self._ensure_context()
        assert self.context is not None  # guaranteed by _ensure_context

        url = f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}"
        page = self.context.new_page()
        try:
            self._goto(page, url, case_id=case_id)
            return page.content()
        finally:
            self._close_page(page)

    # -- teardown --------------------------------------------------------------

    def close(self) -> None:
        """Close this instance's context, browser, and Playwright driver.

        A close failure raises a typed error rather than being swallowed —
        see `_close_page`'s docstring for the same rationale applied here.
        A no-op if the context was never lazily created.
        """
        if self.context is None:
            return
        try:
            self.context.close()
            if self._browser is not None:
                self._browser.close()
        except PlaywrightError as exc:
            err = OdysseyError(f"failed to close Playwright browser/context: {exc}")
            log_failure(self._logger, err)
            raise err from exc
        finally:
            if self._playwright is not None:
                self._playwright.stop()
            self.context = None
            self._browser = None
            self._playwright = None
