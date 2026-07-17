"""Semantic key derivation shared by capture (`capture.py`) and the fixture-replay
transport (Plan 08) -- D-10.

The key identifies *which page was asked for*: method, the URL with its query string
dropped (so a GET's `CaseID`/`ID` and a POST's form-encoded equivalents are read the
same way, via the whitelist below rather than the raw querystring), and a whitelisted
subset of the request's fields.

**Deliberately excludes `__VIEWSTATE`, `__EVENTVALIDATION`, and
`__VIEWSTATEGENERATOR`.** These are opaque, per-session ASP.NET state blobs
regenerated on every response -- keying on them would make every fixture single-use,
breaking the moment it was recorded. This is the acknowledged cost of D-10: semantic
keying cannot, by itself, catch a missing VIEWSTATE echo. A code change that stops
echoing VIEWSTATE verbatim would still match the fixture (the key doesn't look at
VIEWSTATE) and go green here, while the live portal would reject the request. Plan 08
adds a separate, explicit assertion against the capture sidecar's recorded
`served_viewstate` value that closes this gap -- do not treat this key as covering it.

**No page-number/pagination field.** RESEARCH.md's Assumptions Log A1 (and this
project's early design drafts) hypothesized a `__doPostBack`
`__EVENTTARGET`/`__EVENTARGUMENT` pager -- architecturally plausible for ASP.NET
WebForms in general, but explicitly flagged portal-unconfirmed.
`.planning/phases/01-transport-browser-free-extraction-measured/01-RECON.md` (Plan
06's live measurement) replaced that prior with a fact: the Date-Filed search
(`SearchBy=6`/`SearchMode=FILED`) does not paginate at all -- it hard-caps the result
set at 200 rows and returns a literal truncation warning instead of a pager
(`__doPostBack` occurs zero times across five measured date-range widths, from
below-cap to an 11-year span). There is therefore no page dimension to key on for this
search type. If a future search type introduces real pagination, extend
`SEMANTIC_FIELDS` then, against a fresh measurement -- not by re-adding this prior.
"""

from __future__ import annotations

from urllib.parse import parse_qsl

import httpx

# The concrete field names to whitelist, sourced from the spike-proven payload:
# SearchBy/SearchType/SearchMode/DateFiledOnAfter/DateFiledOnBefore
# (spike_httpx.py:60-69), NodeID (spike_httpx.py:23-24), and CaseID
# (spike_detail.py:53). Explicitly excludes __VIEWSTATE / __EVENTVALIDATION /
# __VIEWSTATEGENERATOR -- see module docstring.
SEMANTIC_FIELDS: frozenset[str] = frozenset(
    {
        "SearchBy",
        "SearchType",
        "SearchMode",
        "DateFiledOnAfter",
        "DateFiledOnBefore",
        "NodeID",
        "CaseID",
    }
)

assert "__VIEWSTATE" not in SEMANTIC_FIELDS
assert "__EVENTVALIDATION" not in SEMANTIC_FIELDS
assert "__VIEWSTATEGENERATOR" not in SEMANTIC_FIELDS

SemanticKey = tuple[str, str, tuple[tuple[str, str], ...]]


def semantic_key(request: httpx.Request) -> SemanticKey:
    """Return a deterministic `(method, url_without_query_noise, whitelisted field
    pairs)` tuple for `request`.

    Stable across processes: the same request (method + base URL + whitelisted field
    values) always yields the same key, and therefore the same derived fixture
    filename (`capture.py`'s `_digest_for`). Two requests differing only in
    `__VIEWSTATE`/`__EVENTVALIDATION`/`__VIEWSTATEGENERATOR` produce an equal key;
    two requests differing in any whitelisted field (e.g. `DateFiledOnAfter`) produce
    a different key. A detail GET (`CaseDetail.aspx?CaseID=...`) keys on `CaseID`,
    read from the URL's query string rather than a form body.

    Field values are read from both the URL's query string and the form-encoded
    request body (whichever is present) -- a GET's `CaseID` lives in the query
    string, a POST's `SearchBy`/`DateFiledOnAfter`/etc. live in the body. Both are
    filtered through the same `SEMANTIC_FIELDS` whitelist, and the result is
    deduplicated and sorted so the key never depends on dict/parse ordering.
    """
    method = request.method.upper()
    url = request.url
    base_url = f"{url.scheme}://{url.host}{url.path}"

    fields: dict[str, str] = {}
    for name, value in url.params.multi_items():
        if name in SEMANTIC_FIELDS:
            fields[name] = value

    # A request built and sent by a real httpx.Client (as opposed to one
    # constructed directly, as in tests) may not have materialized its body yet
    # -- `.read()` is idempotent and safe to call even when the content is
    # already available (e.g. a directly-constructed httpx.Request in a test).
    request.read()
    body = request.content
    if body:
        decoded = body.decode("utf-8", errors="replace")
        for name, value in parse_qsl(decoded, keep_blank_values=True):
            if name in SEMANTIC_FIELDS:
                fields[name] = value

    return (method, base_url, tuple(sorted(fields.items())))
