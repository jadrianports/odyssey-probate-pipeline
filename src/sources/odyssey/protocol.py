"""The OdysseySource Protocol — D-24's engine abstraction seam.

Each engine navigates the portal its own way — `HttpxOdysseySource` echoes
VIEWSTATE through raw POSTs, a future Playwright-backed engine would click
through the UI — but both hand back the same HTML string to one shared
BeautifulSoup parser. This is what makes the phase's benchmark honest: any
measured difference between engines is genuinely a transport difference, not
a parser artifact, because the parsing code downstream of this seam is
byte-identical regardless of which engine produced the HTML.

The rejected alternative was engines returning parsed `Case` objects instead
of raw HTML. That would require two parsers (one per engine, or one engine
adapting to a shared parser's input shape in two different ways), and two
parsers drift from each other over time — at which point a parser difference
would silently masquerade as an engine difference in the benchmark table,
undermining the whole point of measuring it.

`fetch_next_page` is declared here now, in this plan, but raises
`NotImplementedError` in every implementation until Plan 10. Its request
shape (a `__doPostBack` VIEWSTATE round-trip, most likely, but unconfirmed)
is settled by Plan 06's live recon against the real portal — no spike in
this phase exercised a multi-page result set, so guessing the mechanics here
would risk building against a wrong assumption.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class OdysseySource(Protocol):
    """The HTML-only fetch seam every Odyssey transport engine implements."""

    def fetch_search(self, date_from: str, date_to: str) -> str:
        """Run the Date-Filed search and return the results page HTML."""
        ...

    def fetch_next_page(self, current_html: str) -> str | None:
        """Fetch the next results page given the current page's HTML.

        Returns `None` when there is no next page. Implemented in Plan 10
        once Plan 06's live recon confirms the pager's request shape.
        """
        ...

    def fetch_detail(self, case_id: str) -> str:
        """Fetch a single case's detail page and return the HTML."""
        ...
