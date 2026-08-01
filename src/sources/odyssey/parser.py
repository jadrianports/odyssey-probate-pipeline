"""Shared, engine-agnostic BeautifulSoup parser for Odyssey CaseDetail pages.

This is D-24's other half: `parse_case_detail(html: str, case_info: dict) ->
ValidatedCase` takes plain HTML and imports **neither** `httpx_source` nor
`playwright_source`. Parsing is therefore byte-identical code on both sides
of the benchmark, so any measured difference between engines is genuinely
transport, not a parser artifact. The rejected alternative -- each engine
returning its own parsed `Case` object -- would mean two parsers that drift,
and a parser difference would then masquerade as an engine difference.

Every soup is constructed with the `lxml` backend, never the pure-Python
stdlib backend (CLAUDE.md's "What NOT to Use": measurably slower, and not
the production backend the spikes predate the decision to use).

Ported from `montgomery_probate_odyssey_mctx_org.py:508-753`
(`_extract_case_detail` / `_extract_parties` / `_parse_name` /
`_extract_parties_fallback`). The selectors themselves are proven intact
over httpx-fetched HTML on 5/5 pages by `.planning/spikes/spike_detail.py` --
this port is mechanical, not a rewrite.

D-19 change from the legacy: instead of assigning into fixed
`applicant_*`/`decedent_*` dict slots (`:518-528`, the data-loss bug -- a
third party matches neither branch and is dropped silently), every role
header found is appended to an ordered `parties: list[Party]`, roles stored
exactly as the portal says them (`Other/Unknown` included). No
role-to-column mapping exists anywhere in this module.

D-18 change from the legacy: the fallback parser (`:700-752`) survives --
deleting it would lose real cases the primary genuinely cannot parse -- but
it is no longer silent. Every fallback invocation emits a structured WARN
carrying the CaseID and increments `metrics.fallback_hits`. The primary
parser's ID-pairing is strict: a role header (`th.ssTableHeader[id^='PIr0']`)
whose paired name header (`id="PIr1X"`) cannot be found contributes no party
from the primary pass, so a page shape where the `PIr0X`/`PIr1X` id
convention has broken down (but the role/name headers are still present as
plain `th.ssTableHeader` text, matching the legacy fallback's broader scan)
is exactly what the fallback recovers -- both the structural anchor
(`id^='PIr0'` is still present on at least one role header) and the field
manifest can then be satisfied by the fallback's recovered parties. A page
missing the `PIr0` id convention *entirely* has no structural anchor at all
and raises `ParserDriftError` regardless of what the fallback recovers --
D-14's "regardless of field values" is honored even when the fallback finds
data, because "the sin was never the fallback, it was that it covered for
the primary silently" (D-18): the fallback's job is to recover and report,
not to launder a genuinely drifted page into a validated case.
"""

from __future__ import annotations

import dataclasses
import re

from bs4 import BeautifulSoup
from bs4.element import Tag

from src.common.logging import get_logger, log_failure
from src.sources.odyssey import contract, metrics
from src.sources.odyssey.errors import IncompleteCaseError, ParserDriftError
from src.validation.completeness import Party, ValidatedCase, validate

logger = get_logger(__name__)

_ALSO_KNOWN_AS_RE = re.compile(r"\s+[Aa]lso\s+[Kk]nown\s+[Aa]s\b.*")
_DOD_RE = re.compile(r"DOD:\s*(\d{2}/\d{2}/\d{4})")
_PHONE_RE = re.compile(r"(\d{3}[-.]?\d{3}[-.]?\d{4})")
_ATTORNEY_SIGNAL_RE = re.compile(r"\d{3}.*\d{4}|Retained|Attorney")
_KNOWN_ROLE_LABELS = ("Applicant", "Petitioner", "Decedent", "Deceased")


def _parse_name(full_name: str) -> tuple[str, str]:
    """Split a full name into (first, last). Ported verbatim from `:679-698`.

    Handles both the court's `LAST, FIRST MIDDLE` comma-reversed format and
    standard `FIRST LAST`, and strips an `Also Known As ...` suffix
    case-insensitively. This function's input/output shape is the contract
    the anonymizer's shape-preservation (FIX-02, Plan 03) is written
    against -- do not change its behavior.
    """
    if not full_name:
        return "", ""
    name = full_name.strip()
    name = _ALSO_KNOWN_AS_RE.sub("", name).strip()
    if "," in name:
        parts = name.split(",", 1)
        last = parts[0].strip()
        first = parts[1].strip() if len(parts) > 1 else ""
        return first, last
    parts = name.split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def _clean_address_text(text: str) -> str:
    """Collapse whitespace the way the legacy address cleaner does (`:621-622`)."""
    cleaned = re.sub(r"\s+", " ", text.replace("\n", ", ")).strip()
    return cleaned.strip(", ")


def _extract_case_metadata(soup: BeautifulSoup) -> dict[str, str]:
    """Re-express `:538-561` (Playwright locators) as bs4 `.select()`.

    Walks `th.ssTableHeaderLabel` cells and reads the next `<td>` sibling,
    preferring a nested `<b>`'s text when present.
    """
    filing_date = ""
    case_type = ""
    # D-18: resolved by identity from the shared contract module.
    for label_cell in soup.select(contract.LABEL_ANCHOR_SELECTOR):
        label_text = label_cell.get_text(strip=True)
        next_td = label_cell.find_next_sibling("td")
        if next_td is None:
            continue
        bold = next_td.find("b")
        value_text = bold.get_text(strip=True) if bold is not None else next_td.get_text(strip=True)
        if "Date Filed" in label_text and not filing_date:
            filing_date = value_text
        elif "Case Type" in label_text and not case_type:
            case_type = value_text
    return {"filing_date": filing_date, "case_type": case_type}


def _extract_address(anchor: Tag) -> tuple[str | None, bool]:
    """Return `(address, is_confidential)` from the row after `anchor`'s parent `<tr>`.

    Ported from `:609-628`: the address lives in the sibling `<tr>`
    following the party's role/name row. `\\xa0` is replaced with a space
    before stripping (`:618`); the first non-empty cell in document order
    wins and the rest are ignored (`:619-623`); a cell containing
    `Confidential` branches to the D-16 confidential literal (`:624-626`).
    An address row/cell that is entirely absent or empty yields
    `(None, False)` -- genuinely absent, not an error.
    """
    parent_row = anchor.find_parent("tr")
    if parent_row is None:
        return None, False
    next_row = parent_row.find_next_sibling("tr")
    if next_row is None:
        return None, False
    for cell in next_row.find_all("td"):
        cell_text = cell.get_text("\n").replace("\xa0", " ").strip()
        if not cell_text:
            continue
        if "Confidential" in cell_text:
            return "** Confidential Address **", True
        return _clean_address_text(cell_text), False
    return None, False


def _extract_gender_dod_attorney(
    anchor: Tag,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return `(gender, dod, attorney, attorney_phone)` from `anchor`'s row (`:595-652`)."""
    parent_row = anchor.find_parent("tr")
    gender: str | None = None
    dod: str | None = None
    attorney: str | None = None
    attorney_phone: str | None = None
    if parent_row is None:
        return gender, dod, attorney, attorney_phone

    gender_dod_text = ""
    attorney_cell: Tag | None = None
    for cell in parent_row.find_all("td"):
        cell_text = cell.get_text(" ", strip=True)
        if not cell_text:
            continue
        if "Male" in cell_text or "Female" in cell_text or "DOD:" in cell_text or "DOB:" in cell_text:
            gender_dod_text = cell_text
        elif _ATTORNEY_SIGNAL_RE.search(cell_text):
            attorney_cell = cell

    if gender_dod_text:
        if "Male" in gender_dod_text:
            gender = "Male"
        elif "Female" in gender_dod_text:
            gender = "Female"
        dod_match = _DOD_RE.search(gender_dod_text)
        if dod_match:
            dod = dod_match.group(1)

    if attorney_cell is not None:
        attorney_text = attorney_cell.get_text("\n", strip=True)
        lines = [line for line in attorney_text.split("\n") if line]
        if lines:
            attorney = lines[0]
        phone_match = _PHONE_RE.search(attorney_text.replace("\n", " "))
        if phone_match:
            attorney_phone = phone_match.group(1)

    return gender, dod, attorney, attorney_phone


def _build_party(role_text: str, name_text: str, anchor: Tag) -> Party:
    first_name, last_name = _parse_name(name_text)
    name = f"{first_name} {last_name}".strip() or name_text.strip()
    gender, dod, attorney, attorney_phone = _extract_gender_dod_attorney(anchor)
    address, is_confidential = _extract_address(anchor)
    return Party(
        role=role_text,
        name=name,
        address=address,
        is_confidential=is_confidential,
        gender=gender,
        dod=dod,
        attorney=attorney,
        attorney_phone=attorney_phone,
    )


def _extract_parties(soup: BeautifulSoup) -> list[Party]:
    """Primary parser: pair each role header to its name header by the strict
    `PIr0X` -> `PIr1X` id convention (`:571-673`, restructured per D-19).

    Every role header found is a candidate party -- there are no
    applicant/decedent-only branches, and `Other/Unknown` is captured like
    any other role. A role header whose paired name id cannot be resolved
    contributes no party from this pass (see the module docstring's D-18
    fallback discussion) -- this is a *positional pairing* failure, distinct
    from "the name header exists but its text is empty" (which does produce
    a party with `name=""`, matching the legacy's own handling at `:587`).
    """
    parties: list[Party] = []
    # D-18: resolved by identity from the shared contract module.
    for role_header in soup.select(contract.ROLE_ANCHOR_SELECTOR):
        role_id = role_header.get("id") or ""
        role_text = role_header.get_text(strip=True)
        name_id = role_id.replace("PIr0", "PIr1", 1)
        name_header = soup.select_one(f"th#{name_id}") if name_id and name_id != role_id else None
        if name_header is None:
            continue
        name_text = name_header.get_text(" ", strip=True)
        parties.append(_build_party(role_text, name_text, role_header))
    return parties


def _extract_parties_fallback(soup: BeautifulSoup) -> list[Party]:
    """Loud fallback: scan every `th.ssTableHeader` regardless of id, matching
    role labels by text (`:700-743`). Recovers cases whose `PIr0X`/`PIr1X`
    id-pairing has broken down but whose headers are still present as plain
    text, at the cost of losing gender/DOD/attorney cell disambiguation for
    the name header itself (only role headers carry those cells in the
    primary's row-relative lookups, so this pass reuses the same
    `_extract_address` off whichever header the name text was found on).
    """
    parties: list[Party] = []
    current_role = ""
    # Deliberately NOT the contract's `ROLE_ANCHOR_SELECTOR`: this fallback
    # exists to recover pages where the strict `id^='PIr0'` convention has
    # already broken, so it scans every `th.ssTableHeader` regardless of id.
    for header in soup.select("th.ssTableHeader"):
        text = header.get_text(strip=True)
        if text in _KNOWN_ROLE_LABELS:
            current_role = text
            continue
        if current_role and text and text != "Attorneys":
            parties.append(_build_party(current_role, text, header))
            current_role = ""

    body = soup.select_one("#divPartyInformation, #PartyInformation")
    if body is not None:
        dod_match = _DOD_RE.search(body.get_text(" ", strip=True))
        if dod_match:
            for index, party in enumerate(parties):
                if party.role.lower() in ("decedent", "deceased") and not party.dod:
                    parties[index] = dataclasses.replace(party, dod=dod_match.group(1))
                    break

    return parties


def parse_case_detail(html: str, case_info: dict) -> ValidatedCase:
    """Parse a CaseDetail page into a `ValidatedCase`, or raise.

    Takes `html: str` and imports neither engine module (D-24) -- the
    engine's job ends at handing back HTML. Returns `validate(html, raw)`
    (`src/validation/completeness.py`) -- there is no other return path.
    """
    case_id = case_info.get("case_id")
    soup = BeautifulSoup(html, "lxml")

    metadata = _extract_case_metadata(soup)
    parties = _extract_parties(soup)

    if not parties:
        log_failure(
            logger,
            IncompleteCaseError(
                "primary parse found zero parties; invoking fallback", case_id=case_id
            ),
        )
        metrics.increment("fallback_hits")
        parties = _extract_parties_fallback(soup)

    raw = {
        "case_number": case_info.get("case_number", ""),
        "case_id": case_id,
        "filing_date": metadata["filing_date"] or case_info.get("filing_date", ""),
        "case_type": metadata["case_type"] or case_info.get("case_type", ""),
        "case_status": case_info.get("case_status", ""),
        "parties": parties,
    }

    try:
        return validate(html, raw)
    except (ParserDriftError, IncompleteCaseError) as exc:
        log_failure(logger, exc)
        metrics.increment("parse_failures")
        raise
