"""Tests for the MCAD enricher port (TRAN-15) and the confidential-skip guard (D-16).

The pure functions (`name_to_patterns`, `normalize_name`, `score_name`) are
asserted against the legacy's exact outputs -- that is what makes "existing
behavior preserved" (TRAN-15) checkable rather than merely claimed. `search`
and `lookup` are driven entirely through `httpx.MockTransport` -- no live
MCAD call happens in this suite.
"""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import Mock

import httpx
import pytest

from src.sources.mcad.enricher import (
    McadEnricher,
    McadRequestError,
    McadResponseError,
    name_to_patterns,
    needs_enrichment,
    normalize_name,
    score_name,
)
from src.throttle.interface import InProcessTokenBucket


# ---------------------------------------------------------------------------
# Pure functions: pinned against the legacy's exact outputs
# ---------------------------------------------------------------------------


def test_name_to_patterns_full_name_with_middle():
    assert name_to_patterns("Michael James Bowen") == [
        "BOWEN, MICHAEL JAMES",
        "BOWEN, MICHAEL J",
        "BOWEN, MICHAEL",
    ]


def test_name_to_patterns_single_token_name():
    assert name_to_patterns("Cher") == ["CHER"]


def test_name_to_patterns_two_part_name_no_middle():
    assert name_to_patterns("John Smith") == ["SMITH, JOHN"]


def test_normalize_name_strips_ampersand_clause():
    assert normalize_name("SMITH & JONES") == "SMITH"


def test_normalize_name_strips_et_al():
    assert normalize_name("SMITH ET AL") == "SMITH"


def test_normalize_name_estate_of_prefix_is_not_stripped():
    # The legacy regex requires LEADING whitespace before "ESTATE OF" -- a
    # name where "ESTATE OF" is the very first token has no such leading
    # whitespace anywhere in the string, so the regex does not match and the
    # name passes through unchanged. This is the legacy's actual behavior,
    # not a simplification -- pinned here so a "fix" doesn't silently change it.
    assert normalize_name("Estate of SMITH") == "ESTATE OF SMITH"


def test_normalize_name_estate_of_suffix_is_stripped():
    assert normalize_name("SMITH ESTATE OF JOHN") == "SMITH"


def test_normalize_name_removes_commas():
    assert normalize_name("SMITH, JOHN") == "SMITH JOHN"


def test_score_name_exact_and_extra_counts():
    target = {"MICHAEL", "BOWEN"}
    assert score_name(target, "BOWEN, MICHAEL JAMES") == (2, -1)
    assert score_name(target, "BOWEN, MICHAEL") == (2, 0)
    assert score_name(target, "SMITH, JOHN") == (0, -2)


# ---------------------------------------------------------------------------
# needs_enrichment (D-16)
# ---------------------------------------------------------------------------


@dataclass
class StubParty:
    """Minimal stand-in for Plan 04's `Party` -- satisfies `PartyLike` structurally."""

    address: str | None
    is_confidential: bool = False


def test_needs_enrichment_false_for_confidential():
    assert needs_enrichment(StubParty(address=None, is_confidential=True)) is False


def test_needs_enrichment_false_when_address_present():
    assert needs_enrichment(StubParty(address="1 Main St", is_confidential=False)) is False


def test_needs_enrichment_true_when_genuinely_absent():
    assert needs_enrichment(StubParty(address=None, is_confidential=False)) is True


# ---------------------------------------------------------------------------
# search: the three pagination exits
# ---------------------------------------------------------------------------


def _throttle() -> InProcessTokenBucket:
    return InProcessTokenBucket(rate_per_sec=1000.0, burst=1000)


def _enricher(handler) -> McadEnricher:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    accessor = Mock()
    accessor.get_token.return_value = "test-token"
    return McadEnricher(client=client, accessor=accessor, throttle=_throttle())


def test_search_stops_on_empty_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="")

    enricher = _enricher(handler)
    results = enricher.search("test-token", "SMITH, JOHN")
    assert results == []


def test_search_stops_on_empty_batch():
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        if page == 1:
            return httpx.Response(
                200,
                json={
                    "results": [{"pid": "1", "pYear": "2020"}],
                    "totalProperty": {"propertyCount": 5},
                },
            )
        return httpx.Response(200, json={"results": [], "totalProperty": {"propertyCount": 5}})

    enricher = _enricher(handler)
    results = enricher.search("test-token", "SMITH, JOHN")
    assert len(results) == 1


def test_search_stops_when_accumulated_reaches_total():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [{"pid": "1", "pYear": "2020"}, {"pid": "2", "pYear": "2021"}],
                "totalProperty": {"propertyCount": 2},
            },
        )

    calls: list[str] = []

    def counting_handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return handler(request)

    enricher = _enricher(counting_handler)
    results = enricher.search("test-token", "SMITH, JOHN")
    assert len(results) == 2
    assert len(calls) == 1  # stopped after page 1, never fetched page 2


def test_search_paginates_across_multiple_pages():
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        if page == 1:
            return httpx.Response(
                200,
                json={
                    "results": [{"pid": "1", "pYear": "2020"}],
                    "totalProperty": {"propertyCount": 2},
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [{"pid": "2", "pYear": "2021"}],
                "totalProperty": {"propertyCount": 2},
            },
        )

    enricher = _enricher(handler)
    results = enricher.search("test-token", "SMITH, JOHN")
    assert len(results) == 2


def test_search_sends_expected_request_shape():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"results": [], "totalProperty": {"propertyCount": 0}})

    enricher = _enricher(handler)
    enricher.search("test-token", "SMITH, JOHN")

    assert len(captured) == 1
    req = captured[0]
    assert req.method == "POST"
    assert str(req.url).startswith("https://prod-container.trueprodigyapi.com/public/property/search")
    assert req.headers["authorization"] == "test-token"
    assert req.headers["content-type"] == "application/json"


def test_search_raises_typed_error_on_http_status_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    enricher = _enricher(handler)
    with pytest.raises(McadRequestError):
        enricher.search("test-token", "SMITH, JOHN")


def test_search_raises_typed_error_on_malformed_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json{{{")

    enricher = _enricher(handler)
    with pytest.raises(McadResponseError):
        enricher.search("test-token", "SMITH, JOHN")


# ---------------------------------------------------------------------------
# lookup: pattern-loop break, pid dedupe, ranking, twelve-key shape
# ---------------------------------------------------------------------------


def test_lookup_returns_none_when_every_pattern_yields_zero_records():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [], "totalProperty": {"propertyCount": 0}})

    enricher = _enricher(handler)
    assert enricher.lookup("Michael James Bowen") is None


def test_lookup_breaks_at_first_pattern_with_results():
    """Michael James Bowen tries 3 patterns; if the most-specific pattern
    (BOWEN, MICHAEL JAMES) returns a record, the other two must never be queried."""
    seen_patterns: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        # crude extraction of the "value" field from the JSON body for assertion
        import json as _json

        payload = _json.loads(body)
        pattern = payload["name"]["value"]
        seen_patterns.append(pattern)
        if pattern == "BOWEN, MICHAEL JAMES":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "pid": "p1",
                            "pYear": "2023",
                            "name": "BOWEN, MICHAEL JAMES",
                            "propType": "R",
                            "fullSitus": "1 Main St",
                        }
                    ],
                    "totalProperty": {"propertyCount": 1},
                },
            )
        return httpx.Response(200, json={"results": [], "totalProperty": {"propertyCount": 0}})

    enricher = _enricher(handler)
    result = enricher.lookup("Michael James Bowen")

    assert seen_patterns == ["BOWEN, MICHAEL JAMES"]  # never tried the other 2 patterns
    assert result is not None
    assert result["pid"] == "p1"


def test_lookup_dedupes_by_pid_keeping_highest_pyear():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "pid": "p1",
                        "pYear": "2019",
                        "name": "SMITH, JOHN",
                        "propType": "R",
                        "fullSitus": "old address",
                    },
                    {
                        "pid": "p1",
                        "pYear": "2023",
                        "name": "SMITH, JOHN",
                        "propType": "R",
                        "fullSitus": "new address",
                    },
                ],
                "totalProperty": {"propertyCount": 2},
            },
        )

    enricher = _enricher(handler)
    result = enricher.lookup("John Smith")

    assert result is not None
    assert result["year"] == "2023"
    assert result["property_address"] == "new address"


def test_lookup_ranks_residential_and_has_address_first():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "pid": "p-commercial",
                        "pYear": "2023",
                        "name": "SMITH, JOHN",
                        "propType": "C",
                        "fullSitus": "commercial addr",
                    },
                    {
                        "pid": "p-residential",
                        "pYear": "2020",
                        "name": "SMITH, JOHN",
                        "propType": "R",
                        "fullSitus": "residential addr",
                    },
                ],
                "totalProperty": {"propertyCount": 2},
            },
        )

    enricher = _enricher(handler)
    result = enricher.lookup("John Smith")

    assert result is not None
    assert result["pid"] == "p-residential"  # is_residential outranks a more recent commercial


def test_lookup_returns_twelve_key_dict_shape():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "pid": "p1",
                        "pYear": "2023",
                        "name": "SMITH, JOHN",
                        "propType": "R",
                        "fullSitus": "123 Main St, Conroe TX",
                        "streetPrimary": "123 Main St",
                        "city": "Conroe",
                        "state": "TX",
                        "zip": "77301",
                        "addrDeliveryLine": "PO Box 1",
                        "addrCity": "Conroe",
                        "addrState": "TX",
                        "addrZip": "77301",
                    }
                ],
                "totalProperty": {"propertyCount": 1},
            },
        )

    enricher = _enricher(handler)
    result = enricher.lookup("John Smith")

    assert result is not None
    assert set(result.keys()) == {
        "pid",
        "year",
        "owner",
        "property_address",
        "prop_street",
        "prop_city",
        "prop_state",
        "prop_zip",
        "mailing_street",
        "mailing_city",
        "mailing_state",
        "mailing_zip",
    }


# ---------------------------------------------------------------------------
# Authorization + throttling wiring
# ---------------------------------------------------------------------------


def test_lookup_calls_get_token_and_throttle_acquire_mcad():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [], "totalProperty": {"propertyCount": 0}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    accessor = Mock()
    accessor.get_token.return_value = "test-token"
    throttle = Mock()

    enricher = McadEnricher(client=client, accessor=accessor, throttle=throttle)
    enricher.lookup("John Smith")

    assert accessor.get_token.called
    throttle.acquire.assert_called_with("mcad")


def test_no_direct_token_fetch_in_this_module():
    import inspect

    from src.sources.mcad import enricher as enricher_module

    source = inspect.getsource(enricher_module)
    assert "token_obtained_at" not in source
    assert "trueprodigy/cadpublic/auth/token" not in source  # that URL belongs only to token.py
