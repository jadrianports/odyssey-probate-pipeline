"""MCAD property/mailing address enrichment (TRAN-15), ported `requests` -> `httpx`.

Ports the legacy's proven MCAD helpers (`montgomery_probate_odyssey_mctx_org.py:755-825`,
`:840-941`) preserving their behavior exactly -- TRAN-15 says "existing
behavior preserved", and the name-pattern search plus best-match ranking are
proven against the live third-party API. `name_to_patterns`, `normalize_name`,
`score_name`, `search`'s three loop exits, the pid dedupe (highest `pYear`
wins), and the `rank` tuple are all pinned against the legacy's exact outputs
in `tests/test_mcad_enricher.py` -- that is what makes "existing behavior
preserved" checkable rather than merely asserted.

Two changes from the legacy, both required:

1. **Token access.** The legacy fetches a token inline (`:770`) and refreshes
   it in the loop (`:784-790`), tracking its own last-refresh timestamp
   variable. This module tracks no such state: every lookup asks
   `McadTokenAccessor.get_token()` for a token, and all refresh timing lives
   in `src/sources/mcad/token.py` (Task 1) so it happens exactly once
   regardless of worker count (TRAN-16).

2. **Confidential skip (D-16).** `needs_enrichment()` is new -- the legacy
   has no such check in the MCAD phase at all; case selection happened at the
   DB layer (`get_cases_needing_mcad()`, Phase 2's concern). A party whose
   address the court withheld deliberately (`is_confidential=True`) is never
   sent to MCAD: enriching around a deliberate redaction is wasted calls and
   questionable. Phase 2's query must apply the same exclusion.

Every outbound request -- both to the token endpoint (inside the accessor)
and to the property-search endpoint (here) -- passes through
`RateLimiter.acquire("mcad")`, drawing on a bucket keyed independently of
`"odyssey"` (QUEUE-06's separation requirement; MCAD is a different operator
with a different tolerance than the county portal).
"""

from __future__ import annotations

import re
from typing import Protocol, runtime_checkable

import httpx

from src.common.logging import get_logger
from src.sources.mcad.token import MCAD_API_BASE, McadTokenAccessor
from src.sources.odyssey.errors import OdysseyError
from src.throttle.interface import RateLimiter

_logger = get_logger(__name__)


class McadRequestError(OdysseyError):
    """Raised when an MCAD property-search request fails at the transport/HTTP-status level.

    Subclasses `OdysseyError` (never a bare `Exception`) -- see
    `src/sources/mcad/token.py`'s `McadTokenError` docstring for why this
    type lives here rather than in `src/sources/odyssey/errors.py`.
    """

    error_code = "mcad-request-error"


class McadResponseError(OdysseyError):
    """Raised when an MCAD property-search response body is malformed (missing/invalid keys)."""

    error_code = "mcad-response-error"


@runtime_checkable
class PartyLike(Protocol):
    """The minimal structural shape `needs_enrichment` requires of a party.

    Plan 04 (`src/validation/completeness.py`, same wave, independent of this
    plan) defines the real `Party` dataclass with this exact shape
    (`address: str | None`, `is_confidential: bool`, plus other fields this
    function does not need). Depending on a `Protocol` here rather than
    importing `Party` directly means this module has no import-time
    dependency on a file outside its own declared scope (`src/sources/mcad/`)
    -- both plans run in parallel in the same wave and neither depends on the
    other's file landing first. Any object with these two attributes
    (including the real `Party` once merged, and the lightweight stub used in
    this module's own tests) satisfies this Protocol structurally.
    """

    address: str | None
    is_confidential: bool


def needs_enrichment(party: PartyLike) -> bool:
    """True only when the party's address is genuinely absent (D-16).

    False for a confidential address -- the court withheld it deliberately,
    so enriching around it is wasted MCAD calls and questionable. False when
    an address is already present. True only for the remaining case: address
    is `None` and the party is not confidential.
    """
    if party.is_confidential:
        return False
    return party.address is None


def name_to_patterns(full_name: str) -> list[str]:
    """'Michael James Bowen' -> ['BOWEN, MICHAEL JAMES', 'BOWEN, MICHAEL J', 'BOWEN, MICHAEL'].

    Ported verbatim from `:840-854`. Ordering is load-bearing: `lookup`
    breaks at the first pattern that returns any record, so most-specific
    pattern first is what makes the eventual match precise.
    """
    parts = full_name.strip().split()
    if len(parts) < 2:
        return [full_name.upper()]
    last = parts[-1].upper()
    first = parts[0].upper()
    middles = parts[1:-1]
    patterns = []
    if middles:
        patterns.append(f"{last}, {first} {' '.join(p.upper() for p in middles)}")
        patterns.append(f"{last}, {first} {' '.join(p[0].upper() for p in middles)}")
    patterns.append(f"{last}, {first}")
    return patterns


def normalize_name(name: str) -> str:
    """Strip trailing `& ...` / `ET AL|UX|VIR ...` / `ESTATE OF ...` and commas.

    Ported verbatim from `:856-862`, including all three strip regexes.
    """
    s = name.upper().strip()
    s = re.sub(r"\s*&\s*.*", "", s)
    s = re.sub(r"\s+ET\s+(AL|UX|VIR)\b.*", "", s)
    s = re.sub(r"\s+ESTATE\s+OF\b.*", "", s, flags=re.IGNORECASE)
    return s.replace(",", "").strip()


def score_name(target_tokens: set, result_name: str) -> tuple:
    """`(exact_matches, -extra_tokens)` -- ported verbatim from `:864-869`."""
    result_tokens = set(normalize_name(result_name).split())
    exact = len(target_tokens & result_tokens)
    extra = len(result_tokens - target_tokens)
    return (exact, -extra)


class McadEnricher:
    """Property/mailing address lookup against MCAD, authorizing via a shared
    `McadTokenAccessor` and throttling every request on the `"mcad"` bucket.
    """

    def __init__(
        self,
        client: httpx.Client,
        accessor: McadTokenAccessor,
        throttle: RateLimiter,
    ) -> None:
        self._client = client
        self._accessor = accessor
        self._throttle = throttle

    def search(
        self,
        token: str,
        pattern: str,
        page_size: int = 100,
        case_number: str | None = None,
    ) -> list[dict]:
        """Paginate `/public/property/search` for `pattern`, ported from `:871-896`.

        Three loop exits, kept exactly as the legacy: an empty response body,
        an empty batch, or the accumulated result count reaching
        `totalProperty.propertyCount`.
        """
        results: list[dict] = []
        page = 1
        while True:
            self._throttle.acquire("mcad")
            try:
                resp = self._client.post(
                    f"{MCAD_API_BASE}/public/property/search",
                    params={"page": page, "pageSize": page_size},
                    json={
                        "pYear": {"operator": "all", "value": "all"},
                        "name": {"operator": "begins", "value": pattern},
                    },
                    headers={"authorization": token, "content-type": "application/json"},
                    timeout=15,
                )
                resp.raise_for_status()
            except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                raise McadRequestError(
                    f"MCAD search request failed: {exc}", case_id=case_number
                ) from exc

            if not resp.text.strip():
                break

            try:
                data = resp.json()
                batch = data.get("results", [])
                total = data.get("totalProperty", {}).get("propertyCount", 0)
            except (KeyError, ValueError, TypeError) as exc:
                raise McadResponseError(
                    f"MCAD search response malformed: {exc}", case_id=case_number
                ) from exc

            results.extend(batch)
            if not batch or len(results) >= total:
                break
            page += 1
        return results

    def lookup(self, full_name: str, case_number: str | None = None) -> dict | None:
        """Best-match property/mailing address for `full_name`, ported from `:898-941`.

        Tries patterns most-specific first, breaking at the first pattern
        that yields any record. Dedupes by `pid`, keeping the highest
        `pYear` seen for that pid. Ranks by
        `(is_residential, has_address, exact_matches, -extras, year)` and
        returns the highest-ranked record projected into the legacy's
        twelve-key dict shape, or `None` if no pattern yielded a record.
        """
        patterns = name_to_patterns(full_name)
        target_tokens = set(normalize_name(full_name).split())

        all_records_by_pid: dict = {}
        for pattern in patterns:
            token = self._accessor.get_token()
            results = self.search(token, pattern, case_number=case_number)
            for r in results:
                pid = r.get("pid")
                if pid is None:
                    continue
                year = int(r.get("pYear") or 0)
                if pid not in all_records_by_pid or year > int(
                    all_records_by_pid[pid].get("pYear") or 0
                ):
                    all_records_by_pid[pid] = r
            if all_records_by_pid:
                break  # stop at the most specific pattern that returns results

        if not all_records_by_pid:
            _logger.info("mcad lookup outcome: case_number=%s found=False", case_number)
            return None

        def rank(record: dict) -> tuple:
            s = score_name(target_tokens, record.get("name", ""))
            is_res = record.get("propType", "").upper() == "R"
            has_address = bool(record.get("fullSitus") or record.get("streetPrimary"))
            year = int(record.get("pYear") or 0)
            return (is_res, has_address, s[0], s[1], year)

        best = max(all_records_by_pid.values(), key=rank)

        _logger.info("mcad lookup outcome: case_number=%s found=True", case_number)

        return {
            "pid": best.get("pid"),
            "year": best.get("pYear"),
            "owner": best.get("name", ""),
            "property_address": best.get("fullSitus", ""),
            "prop_street": best.get("streetPrimary", ""),
            "prop_city": best.get("city", ""),
            "prop_state": best.get("state", ""),
            "prop_zip": best.get("zip", ""),
            "mailing_street": best.get("addrDeliveryLine", ""),
            "mailing_city": best.get("addrCity", ""),
            "mailing_state": best.get("addrState", ""),
            "mailing_zip": best.get("addrZip", ""),
        }
