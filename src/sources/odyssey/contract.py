"""The one declarative selector + field-set contract for the parsing path (D-17).

Before this module, the load-bearing party role anchor
(`th.ssTableHeader[id^='PIr0']`) and its paired case-metadata label anchor
(`th.ssTableHeaderLabel`) were string literals duplicated across
`src/validation/completeness.py` and `src/sources/odyssey/parser.py`, and the
five-field CRM load-bearing set (`CRM_LOAD_BEARING_FIELDS`) lived only in
`tools/live_preflight.py`. Two modules checking "the same" selector by
independently-typed copies is exactly the seam where a live parse-drift
canary and an offline CI test could silently drift apart and check different
things. This module makes that structurally impossible: one definition, N
consumers, all resolving by identity.

**Runtime consumers (D-18) — exactly these two, no others:**

- `src/sources/odyssey/parser.py` — `_extract_case_metadata` and
  `_extract_parties` resolve `ROLE_ANCHOR_SELECTOR` / `LABEL_ANCHOR_SELECTOR`
  from here. `_extract_parties_fallback` deliberately does NOT adopt the
  contract — its broader, id-agnostic scan exists precisely to recover pages
  where the strict `PIr0`/`PIr1` id convention has already broken down, so
  coupling it to the strict anchors would defeat its own purpose.
- `src/validation/completeness.py` — `validate()`'s structural-anchor check
  resolves both anchors from here.

**Deliberately NOT a consumer:** `src/anonymize/anonymizer.py` and
`src/anonymize/ci_scan.py` keep their own independent selector copies.
`ci_scan.py` reads the `PIr1` name-cell id prefix to drive the blocking PII
gate — a different selector serving a different job (redaction, not parsing)
— and coupling it to this contract would let a parsing-motivated selector
edit silently move the anonymization boundary (T-11-03). This exclusion is
kept honest as a standing test gate, not just a comment, by
`tests/test_selector_contract.py::test_anonymize_modules_do_not_import_the_contract`.

**Offline consumer:** `tests/test_selector_contract.py` asserts every
selector here against the whole anonymized happy-path fixture corpus, so a
selector edit that would break the live canary fails CI immediately, before
it ever reaches the portal.

All values below are module-level literal constants only — no environment
variable, no file read, no runtime construction (T-11-11) — so nothing
outside the repo can influence what the parser, the completeness guard, or
the offline contract test looks for.
"""

from __future__ import annotations

from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# D-17/D-18 -- the load-bearing case-detail-page anchors.
#
# Values moved verbatim from `src/validation/completeness.py`'s former
# `_ROLE_ANCHOR_SELECTOR` / `_LABEL_ANCHOR_SELECTOR` module constants -- do
# not retype these from memory or "clean them up"; any edit here is a
# behavior change to the live canary and the CI contract test alike.
# ---------------------------------------------------------------------------

ROLE_ANCHOR_SELECTOR: str = "th.ssTableHeader[id^='PIr0']"
"""The party role-header anchor. Present on every real CaseDetail page
(`.planning/spikes/spike_detail.py` -- "selectors intact on 5/5 pages").
Its absence means the page's structural scaffolding is gone, regardless of
what field values happen to be present -- this is `validate()`'s D-14
structural-anchor check."""

LABEL_ANCHOR_SELECTOR: str = "th.ssTableHeaderLabel"
"""The case-metadata label anchor (Date Filed, Case Type, ...). Paired with
`ROLE_ANCHOR_SELECTOR` in `validate()`'s structural-anchor check -- both must
be present, or the page has drifted."""


# ---------------------------------------------------------------------------
# D-22 -- the five-field CRM load-bearing set, promoted out of
# `tools/live_preflight.py` (former `CRM_LOAD_BEARING_FIELDS`, line ~386)
# into `src/` so both the live canary and the CI contract test read the
# same definition Phase 10's D-03 severity rule already established.
# ---------------------------------------------------------------------------

CRM_LOAD_BEARING_FIELDS: tuple[str, ...] = ("case_number", "filing_date", "name", "role", "address")
"""The exact fields the CRM CSV depends on. `case_number`/`filing_date` are
case-level (read off `ValidatedCase`); `name`/`role`/`address` are
party-level (read off any `Party` -- see `_field_presence`'s any-party rule
in `tools/live_preflight.py`, fixed for real in 10-06).

**This order is load-bearing and is never re-sorted by any consumer** (Edge,
CNRY-04): every consumer that reports, stores, or renders these five fields
preserves this exact tuple order, so two reports of equal values are
byte-comparable. Drift in any of these produces a worthless CRM deliverable;
drift in any other field (`case_type`, `case_status`, `gender`, `dod`,
`attorney`, `attorney_phone`) is merely interesting, not load-bearing.
"""


# ---------------------------------------------------------------------------
# D-05 -- the search-form load-bearing field contract (CNRY-02's offline
# half). Named fields from `_fetch_search_once`
# (`src/sources/odyssey/httpx_source.py`) plus the two hidden-field-echo
# names `serialize_form` (`src/sources/odyssey/forms.py`) must carry
# forward verbatim.
# ---------------------------------------------------------------------------

SEARCH_FORM_REQUIRED_FIELDS: tuple[str, ...] = (
    "SearchBy",
    "SearchType",
    "SearchMode",
    "StatusType",
    "AllStatusTypes",
    "SortBy",
    "__VIEWSTATE",
    "__EVENTVALIDATION",
)
"""Named search-form fields that must exist on a fetched node-select/search
page. `__VIEWSTATE` / `__EVENTVALIDATION` are the opaque ASP.NET hidden-field
echo (`serialize_form`'s docstring, D-05); the rest are the explicit fields
`_fetch_search_once` sets on every search POST."""

SEARCH_FORM_SELECT_FIELDS: frozenset[str] = frozenset({"SortBy"})
"""`SortBy` is never set explicitly in the search POST body; it survives
only because `serialize_form` echoes the currently-selected option of the
page's own `<select name="SortBy">` (`src/sources/odyssey/forms.py`'s
docstring warning). If it ever becomes an `<input>`, sort order silently
changes and the search returns a different page of results with no error --
this is the project's documented `SortBy` landmine, and this contract is
what lets an offline test catch it before it reaches the portal."""


def check_search_form_fields(soup: BeautifulSoup) -> dict[str, str]:
    """Check `SEARCH_FORM_REQUIRED_FIELDS` against an already-parsed
    node-select/search page, returning `{field_name: status}`.

    `status` is one of the literals `"ok"`, `"absent"`, `"wrong-kind"`. For
    each required field name: absent from the page entirely -> `"absent"`;
    present but the wrong element kind (must be a `<select>` iff the name is
    in `SEARCH_FORM_SELECT_FIELDS`, must NOT be a `<select>` otherwise) ->
    `"wrong-kind"`; otherwise -> `"ok"`.

    Pure function: never raises, never fetches, takes the soup as a
    parameter and constructs nothing (this project's dependency-injection
    convention -- see `tools/live_preflight.py`'s module docstring).
    """
    statuses: dict[str, str] = {}
    for name in SEARCH_FORM_REQUIRED_FIELDS:
        element = soup.select_one(f'[name="{name}"]')
        if element is None:
            statuses[name] = "absent"
            continue
        is_select = element.name == "select"
        must_be_select = name in SEARCH_FORM_SELECT_FIELDS
        if is_select != must_be_select:
            statuses[name] = "wrong-kind"
        else:
            statuses[name] = "ok"
    return statuses
