"""Party / ValidatedCase types and the type-level completeness guard (D-14...D-19).

The legacy scraper (`montgomery_probate_odyssey_mctx_org.py:508-528`) has no
completeness check whatsoever: it writes whatever `_extract_case_detail`
produced, empty fields and all, relying on `INSERT OR IGNORE` at the DB layer
to be *accidentally* protective. Phase 2 replaces that with
`INSERT ... ON CONFLICT DO UPDATE`, which would happily overwrite a good
stored row with a blank one if a bad parse ever reached it. `ValidatedCase`
is the structural fix: `parse_case_detail` (Plan 04 Task 2) returns this type
or raises — there is no third option, and Phase 2's upsert signature accepts
only `ValidatedCase`. "Forgot to call the guard" becomes a type error at
build time, not a silent production bug that blanks good rows.

`validate()` is D-14's two *distinct* checks, run in this exact order:

    1. Structural anchor. The page must contain at least one
       `th.ssTableHeader[id^='PIr0']` role header (proven present on 5/5
       real pages by `.planning/spikes/spike_detail.py`) and at least one
       `th.ssTableHeaderLabel` cell. Absent scaffolding means the selectors
       no longer match the page shape -- parser-drift -- and raises
       `ParserDriftError` with the case_id, *regardless of what field
       values `raw` happens to hold*. This check exists because an empty
       address means either "genuinely absent" or "selector broke", and
       those look identical at the field level; only the scaffolding tells
       them apart.
    2. Field manifest. Given intact scaffolding, require >=1 party with a
       non-empty role (D-15) -- NOT a Decedent specifically: the `-P` filter
       catches guardianships and minor's-estate matters involving a living
       person, and requiring a Decedent would route legitimate cases
       (including an `Other/Unknown`-only case) to `failed`. An empty
       address, gender, DOD, or attorney on an otherwise-anchored page is
       real data, not a manifest failure -- structure present + value
       absent = true absence.

No other constructor path to a `ValidatedCase` exists in this module -- no
`from_dict`, no `.unchecked(...)`, no default-argument escape. `validate()`
is the only door in.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from bs4 import BeautifulSoup

from src.sources.odyssey import contract
from src.sources.odyssey.errors import IncompleteCaseError, ParserDriftError

# D-18: resolved by identity from the one selector contract module, not a
# re-typed local literal -- see `src/sources/odyssey/contract.py`'s
# docstring for why this module is one of exactly two runtime consumers.
_ROLE_ANCHOR_SELECTOR = contract.ROLE_ANCHOR_SELECTOR
_LABEL_ANCHOR_SELECTOR = contract.LABEL_ANCHOR_SELECTOR


@dataclass(frozen=True)
class Party:
    """One party on a case, exactly as the portal presented it.

    `role` is stored verbatim -- `Other/Unknown` included -- and is never
    normalized or mapped to a fixed column (D-19). The legacy's fixed
    applicant/decedent dict slots (`:518-528`) are the data-loss bug this
    replaces: a third party matched neither branch and was dropped silently.
    The role-to-CRM-column pivot is the materialized view's job in Phase 2
    (DATA-06), not this module's.

    `address` encodes D-16's three-valued state explicitly:

    - `address is None` and `is_confidential is False` -- genuinely absent.
      MCAD enrichment (Plan 05 / TRAN-15) targets these via
      `get_cases_needing_mcad()`.
    - `is_confidential is True` (`address == "** Confidential Address **"`)
      -- the court withheld it deliberately (legacy `:624`). MCAD skips
      these on purpose -- enriching around a deliberate redaction is wasted
      calls and questionable. Phase 2's CSV exporter (DATA-08) must render
      this state back to the literal `** Confidential Address **` string for
      byte-parity with the legacy exporter.
    - a non-`None` address with `is_confidential is False` -- present.

    The case is complete in all three states.
    """

    role: str
    name: str
    address: str | None
    is_confidential: bool = False
    gender: str | None = None
    dod: str | None = None
    attorney: str | None = None
    attorney_phone: str | None = None


@dataclass(frozen=True)
class ValidatedCase:
    """The only representable shape of a validated case.

    This type IS the completeness mechanism: `parse_case_detail` (Plan 04
    Task 2) returns a `ValidatedCase` or raises -- there is no third path --
    and Phase 2's upsert (DATA-04) accepts only this type, making DATA-05's
    guard structurally unskippable. The rejected alternative was a
    `validate()` call left at the pipeline boundary as a convention: a
    future call site could skip it, leaving exactly the window
    ROADMAP § Risk Notes warns against ("the completeness guard must never
    lag the upsert").

    `parties` holds every role the portal reported, in document order,
    including `Other/Unknown` -- no role->column mapping exists anywhere in
    this module.
    """

    case_number: str
    case_id: str
    filing_date: str
    case_type: str
    case_status: str
    parties: list[Party] = field(default_factory=list)


def validate(raw_html: str, raw: dict) -> ValidatedCase:
    """Run D-14's two checks in order and return a `ValidatedCase`, or raise.

    `raw` carries the pre-parsed fields (`case_number`, `case_id`,
    `filing_date`, `case_type`, `case_status`, `parties`) that the caller
    (the bs4 parser) scraped from `raw_html`. `raw_html` is re-inspected
    here, independently, for the structural anchors -- the guard does not
    trust the caller's claim that parsing succeeded.
    """
    case_id = raw.get("case_id")
    soup = BeautifulSoup(raw_html, "lxml")
    role_anchors = soup.select(_ROLE_ANCHOR_SELECTOR)
    label_anchors = soup.select(_LABEL_ANCHOR_SELECTOR)
    if not role_anchors or not label_anchors:
        raise ParserDriftError(
            "structural anchors absent "
            f"({_ROLE_ANCHOR_SELECTOR} / {_LABEL_ANCHOR_SELECTOR} not found)",
            case_id=case_id,
        )

    parties = raw.get("parties") or []
    if not any(p.role for p in parties):
        raise IncompleteCaseError("no party with a role found", case_id=case_id)

    return ValidatedCase(
        case_number=raw.get("case_number", ""),
        case_id=case_id or "",
        filing_date=raw.get("filing_date", ""),
        case_type=raw.get("case_type", ""),
        case_status=raw.get("case_status", ""),
        parties=list(parties),
    )
