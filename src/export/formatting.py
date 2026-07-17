"""Verbatim-ported legacy CSV formatting, plus the name-split bridge the
normalized schema requires (D-07, DATA-08).

`split_address`/`proper_case` are ported VERBATIM from
`montgomery_probate_odyssey_mctx_org.py:1130-1173` (`_split_address` /
`_proper_case`) -- same regexes, same fixup order, same
`case_number`/`filing_date`/`decedent_dod`/`date_pulled` pass-through list.
The DATA-08 golden was captured from this exact legacy code (D-02), so
byte-parity depends on reproducing it exactly -- do NOT "clean up" the
regexes or reorder the fixups.

`split_full_name` has no legacy equivalent to port. Legacy's own
`_export_csv` reads ALREADY-SPLIT `decedent_first_name`/`decedent_last_name`
columns from its own flat SQLite schema, populated at scrape time by
`_parse_name` (`montgomery_probate_odyssey_mctx_org.py:679-698`). Phase 2's
normalized `parties` table instead stores a single joined `name` column
(`src/sources/odyssey/parser.py:196-197`: `name = f"{first_name}
{last_name}".strip()`) -- by design, no role-to-column mapping (and by
extension no first/last split) lives in the storage layer (D-19). The CSV's
"First Name"/"Last Name" columns still need to exist, so this module
reverses that join at export time: the LAST whitespace-delimited token is
treated as the surname, everything before it as the given name(s) -- the
exact inverse of how `_parse_name`'s court-format ("LAST, FIRST MIDDLE")
branch built the joined string in the first place. Every decedent/applicant
name in the happy-path fixture set follows that court-format convention
(single-word surname), so this recovers the golden's exact split; see
02-07-SUMMARY.md for the known limitation (a genuine multi-word surname
would mis-split, since the joined string alone cannot disambiguate it).
"""

from __future__ import annotations

import re


def split_address(address: str | None) -> tuple[str, str, str, str]:
    """Split 'STREET, CITY, ST ZIP' into (street, city, state, zip).

    Verbatim port of `_split_address`
    (montgomery_probate_odyssey_mctx_org.py:1130-1148). Do not modify the
    regexes or fallback order -- the golden depends on exact reproduction.
    """
    if not address or not isinstance(address, str):
        return "", "", "", ""
    addr = address.replace("\xa0", " ").strip()
    # Strip trailing metadata: SID, Other Agency Numbers, etc.
    addr = re.sub(r",?\s*SID:\s*\S+.*$", "", addr).strip().strip(",").strip()
    addr = re.sub(r",?\s*Other Agency Numbers.*$", "", addr, flags=re.I).strip().strip(",").strip()
    # Match "STREET, CITY, ST 77XXX" (allow trailing junk after zip)
    m = re.search(r"^(.*),\s*([^,]+),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)", addr)
    if m:
        return m.group(1).strip().strip(","), m.group(2).strip(), m.group(3).strip(), m.group(4).strip()
    # Match without zip
    m = re.search(r"^(.*),\s*([^,]+),\s*([A-Z]{2})\s*$", addr)
    if m:
        return m.group(1).strip().strip(","), m.group(2).strip(), m.group(3).strip(), ""
    # Fallback: whole thing as street
    return addr, "", "", ""


def proper_case(val: str | None, field_name: str) -> str | None:
    """Normalize text to Title Case for CSV export.

    Verbatim port of `_proper_case`
    (montgomery_probate_odyssey_mctx_org.py:1150-1173). Do not modify the
    fixup order or the pass-through field list -- the golden depends on
    exact reproduction.
    """
    if not val or not isinstance(val, str):
        return val
    val = val.strip()
    if not val:
        return val
    if field_name in ("case_number", "filing_date", "decedent_dod", "date_pulled"):
        return val
    result = val.title()
    result = re.sub(r"\bMc(\w)", lambda m: "Mc" + m.group(1).upper(), result)
    result = re.sub(r"'S\b", "'s", result)
    result = re.sub(r"(\d)(St|Nd|Rd|Th)\b", lambda m: m.group(1) + m.group(2).lower(), result)
    result = re.sub(r"\bLlc\b", "LLC", result)
    result = re.sub(r"\bLlp\b", "LLP", result)
    result = re.sub(r"\bInc\b", "Inc.", result)
    result = re.sub(r"\bTx\b", "TX", result)
    result = re.sub(r"\bCa\b", "CA", result)
    result = re.sub(r"\bFl\b", "FL", result)
    result = re.sub(r"\bNy\b", "NY", result)
    result = re.sub(r"\bHoa\b", "HOA", result)
    result = re.sub(r"\bP\.?o\.?\b", "P.O.", result, flags=re.IGNORECASE)
    return result


def split_full_name(full_name: str | None) -> tuple[str, str]:
    """Recover `(first_name, last_name)` from `crm_export`'s joined `*_name`.

    See module docstring for why this exists and why the last
    whitespace-delimited token is treated as the surname. `full_name` is
    expected in "FIRST [MIDDLE ...] LAST" order -- the join order
    `src/sources/odyssey/parser.py::_build_party` uses.
    """
    if not full_name:
        return "", ""
    parts = full_name.strip().split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return " ".join(parts[:-1]), parts[-1]
