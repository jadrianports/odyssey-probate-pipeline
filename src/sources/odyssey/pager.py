"""Pager detection for Odyssey search result pages (TRAN-04).

`01-RECON.md` § Pagination Mechanics (Plan 06's live measurement, run at
2026-07-17T12:08:15Z) settles what RESEARCH.md's Assumptions Log A1 could
only hypothesize. Five measured date-range widths — from a below-cap
half-month range up to an 11-year span — show `__doPostBack` occurring
**zero** times anywhere in the HTML once a result set exceeds the portal's
hard 200-row display cap, and no `a.PagerHyperlinkStyle` anchor either
(verified by a raw substring count, not merely a missed CSS-selector match).
Instead the portal serves the literal warning:

    --- The search resulted in too many matches to display. Narrow the
    search by entering more precise criteria. ---

**Confirmed: the Date-Filed search (`SearchBy=6`/`SearchMode=FILED`) does not
paginate via a WebForms `__doPostBack`/VIEWSTATE GridView pager at all.**
This corrects, rather than confirms, RESEARCH.md's `__doPostBack` prior — a
LOW-confidence, explicitly portal-unconfirmed hypothesis drawn from four
non-portal-specific sources. The live evidence above refutes it for this
search type. `find_next_page` below implements that generic WebForms pager
shape anyway — the `PagerHyperlinkStyle` class the legacy Playwright scraper
targeted (`montgomery_probate_odyssey_mctx_org.py:391`,
`a.PagerHyperlinkStyle:has-text('Next')`) and the `__doPostBack('target',
'argument')` href RESEARCH.md's Code Examples section documents — kept as a
pure, portal-agnostic primitive precisely so it stays trivially testable and
reusable if a future search type (or a portal software update) ever does
paginate this way. For the Date-Filed search this phase covers, it will
always return `None` in production: the recon's zero counts are the reason,
not an untested code path.

The actual TRAN-04 mechanism `HttpxOdysseySource.collect_all_pages` uses for
a result set wider than 200 rows is date-range chunking against
`is_truncated`'s signal, not pager-following — see that method's docstring.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup

from src.sources.odyssey.errors import OdysseyError

__all__ = ["NextPageRequest", "PaginationLoopError", "find_next_page", "is_truncated"]

_DOPOSTBACK_RE = re.compile(r"__doPostBack\('([^']*)','([^']*)'\)")

# The exact literal warning 01-RECON.md captured across every date range wide
# enough to exceed the display cap. Matched as a substring rather than an
# HTML-structural selector because the warning is plain text inside a
# generic cell, not a distinctly-classed element.
TRUNCATION_WARNING = (
    "The search resulted in too many matches to display. "
    "Narrow the search by entering more precise criteria."
)

# All three of Plan 07's real captured over-cap search fixtures render this
# warning with a double space between "display." and "Narrow" (confirmed by
# direct inspection, not merely RECON.md's prose quote, which normalizes to a
# single space). `_normalize_ws` absorbs that -- and any other run of
# whitespace the portal's own HTML formatting introduces -- so the match
# stays keyed on the warning's wording, not on incidental byte-for-byte
# spacing.
_WS_RE = re.compile(r"\s+")


def _normalize_ws(text: str) -> str:
    return _WS_RE.sub(" ", text)


@dataclass(frozen=True)
class NextPageRequest:
    """Parameters for a WebForms pager's next-page postback.

    `event_target`/`event_argument` map directly onto the `__EVENTTARGET`/
    `__EVENTARGUMENT` hidden fields a genuine `__doPostBack` pager click
    would set before submitting the echoed form — see
    `HttpxOdysseySource.fetch_next_page`.
    """

    event_target: str
    event_argument: str


class PaginationLoopError(OdysseyError):
    """Pagination could not safely proceed (T-01-05).

    Raised instead of looping forever against a public server when either a
    next-page response is identical to the page that produced it (a
    WebForms pager echoing the wrong VIEWSTATE can serve the same page
    forever) or a sane page/chunk ceiling is exceeded.
    """

    error_code = "pagination-loop"


def find_next_page(html: str) -> NextPageRequest | None:
    """Return the next-page request parameters for a page with a Next pager
    link, or `None` for a page with no pager, or a pager with no Next link.

    Locates the pager anchor by the `PagerHyperlinkStyle` class the legacy
    Playwright scraper targeted, and requires the anchor's text to mention
    "Next" and its `href` to match the `__doPostBack('eventTarget',
    'eventArgument')` shape. A page with a pager but only a Previous/First
    link, or with no `PagerHyperlinkStyle` element at all, returns `None` —
    both are the everyday case for the search type this phase covers
    (01-RECON.md: the shape is absent, confirmed, not merely untested).
    """
    soup = BeautifulSoup(html, "lxml")
    for anchor in soup.select("a.PagerHyperlinkStyle"):
        if "next" not in anchor.get_text(strip=True).lower():
            continue
        href = anchor.get("href") or ""
        match = _DOPOSTBACK_RE.search(href)
        if match is None:
            continue
        return NextPageRequest(event_target=match.group(1), event_argument=match.group(2))
    return None


def is_truncated(html: str) -> bool:
    """Return True if `html` carries the portal's 200-row truncation warning.

    01-RECON.md: every date range wide enough to exceed the display cap
    serves this literal warning in place of a pager — this is the actual
    TRAN-04 signal for the Date-Filed search, not a pager Next link.
    Whitespace is normalized before matching (see `_normalize_ws`).
    """
    return _normalize_ws(TRUNCATION_WARNING) in _normalize_ws(html)
