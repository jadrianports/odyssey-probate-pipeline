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

_CONFIDENTIAL_MARKER = "** Confidential Address **"


def anonymize_html(html: str) -> str:
    """Return `html` with every person-identifying value replaced by a deterministic
    synthetic value of the same shape, and every other byte untouched.

    Scrubs (D-20): party names, street addresses, attorney names/phones, dates of
    death, dates of birth. Leaves untouched: case numbers, CaseIDs, filing dates, case
    types, case statuses, an empty/whitespace-only value (a true absence is real data
    under D-16's three-valued model, not something to synthesize a fake value for), and
    the literal `** Confidential Address **` court-redaction marker.
    """
    replacements = _collect_replacements(html)
    out = html
    for find, replace in replacements:
        if find:
            out = out.replace(find, replace)
    return out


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
    fake_given = pools.pick(pools.GIVEN_NAMES, given_token)
    fake_middles = [pools.pick(pools.MIDDLE_NAMES, t) for t in middle_tokens]
    fake_surname = _pick_surname_matching_shape(surname_text)
    return " ".join([fake_given, *fake_middles, fake_surname])


def _fake_given_and_middle_tokens(tokens: list[str]) -> list[str]:
    if not tokens:
        return []
    fake = [pools.pick(pools.GIVEN_NAMES, tokens[0])]
    for token in tokens[1:]:
        fake.append(pools.pick(pools.MIDDLE_NAMES, token))
    return fake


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


def _fake_address_for(real_address: str) -> str:
    """Deterministic synthetic street address, same rough shape as the legacy
    single-line comma-joined address string."""
    street = pools.pick(pools.STREETS, real_address)
    city = pools.pick(pools.CITIES, real_address + "|city")
    state = pools.pick(pools.STATES, real_address + "|state")
    zip_code = pools.pick(pools.ZIPS, real_address + "|zip")
    return f"{street}, {city}, {state} {zip_code}"


def _queue_name(text: str, replacements: list[tuple[str, str]]) -> None:
    stripped = text.strip()
    if not stripped:
        return
    replacements.append((stripped, fake_name_for(stripped)))


def _queue_address(text: str, replacements: list[tuple[str, str]]) -> None:
    stripped = text.strip()
    if not stripped or _CONFIDENTIAL_MARKER in stripped:
        # Empty/whitespace-only: a true absence is real data (D-16), leave untouched.
        # Confidential marker: a court redaction, not PII -- the parser's confidential
        # branch must still fire against the anonymized fixture.
        return
    replacements.append((stripped, _fake_address_for(stripped)))


def _queue_dates(text: str, replacements: list[tuple[str, str]]) -> None:
    for match in _DATE_LABEL_RE.finditer(text):
        real_date = match.group(1)
        replacements.append((real_date, fake_date_for(real_date)))


def _queue_attorney(text: str, replacements: list[tuple[str, str]]) -> None:
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if lines:
        atty_name = lines[0]
        if atty_name and not _DATE_LABEL_RE.search(atty_name):
            replacements.append((atty_name, _fake_primary_name(atty_name)))
    phone_match = _PHONE_RE.search(text)
    if phone_match:
        real_phone = phone_match.group(0)
        replacements.append((real_phone, pools.pick(pools.PHONES, real_phone)))


def _collect_replacements(html: str) -> list[tuple[str, str]]:
    """Locate every PII value via bs4, WITHOUT ever writing through the soup.

    Returns `(exact_original_text, replacement_text)` pairs to be applied to the
    original `html` string by the caller -- this function only reads.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    replacements: list[tuple[str, str]] = []

    for role_header in soup.select(_ROLE_SELECTOR):
        role_id = role_header.get("id") or ""
        name_id = role_id.replace("PIr0", "PIr1")
        name_header = soup.find(id=name_id)
        if name_header is not None:
            _queue_name(name_header.get_text(), replacements)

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
                _queue_attorney(cell_text, replacements)

        next_row = parent_row.find_next_sibling("tr")
        if next_row is not None:
            for addr_cell in next_row.find_all("td"):
                addr_text = addr_cell.get_text()
                if addr_text.strip():
                    _queue_address(addr_text, replacements)
                    break

    return replacements
