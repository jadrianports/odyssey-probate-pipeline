"""Timezone-explicit MM/DD/YYYY parsing for filing dates and DOD values (TRAN-13).

Uses stdlib `zoneinfo` rather than hand-rolled UTC-offset arithmetic — DST
transitions (spring-forward/fall-back) silently corrupt hand-rolled offset
math, and `zoneinfo` (3.9+, no extra dependency) is the standard-library-
correct answer (RESEARCH.md Don't Hand-Roll).

Date-boundary inclusivity for `DateFiledOnAfter` — whether the boundary day
itself is included in a search range — is an open empirical question
(CONTEXT.md Open Question 2, ROADMAP Risk Notes) that Plan 06's live recon
settles. `parse_court_date` parses a single date value; it encodes no
assumption about how a range's endpoints are interpreted.
"""

from __future__ import annotations

from datetime import datetime

from zoneinfo import ZoneInfo

from src.sources.odyssey.errors import IncompleteCaseError

CHICAGO = ZoneInfo("America/Chicago")

_DATE_FORMAT = "%m/%d/%Y"


def parse_court_date(value: str | None) -> datetime | None:
    """Parse a MM/DD/YYYY filing-date or DOD string as an explicit America/Chicago datetime.

    Returns `None` for `None`, an empty string, or a whitespace-only string —
    an absent DOD is real data (D-16's reasoning), not a parse failure.

    Raises `IncompleteCaseError`, naming the offending value, for any input
    that is not exactly `MM/DD/YYYY` (including ISO-formatted dates and
    out-of-range values like day 13 of a month). The portal emits MM/DD/YYYY
    only — proven by the legacy `DOD:\\s*(\\d{2}/\\d{2}/\\d{4})` regex at line
    638 — and a lenient or `dateutil`-style fuzzy parser would silently
    accept drift instead of surfacing it.
    """
    if value is None or not value.strip():
        return None
    try:
        parsed = datetime.strptime(value, _DATE_FORMAT)
    except ValueError as exc:
        raise IncompleteCaseError(f"invalid court date string: {value!r}") from exc
    return parsed.replace(tzinfo=CHICAGO)
