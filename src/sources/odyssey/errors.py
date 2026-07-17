"""Typed exception hierarchy for Odyssey scraping failures (TRAN-07, TRAN-14).

This replaces the legacy script's ~15 bare swallow-and-continue sites (a
catch of the base `Exception` type immediately followed by a no-op `pass` or
`continue`) with named failure modes that carry a case_id and a structured
log record (see `src/common/logging.py`), instead of silently disappearing.

`classify_response` implements D-27's check order exactly, and the order is a
*consequence* of the portal's own behavior, not an arbitrary convention:

    1. If a transport exception occurred (timeout, dropped connection), raise
       `BlockedError` immediately. The portal drops packets rather than
       refusing, so a transport failure is the only *positive* "blocked"
       signal, and it is available before any response body exists to
       inspect — the body is never consulted once this signal fires.
    2. Otherwise, if the response body carries an auth-expired marker — the
       string `Login.aspx` (the session-bounce redirect target), or
       `name="DateFiledOnAfter"` appearing in what should have been a detail
       page (a detail request that got the search form back) — raise
       `AuthExpiredError`.
    3. Otherwise return `None`. Parser-drift is deliberately NOT raised here:
       it is the residual state — "authenticated, page returned, structure
       absent" — and it is the completeness guard (Plan 04) that raises
       `ParserDriftError` once it inspects the page for structural anchors
       (`th.ssTableHeader[id^='PIr0']`). A page can satisfy both an
       auth-expired marker and an absent structural anchor at once (e.g. a
       login-bounce page has no PIr0 table either); the fixed check order
       above resolves that tie to auth-expired, never parser-drift, because
       step 2 runs — and can raise — before parser-drift is ever considered.

This portal returns HTTP 200 for nearly everything, including expired-session
bounces (RESEARCH.md, PROJECT.md, and the first-party spikes all confirm
this). Status codes carry almost no signal on this portal and MUST NOT be
used as the discriminator anywhere in this module or its callers.
"""

from __future__ import annotations


class OdysseyError(Exception):
    """Base class for every typed Odyssey scraping failure.

    Every subclass carries a `case_id` (None for pre-detail failures, e.g. a
    session-establishment timeout that has no case context yet) and a
    class-level `error_code` used as the structured log field.
    """

    error_code: str = "odyssey-error"

    def __init__(self, message: str = "", case_id: str | None = None) -> None:
        self.case_id = case_id
        self.message = message
        super().__init__(str(self))

    def __str__(self) -> str:
        case_part = f"case_id={self.case_id} " if self.case_id else ""
        rendered = f"[{self.error_code}] {case_part}{self.message}".strip()
        return rendered


class AuthExpiredError(OdysseyError):
    """The session bounced to the login page, or a detail request got the search form back."""

    error_code = "auth-expired"


class BlockedError(OdysseyError):
    """A transport-level failure (timeout, connection dropped) — the portal's only refusal signal."""

    error_code = "blocked"


class ParserDriftError(OdysseyError):
    """Structural anchors absent from an authenticated, successfully-returned page."""

    error_code = "parser-drift"


class IncompleteCaseError(OdysseyError):
    """Structure present but the required-field manifest failed (not a mere absent value, D-14)."""

    error_code = "incomplete-case"


class UnmatchedFixtureError(OdysseyError):
    """Fixture-replay lookup missed — D-11 requires naming the method, URL, and semantic key.

    Never falls through to the network; this is a hard fail by design.
    """

    error_code = "unmatched-fixture"

    def __init__(
        self,
        method: str,
        url: str,
        key: object,
        case_id: str | None = None,
    ) -> None:
        self.method = method
        self.url = url
        self.key = key
        message = f"No fixture for {method} {url} key={key}"
        super().__init__(message, case_id=case_id)


_AUTH_EXPIRED_MARKERS = ("Login.aspx", 'name="DateFiledOnAfter"')


def classify_response(
    html: str,
    exc: Exception | None,
    case_id: str | None = None,
) -> None:
    """Classify a fetch outcome per D-27's fixed check order (see module docstring).

    Raises `BlockedError` or `AuthExpiredError` on a positive signal; returns
    `None` when neither fires. A `None` return does NOT mean "success" — it
    means this classifier found no auth/transport signal. Parser-drift, the
    residual third state, is raised later by the completeness guard.
    """
    if exc is not None:
        raise BlockedError(str(exc), case_id=case_id)
    if any(marker in html for marker in _AUTH_EXPIRED_MARKERS):
        raise AuthExpiredError("session bounced to login/search form", case_id=case_id)
    return None
