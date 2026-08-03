"""Shape-preserving HTML anonymizer -- locate via parse, replace via string substitution
(D-22, FIX-01/FIX-02).

**The whole module obeys one rule, stated here as a prohibition: use bs4 to FIND the
PII, never to WRITE the output.** bs4 knows that `th#PIr1X` holds a name and that the
following row's `td` holds an address -- that structural knowledge is what makes
*locating* PII reliable. But bs4's tree-to-text serialization methods (re-stringifying
the parsed tree, or its pretty-printing equivalent) normalize attribute order, quoting,
and whitespace on the way back out. A fixture built that way would stop being real
ASP.NET output, and every parser test downstream would then be passing against HTML the
portal never actually sends. So: locate with bs4, but apply every replacement as a
literal string substitution on the *original* `html` argument, and never re-stringify
the soup on the way out.

**Honest limitation, stated plainly rather than implied away (D-20).** This module
keeps case numbers, CaseIDs, filing dates, case types, and case statuses untouched --
they carry no personal detail and the parser's own tests need real ones (the `-P`
probate filter keys off case-number format; the pinned benchmark CaseID list depends on
real CaseIDs). But keeping CaseIDs means an anonymized fixture stays **linkable**:
anyone with portal access can fetch a retained CaseID and see the real names this module
replaced. This is a "don't republish PII" measure, not an "unlinkable" one. Defensible
for public-record data, but the project README (Phase 6) must say so plainly rather than
imply a stronger anonymity guarantee than actually exists here.
"""

from __future__ import annotations

import hashlib
import re

from src.anonymize import pools

# Party role header -> name header id convention, spike-verified over httpx-fetched
# HTML (`.planning/spikes/spike_detail.py:84-85`): PIr0X holds the role, PIr1X holds the
# paired name, same trailing digit.
_ROLE_SELECTOR = "th.ssTableHeader[id^='PIr0']"

# Legacy `_parse_name` (montgomery_probate_odyssey_mctx_org.py:685) strips this suffix
# case-insensitively before parsing the primary name. Kept identical here so the
# anonymizer decomposes a name exactly the way the parser it is protecting will.
_AKA_RE = re.compile(r"(\s+[Aa]lso\s+[Kk]nown\s+[Aa]s\b)(.*)", re.DOTALL)

# Attorney phone shape, identical to the legacy extraction regex
# (montgomery_probate_odyssey_mctx_org.py:650).
_PHONE_RE = re.compile(r"\d{3}[-.]?\d{3}[-.]?\d{4}")

# DOD/DOB label + value, identical shape to the legacy regex
# (montgomery_probate_odyssey_mctx_org.py:638, :748).
_DATE_LABEL_RE = re.compile(r"(?:DOD|DOB):\s*(\d{2}/\d{2}/\d{4})")

# Public (D-08's row-transform seam consumes this by identity rather than
# typing a third copy of the literal). Deliberately NOT imported by
# `src/anonymize/ci_scan.py`, which keeps its own separate copy of this same
# literal on purpose: the scanner is the second, independent layer of the
# two-layer PII defence (this module is layer 1, the row/HTML substitution;
# `ci_scan.py` is layer 2, the post-write scan). Coupling the scanner's copy
# to this one would let a single edit silently move both layers at once,
# which is exactly the failure mode having two independent layers exists to
# prevent.
CONFIDENTIAL_MARKER = "** Confidential Address **"


def anonymize_html(html: str) -> str:
    """Return `html` with every person-identifying value replaced by a deterministic
    synthetic value of the same shape, and every other byte untouched.

    Scrubs (D-20): party names, street addresses, attorney names/phones, dates of
    death, dates of birth. Leaves untouched: case numbers, CaseIDs, filing dates, case
    types, case statuses, an empty/whitespace-only value (a true absence is real data
    under D-16's three-valued model, not something to synthesize a fake value for), and
    the literal `** Confidential Address **` court-redaction marker.

    Replacement pairs are applied **longest find-string first**, not in
    collection order. A shorter `find` value that happens to be a prefix (or any
    other substring) of a longer, not-yet-applied `find` value -- e.g. a party
    with two "Also Known As" segments sharing the same real surname and given
    name but differing only by a trailing middle initial or suffix, confirmed
    present in real captured portal data (Plan 07's live capture run) -- would
    otherwise have its shorter occurrence's replacement silently consume part of
    the longer occurrence's raw text first, leaving a corrupted mix of a fake
    prefix followed by an un-redacted real suffix on the page once the longer
    pair's own (now no-longer-matching) `find` fails to locate anything.
    Descending-length ordering guarantees the most specific match for any given
    location is always applied before a shorter, broader one that could
    partially overlap it.

    Applied in a **single left-to-right pass over the ORIGINAL `html`**, not a
    sequence of whole-string `.replace()` calls (WR-02). A synthetic
    replacement value (drawn from the small, fixed `pools.SURNAMES`/
    `GIVEN_NAMES`/`MIDDLE_NAMES`/`STREETS` pools) can itself contain a
    substring identical to a still-pending, shorter `find` queued for a
    different, unrelated real value elsewhere on the page -- a repeated
    whole-string `.replace()` re-scans the already-mutated string on every
    call and cannot distinguish "the occurrence I meant to redact" from "an
    occurrence that only exists because an earlier replacement put it
    there", and would replace inside the already-anonymized text too. A
    single `re.sub` over one compiled alternation (still longest-`find`-first,
    so the same "most specific match wins" ordering above still holds --
    `|`-alternation tries each alternative in listed order at a given
    position and commits to the first that matches) scans the untouched
    original text exactly once; it can never see, and therefore never
    re-match, a byte it has already written earlier in this same pass.
    """
    replacements = _collect_replacements(html)
    return _apply_replacements(html, replacements)


def _apply_replacements(html: str, replacements: list[tuple[str, str]]) -> str:
    pairs = [(find, replace) for find, replace in replacements if find]
    if not pairs:
        return html
    ordered = sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)
    # Duplicate `find` strings are only ever produced by this module's own
    # deterministic queue functions re-deriving the identical replacement for
    # the identical real value (e.g. the same address text split across two
    # cells) -- so which duplicate "wins" in this dict is never observable.
    replace_by_find = dict(ordered)
    pattern = "|".join(re.escape(find) for find, _replace in ordered)
    return re.sub(pattern, lambda m: replace_by_find[m.group(0)], html)


def fake_name_for(real_name: str) -> str:
    """Shape-preserving synthetic name generator -- the mechanism FIX-02 lives in.

    Decomposes `real_name` using the same rules the legacy `_parse_name`
    (`montgomery_probate_odyssey_mctx_org.py:679-698`) consumes: strip any "Also Known
    As" suffix first, then branch on whether a comma is present. Each component is
    substituted independently through the matching pool (surname/given/middle), then
    reassembled with identical punctuation and spacing to the original -- same comma
    position, same "Also Known As" literal and surrounding whitespace, same
    hyphenation -- so the shape survives because it is reconstructed deliberately, not
    incidentally.
    """
    if not real_name or not real_name.strip():
        return ""
    name = real_name.strip()
    aka_match = _AKA_RE.search(name)
    if aka_match:
        primary = name[: aka_match.start()].strip()
        aka_literal = aka_match.group(1)
        alias_raw = aka_match.group(2)
        alias_leading_ws = alias_raw[: len(alias_raw) - len(alias_raw.lstrip())]
        alias = alias_raw.strip()
        fake_primary = _fake_primary_name(primary)
        fake_alias = _fake_primary_name(alias) if alias else ""
        return f"{fake_primary}{aka_literal}{alias_leading_ws}{fake_alias}"
    return _fake_primary_name(name)


def fake_date_for(real_date: str) -> str:
    """Deterministic synthetic date in identical MM/DD/YYYY shape (used for DOD/DOB).

    Not drawn from a pool (dates are effectively unbounded, unlike names/streets) --
    hashed directly into a plausible month/day/year, same construction as `pools.pick`
    (SALT-seeded SHA-256), so it is stable across processes for the same input.
    """
    if not real_date or not real_date.strip():
        return ""
    normalized = real_date.strip()
    digest = hashlib.sha256((pools.SALT + normalized).encode("utf-8")).hexdigest()
    n = int(digest, 16)
    month = (n % 12) + 1
    day = (n // 12 % 28) + 1
    year = 1990 + (n // (12 * 28) % 40)
    return f"{month:02d}/{day:02d}/{year:04d}"


def _fake_primary_name(name: str) -> str:
    """Decompose+reconstruct a name with no "Also Known As" suffix already stripped."""
    if not name:
        return ""
    if "," in name:
        last_part, _, rest_part = name.partition(",")
        surname_text = last_part.strip()
        fake_surname = _pick_surname_matching_shape(surname_text) if surname_text else ""
        given_tokens = rest_part.strip().split()
        fake_given = _fake_given_and_middle_tokens(given_tokens)
        if fake_given:
            return f"{fake_surname}, {' '.join(fake_given)}"
        return f"{fake_surname},"
    tokens = name.split()
    if not tokens:
        return ""
    if len(tokens) == 1:
        return pools.pick(pools.GIVEN_NAMES, tokens[0])
    given_token, *rest_tokens = tokens
    surname_text = rest_tokens[-1]
    middle_tokens = rest_tokens[:-1]
    given_and_middle_fake = _fake_given_and_middle_tokens([given_token, *middle_tokens])
    fake_surname = _pick_surname_matching_shape(surname_text)
    return " ".join([*given_and_middle_fake, fake_surname])


def _fake_given_and_middle_tokens(tokens: list[str]) -> list[str]:
    """D-16: bound the output to at most surname + given + one middle token.

    A scrubbed name with many middle tokens (an "Also Known As" chain with
    several aliases, each contributing a real token to the same primary name)
    otherwise produces an unbounded synthetic middle-token list -- a 20+ token
    chain that renders unrealistically in the case table and the CSV export.
    De-duping repeated real tokens BEFORE mapping (case-insensitively, since
    `pools.pick` itself normalizes case) means a name with the same real token
    repeated several times doesn't inflate the middle-token count for no
    reason. `pools.pick(pool, seed)` stays seeded off the original token text
    exactly as before -- the deterministic salted mapping for a given real
    token is unchanged; only how many middle tokens get mapped at all is
    bounded.
    """
    if not tokens:
        return []
    fake = [pools.pick(pools.GIVEN_NAMES, tokens[0])]
    deduped_middles = _dedupe_preserve_order(tokens[1:])
    if deduped_middles:
        fake.append(pools.pick(pools.MIDDLE_NAMES, deduped_middles[0]))
    return fake


def _dedupe_preserve_order(tokens: list[str]) -> list[str]:
    """De-dupe `tokens` case-insensitively (matching `pools.pick`'s own case
    normalization), keeping first-seen order and dropping empty/whitespace-only
    entries."""
    seen: set[str] = set()
    deduped: list[str] = []
    for token in tokens:
        key = token.strip().upper()
        if key and key not in seen:
            seen.add(key)
            deduped.append(token)
    return deduped


def _pick_surname_matching_shape(real_surname: str) -> str:
    """Select a synthetic surname with the same hyphenation/word-count shape.

    `pools.SURNAMES` deliberately holds at least one hyphenated entry and one
    multi-word entry (see pools.py) specifically so this filtered-subset selection
    always has a same-shape target to pick from.
    """
    if "-" in real_surname:
        candidates = tuple(s for s in pools.SURNAMES if "-" in s)
    elif " " in real_surname:
        candidates = tuple(s for s in pools.SURNAMES if " " in s and "-" not in s)
    else:
        candidates = tuple(s for s in pools.SURNAMES if "-" not in s and " " not in s)
    if not candidates:
        candidates = pools.SURNAMES
    return pools.pick(candidates, real_surname)


def fake_address_for(real_address: str) -> str:
    """Deterministic synthetic street address, same rough shape as the legacy
    single-line comma-joined address string -- the public sibling of
    `fake_name_for`/`fake_date_for` (D-08).

    Same determinism property as its two siblings: SALT-seeded SHA-256 via
    `pools.pick`, stable across every process and every run, so the same
    real address maps to the same synthetic address in the committed HTML
    fixtures and in any CSV row built from the same value. Returns the
    empty string for an empty or whitespace-only `real_address`, matching
    `fake_name_for`/`fake_date_for`/`pools.pick`'s own "empty input -> empty
    output" convention -- an absent address is real data (D-16's
    three-valued model), not something to synthesize a fake value for.
    """
    if not real_address or not real_address.strip():
        return ""
    street = pools.pick(pools.STREETS, real_address)
    city = pools.pick(pools.CITIES, real_address + "|city")
    state = pools.pick(pools.STATES, real_address + "|state")
    zip_code = pools.pick(pools.ZIPS, real_address + "|zip")
    return f"{street}, {city}, {state} {zip_code}"


# A standalone "Also Known As" connector that ended up on its OWN text node
# (physically separated from both the primary name and the alias by an embedded
# tag, e.g. a <br>) is a fixed, non-PII label -- see _queue_name's docstring.
_AKA_LABEL_ONLY_RE = re.compile(r"^\s*[Aa]lso\s+[Kk]nown\s+[Aa]s\s*$")

# Attorney-cell text nodes that are pure boilerplate, never a name -- see
# _queue_attorney's docstring.
_ATTORNEY_LABEL_ONLY = frozenset({"Retained", "Attorney", "Attorneys"})

# The case-caption heading ("Estate of: <decedent name>") -- see
# _queue_case_caption's docstring for why this is a SEPARATE PII surface from the
# PIr0/PIr1 role-header rows the rest of this module walks.
_ESTATE_CAPTION_LABEL_RE = re.compile(r"^\s*Estate of:\s*")


def _queue_name(tag, replacements: list[tuple[str, str]]) -> None:
    """Queue a same-shape synthetic replacement for every non-empty text node
    inside a name-bearing element (a role/name `<th>`, or an attorney `<td>`
    calling in for its own name-shaped node).

    **Operates per text node, never on the element's merged `get_text()`
    value.** A name split across an embedded tag -- e.g. a `<br>` physically
    separating a primary name from an "Also Known As <alias>" line, confirmed
    present in real captured portal data (Plan 07's live capture) -- produces a
    merged string that is NOT a contiguous span of the raw HTML. A literal
    `str.replace` against that merged string silently finds nothing and leaves
    the real name sitting on the page untouched -- exactly the kind of failure
    D-23 exists to make structurally impossible. Each `bs4.NavigableString`, by
    construction, always IS such a contiguous span, so per-node replacement
    always finds something to replace.

    `fake_name_for` already handles an "Also Known As" suffix correctly when it
    shares a single text node with the primary name (the common, single-line
    case `test_anonymizer.py::test_shape_preservation` exercises) -- this
    function does not change that path. It only adds coverage for the
    multi-node case by skipping a text node that is the AKA connector alone.
    """
    for node in tag.find_all(string=True):
        stripped = str(node).strip()
        if not stripped or _AKA_LABEL_ONLY_RE.match(stripped):
            continue
        replacements.append((stripped, fake_name_for(stripped)))


def _queue_address(tag, replacements: list[tuple[str, str]]) -> None:
    """Per-text-node address replacement -- see `_queue_name`'s docstring for the
    general "merged get_text() is not a raw-HTML-contiguous span" reasoning.

    A real address cell frequently splits street and city/state/zip across an
    embedded `<br>` (measured against live captures, Plan 07's capture run);
    each non-empty text node gets its own independently-computed synthetic
    replacement, so both lines are scrubbed regardless of how many nodes the
    cell's markup happens to split the value across.
    """
    for node in tag.find_all(string=True):
        stripped = str(node).strip()
        if not stripped or CONFIDENTIAL_MARKER in stripped:
            # Empty/whitespace-only: a true absence is real data (D-16), leave
            # untouched. Confidential marker: a court redaction, not PII -- the
            # parser's confidential branch must still fire against the
            # anonymized fixture.
            continue
        replacements.append((stripped, fake_address_for(stripped)))


def _queue_dates(text: str, replacements: list[tuple[str, str]]) -> None:
    for match in _DATE_LABEL_RE.finditer(text):
        real_date = match.group(1)
        replacements.append((real_date, fake_date_for(real_date)))


def _queue_attorney(tag, replacements: list[tuple[str, str]]) -> None:
    """Per-text-node attorney-cell replacement -- see `_queue_name`'s docstring
    for the general reasoning.

    A real attorney cell typically renders as several `<br>`-separated lines
    (name, retention status, phone). Every phone-shaped run in every node is
    replaced with a pooled fictional number (this already worked correctly
    even before this fix, since a phone number's own digits are never split by
    an embedded tag). The first node whose text is not pure boilerplate
    (`Retained`/`Attorney`/`Attorneys`) and is not itself a DOD/DOB label is
    treated as the attorney's name and replaced with a synthetic one --
    matching the single-node case's existing, already-tested behavior exactly
    when the whole cell is one text node, and extending it correctly when the
    cell is split across several.
    """
    named = False
    for node in tag.find_all(string=True):
        stripped = str(node).strip()
        if not stripped:
            continue
        for phone_match in _PHONE_RE.finditer(stripped):
            real_phone = phone_match.group(0)
            replacements.append((real_phone, pools.pick(pools.PHONES, real_phone)))
        remainder = _PHONE_RE.sub("", stripped).strip()
        if not remainder or remainder in _ATTORNEY_LABEL_ONLY:
            continue
        if not named and not _DATE_LABEL_RE.search(stripped):
            replacements.append((stripped, _fake_primary_name(stripped)))
            named = True


def _queue_case_caption(soup, replacements: list[tuple[str, str]]) -> None:
    """Queue a same-shape synthetic replacement for the case-caption heading
    (`Estate of: <decedent name>`) -- a party name that lives OUTSIDE the
    `PIr0`/`PIr1` role-header rows every other function in this module walks.

    **Confirmed present, and confirmed entirely unscrubbed before this fix, on
    every real captured probate detail page** (Plan 07's live capture run --
    11/11 fixtures had it). This is not a variant of the earlier `<br>`-merge
    bug; it is a second PII surface the role-header traversal never visits at
    all, because the caption sits in the page's title area, not inside a
    `PIr0`-anchored table row. D-23's guarantee only holds if every surface is
    covered, so this function is called unconditionally by `_collect_replacements`
    rather than folded into the role-header loop.

    The literal `"Estate of: "` label is left untouched (it is boilerplate, not
    PII); only the name portion is replaced. Operates per text node -- for the
    same "merged get_text() may not be a raw-HTML-contiguous span" reason
    `_queue_name` documents -- so a caption whose AKA suffix is split across an
    embedded tag is still fully covered, not just the common single-node case.
    """
    for text_node in soup.find_all(string=_ESTATE_CAPTION_LABEL_RE):
        raw = str(text_node)
        label_match = _ESTATE_CAPTION_LABEL_RE.match(raw)
        if label_match is None:
            continue
        remainder_stripped = raw[label_match.end() :].strip()
        if remainder_stripped and not _AKA_LABEL_ONLY_RE.match(remainder_stripped):
            replacements.append((remainder_stripped, fake_name_for(remainder_stripped)))

        parent = text_node.parent
        if parent is None:
            continue
        for node in parent.find_all(string=True):
            if node is text_node:
                continue
            stripped = str(node).strip()
            if not stripped or _AKA_LABEL_ONLY_RE.match(stripped):
                continue
            replacements.append((stripped, fake_name_for(stripped)))


# --- Search-results-page party/style scrubbing --------------------------------------
#
# A search-results page (`search_*.html` fixtures) has no id/class markers on its
# per-case cells the way a detail page's `PIr0`/`PIr1` role-header rows do -- verified
# directly against real captured `tests/fixtures/happy_path/search_*.html`, which carry
# only two ids total (`MainContent`, `SearchParamList`), neither on a case row. The only
# reliable anchor is structural: every genuine case row's first cell holds a
# `CaseDetail.aspx?CaseID=` link, and that row's third cell is always the
# "Style/Defendant Info" column (confirmed against the six `<col width=...>` widths
# every search-results page declares, in this order: Case Number, Citation Number,
# Style/Defendant Info, Filed/Location, Type/Status, Charge(s)).
#
# This is a SECOND, previously entirely unscrubbed PII surface -- distinct from (and
# additional to) the detail-page "Estate of:" case caption `_queue_case_caption`
# already (accidentally, since its regex has no page-type restriction) partly covers.
# Confirmed present and unscrubbed on real captured search results before this fix: an
# all-caps "ESTATE OF:" variant (the detail-page caption regex is case-sensitive and
# only matches "Estate of:"), "GUARDIANSHIP OF:", "Ex Parte:", "In Re:" single-person
# captions, and full "<plaintiff> vs. <defendant>" / "<plaintiff> v. <defendant>" civil
# and criminal case styles -- none of which any existing function in this module or
# `ci_scan.py` ever visited.
_CASE_DETAIL_HREF_RE = re.compile(r"CaseDetail\.aspx\?CaseID=")

# Single-person case-caption labels this column uses across the non-probate case types
# a broad Date-Filed search also returns (case-insensitive: the portal is inconsistent
# about casing across case types -- both "Estate of:" and "ESTATE OF:" are confirmed
# present in real captures).
_STYLE_LABEL_RE = re.compile(
    r"^\s*(estate of:|guardianship of:|ex parte:|in re:)\s*", re.IGNORECASE
)

# A civil/criminal case style is "<plaintiff> vs. <defendant>" or, less often,
# "<plaintiff> v. <defendant>" -- both confirmed present in real captured search
# results. Split on the FIRST occurrence only: the true plaintiff/defendant separator
# always appears before any incidental "v."/"vs."-shaped substring a defendant's own
# multi-party clause might otherwise contain.
_VS_SPLIT_RE = re.compile(r"\s+vs?\.\s+", re.IGNORECASE)

# Fixed, non-PII boilerplate this column also carries verbatim on some rows (a search-
# criteria echo row and an e-filing-system error marker) -- never a party name, so left
# untouched rather than run through fake_name_for.
_STYLE_BOILERPLATE_RE = re.compile(
    r"^\s*(location\s*:\s*all county courtshelp|filed in error\s*\(efile tech error\))\s*$",
    re.IGNORECASE,
)

# The State always appears as this exact, fixed plaintiff string in every criminal case
# row (confirmed against real captures -- never varies) -- a government entity, not
# personal PII, so preserved verbatim rather than garbled like every other case-style
# substitution below.
_STATE_PLAINTIFF_RE = re.compile(r"^\s*state of texas\s*$", re.IGNORECASE)


def _fake_case_style_for(raw: str) -> str:
    """Scrub a search-results-page "Style/Defendant Info" cell's free text.

    Unlike a detail page's role/name-header pair, this column has no structural
    markup distinguishing a person's name from surrounding case-caption prose ("vs.",
    "Independent Administrator", "All Other Occupants", company suffixes, etc.) --
    and nothing downstream parses this column's content (only the CaseID in the row's
    first cell is ever extracted by `src/sources/odyssey/httpx_source.py` /
    `playwright_source.py`), so exact shape preservation is not a correctness
    requirement here the way it is for detail pages. This trades some caption realism
    for certainty: every person-name-shaped substring is decomposed and replaced via
    the SAME `fake_name_for` pool-based machinery detail pages use, so nothing beyond
    a preserved structural label (`Estate of:`, `State of Texas`, `vs.`/`v.`) or fixed
    boilerplate survives untouched -- a multi-party clause that `fake_name_for`
    doesn't understand semantically still gets fully replaced by *something* fully
    synthetic, never partially replaced, because the whole matched span is always
    handed to `fake_name_for` as one unit.
    """
    stripped = raw.strip()
    if not stripped or _STYLE_BOILERPLATE_RE.match(stripped):
        return raw

    label_match = _STYLE_LABEL_RE.match(raw)
    if label_match:
        label = label_match.group(0)
        remainder = raw[label_match.end() :]
        return f"{label}{fake_name_for(remainder)}"

    vs_match = _VS_SPLIT_RE.search(raw)
    if vs_match:
        left = raw[: vs_match.start()]
        separator = vs_match.group(0)
        right = raw[vs_match.end() :]
        fake_left = left if _STATE_PLAINTIFF_RE.match(left) else fake_name_for(left)
        return f"{fake_left}{separator}{fake_name_for(right)}"

    return fake_name_for(raw)


def _queue_search_result_style(soup, replacements: list[tuple[str, str]]) -> None:
    """Queue same-machinery replacements for every "Style/Defendant Info" cell across
    every search-results table in `soup` -- see the module-level comment above
    `_CASE_DETAIL_HREF_RE` for why this surface needed its own traversal.

    Scoped to tables that actually declare a `th.ssSearchResultHeader` header cell
    (the search-results page's own header row), not merely "any row with a CaseID
    link" tree-wide -- so a detail page that ever grows an unrelated
    `CaseDetail.aspx?CaseID=` cross-reference link (D-20/ci_scan's related-case
    context already anticipates this exists) is never misidentified as a search-
    results row.
    """
    seen_tables: set[int] = set()
    tables = []
    for header in soup.select("th.ssSearchResultHeader"):
        table = header.find_parent("table")
        if table is not None and id(table) not in seen_tables:
            seen_tables.add(id(table))
            tables.append(table)

    for table in tables:
        for row in table.find_all("tr"):
            if row.find("a", href=_CASE_DETAIL_HREF_RE) is None:
                continue
            cells = row.find_all("td")
            if len(cells) < 3:
                continue
            for node in cells[2].find_all(string=True):
                raw = str(node)
                if not raw.strip():
                    continue
                replacements.append((raw, _fake_case_style_for(raw)))


def _collect_replacements(html: str) -> list[tuple[str, str]]:
    """Locate every PII value via bs4, WITHOUT ever writing through the soup.

    Returns `(exact_original_text, replacement_text)` pairs to be applied to the
    original `html` string by the caller -- this function only reads.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    replacements: list[tuple[str, str]] = []

    _queue_case_caption(soup, replacements)
    _queue_search_result_style(soup, replacements)

    for role_header in soup.select(_ROLE_SELECTOR):
        role_id = role_header.get("id") or ""
        name_id = role_id.replace("PIr0", "PIr1")
        name_header = soup.find(id=name_id)
        if name_header is not None:
            _queue_name(name_header, replacements)

        parent_row = role_header.find_parent("tr")
        if parent_row is None:
            continue

        for cell in parent_row.find_all("td"):
            cell_text = cell.get_text()
            stripped_cell = cell_text.strip()
            if not stripped_cell:
                continue
            if "DOD:" in stripped_cell or "DOB:" in stripped_cell:
                _queue_dates(cell_text, replacements)
            elif _PHONE_RE.search(stripped_cell) or "Retained" in stripped_cell or (
                "Attorney" in stripped_cell
            ):
                _queue_attorney(cell, replacements)

        next_row = parent_row.find_next_sibling("tr")
        if next_row is not None:
            for addr_cell in next_row.find_all("td"):
                addr_text = addr_cell.get_text()
                if addr_text.strip():
                    _queue_address(addr_cell, replacements)
                    break

    return replacements
