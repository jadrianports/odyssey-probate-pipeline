"""FixtureReplayTransport unit tests (Task 1) -- D-08/D-10/D-11/D-12; TRAN-12.

TRAN-12 is what lets CI run at all (OPS-08) and what makes `docker compose up`
reach a populated dashboard on a stranger's machine with no VPN (OPS-02). D-08's
whole point is that intercepting at the httpx transport layer means everything
above it -- session establishment, the node-select POST, VIEWSTATE echo, the
search POST's exact reverse-engineered payload, case-detail parsing -- still runs
the actual `HttpxOdysseySource` code path. A form-serialization bug still fails
these tests; the fixtures are just what the real portal said.

**Why `build_full_flow_fixtures()` widens `load_happy_path_fixtures()`'s mapping
by exactly one entry.** Plan 07's live capture recorded the session-establishment
fixture's semantic key from the *final* hop of the real Login.aspx bounce
(`GET .../County/default.aspx` -- httpx's `Response.request` reflects the last
request in a followed-redirect chain, not the one originally issued; confirmed
directly against this project's own `httpx` install). `HttpxOdysseySource.new_session()`
issues its GET against `SEARCH` (`.../County/Search.aspx?ID=200`) -- a *different*
semantic key -- and `capture.py`'s sidecar schema records only `served_viewstate`,
never response headers, so the captured fixture carries no `Set-Cookie` data either.
Widening the fixture mapping with one aliased entry (same landing-page HTML, the two
session cookie names `new_session()` checks for) is fixture *wiring*, done entirely
in this test module -- `HttpxOdysseySource` issues the exact same GET in replay as
in production, and `src/replay/transport.py` does no request-shape-specific
special-casing. Nothing about Plan 07's committed fixture files is modified.

Task 2 (below the Task 1 marker) extends this file with the end-to-end,
zero-socket replay run.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Mapping
from urllib.parse import parse_qsl

import httpx
import pytest
from bs4 import BeautifulSoup

from src.replay.keys import SemanticKey, semantic_key
from src.replay.transport import FixtureReplayTransport, build_replay_client
from src.sources.odyssey.errors import ParserDriftError, UnmatchedFixtureError
from src.sources.odyssey.forms import serialize_form
from src.sources.odyssey.httpx_source import NODE, SEARCH, WARMUP_SEARCH_DATE, HttpxOdysseySource
from src.sources.odyssey.parser import parse_case_detail
from src.throttle.interface import InProcessTokenBucket
from src.validation.completeness import ValidatedCase
from tests.conftest import load_fixture, load_happy_path_fixtures

DEFAULT_DATE_FROM = "06/01/2026"
DEFAULT_DATE_TO = "06/30/2026"
# CaseID for tests/fixtures/happy_path/detail_007673af80c1.html, one of the
# primary within-cap search's pinned CaseIDs.
PRIMARY_CASE_ID = "2877182"
PRIMARY_DETAIL_FIXTURE = "detail_007673af80c1.html"


def fast_replay_throttle() -> InProcessTokenBucket:
    """A throttle with no meaningful delay.

    PROJECT.md's politeness budget (D-06/D-07) exists to protect the *real*
    portal; replay mode issues zero real requests, so there is nothing to be
    polite to. A high-capacity bucket keeps these tests well under
    VALIDATION.md's 30s max feedback latency instead of paying
    `ODYSSEY_RATE_PER_SEC`'s real sleeps for every request past the burst.
    """
    return InProcessTokenBucket(1000.0, 1000)


def build_full_flow_fixtures() -> dict[SemanticKey, httpx.Response]:
    """`load_happy_path_fixtures()`'s mapping, widened by one aliased session
    entry -- see module docstring for why the alias is necessary and safe.

    Also widened by one aliased warm-up-search entry (10-07 retry fix,
    `HttpxOdysseySource._ensure_warmed_up`): a worker session that has never
    searched must run one throwaway search before its first
    `fetch_detail` -- any caller building a replay fixture map for a
    `fetch_detail`-only flow (no preceding real `fetch_search`, exactly
    `run_pool`'s own production shape) needs this key to resolve, or the
    warm-up itself raises `UnmatchedFixtureError`. Reuses an existing
    captured search response's HTML verbatim -- the warm-up's own result
    rows are never read by production code, so its content is immaterial.
    """
    fixtures: dict[SemanticKey, httpx.Response] = dict(load_happy_path_fixtures())
    session_response = next(
        (
            response
            for key, response in fixtures.items()
            if key[0] == "GET" and key[1].endswith("/default.aspx")
        ),
        None,
    )
    assert session_response is not None, (
        "expected a captured session/default.aspx fixture in tests/fixtures/happy_path/"
    )
    session_request = httpx.Request("GET", SEARCH)
    aliased_key = semantic_key(session_request)
    fixtures[aliased_key] = httpx.Response(
        200,
        request=session_request,
        text=session_response.text,
        headers=[
            ("set-cookie", "ASP.NET_SessionId=replay0000000000000000000000; Path=/"),
            ("set-cookie", ".ASPXFORMSPUBLICACCESS=1; Path=/"),
        ],
    )
    search_response = next(
        (
            response
            for key, response in fixtures.items()
            if key[0] == "POST" and key[1].endswith("/Search.aspx") and dict(key[2]).get("SearchBy")
        ),
        None,
    )
    assert search_response is not None, (
        "expected at least one captured search fixture in tests/fixtures/happy_path/"
    )
    warmup_request = httpx.Request(
        "POST",
        SEARCH,
        data={
            **NODE,
            "SearchBy": "6",
            "SearchType": "CASE",
            "SearchMode": "FILED",
            "DateFiledOnAfter": WARMUP_SEARCH_DATE,
            "DateFiledOnBefore": WARMUP_SEARCH_DATE,
        },
    )
    fixtures[semantic_key(warmup_request)] = httpx.Response(
        200, request=warmup_request, text=search_response.text
    )
    return fixtures


def _sample_fixture(
    method: str = "GET", url: str = "https://example.test/a", **fields: str
) -> tuple[SemanticKey, httpx.Response]:
    key: SemanticKey = (method, url, tuple(sorted(fields.items())))
    request = httpx.Request(method, url, data=fields if method == "POST" else None)
    response = httpx.Response(200, request=request, text=f"body for {key}")
    return key, response


class _RecordingReplayTransport(FixtureReplayTransport):
    """Records every outbound request before delegating to the fixture lookup.

    Used by tests that need to inspect what the code under test actually sent
    (e.g. the exact `serialize_form` output), independent of which fixture
    matched.
    """

    def __init__(self, fixtures: Mapping[SemanticKey, httpx.Response]) -> None:
        super().__init__(fixtures)
        self.recorded_requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.recorded_requests.append(request)
        return super().handle_request(request)


# -- Task 1: FixtureReplayTransport -- semantic lookup, hard fail on miss ------


def test_handle_request_returns_recorded_response_for_matching_key():
    key, response = _sample_fixture(CaseID="123")
    transport = FixtureReplayTransport({key: response})
    request = httpx.Request("GET", "https://example.test/a?CaseID=123")
    assert transport.handle_request(request) is response


def test_unmatched_request_raises_naming_method_url_and_key():
    transport = FixtureReplayTransport({})
    request = httpx.Request("GET", "https://example.test/missing?CaseID=999")
    with pytest.raises(UnmatchedFixtureError) as exc_info:
        transport.handle_request(request)
    message = str(exc_info.value)
    assert "GET" in message
    assert "https://example.test/missing" in message
    assert "CaseID" in message and "999" in message


def test_empty_fixtures_mapping_raises_on_any_request_never_a_fallthrough():
    transport = FixtureReplayTransport({})
    with pytest.raises(UnmatchedFixtureError):
        transport.handle_request(
            httpx.Request("POST", "https://example.test/b", data={"SearchBy": "6"})
        )


def test_request_differing_only_in_viewstate_still_matches():
    key, response = _sample_fixture(method="POST", url="https://example.test/search", SearchBy="6")
    transport = FixtureReplayTransport({key: response})
    r1 = httpx.Request(
        "POST", "https://example.test/search", data={"SearchBy": "6", "__VIEWSTATE": "AAA"}
    )
    r2 = httpx.Request(
        "POST", "https://example.test/search", data={"SearchBy": "6", "__VIEWSTATE": "BBB/+="}
    )
    assert transport.handle_request(r1) is response
    assert transport.handle_request(r2) is response


def test_request_differing_in_case_id_does_not_match():
    key, response = _sample_fixture(method="GET", url="https://example.test/detail", CaseID="111")
    transport = FixtureReplayTransport({key: response})
    other = httpx.Request("GET", "https://example.test/detail?CaseID=222")
    with pytest.raises(UnmatchedFixtureError):
        transport.handle_request(other)


def test_no_per_key_mutable_state_repeated_lookups_are_equivalent():
    """A stateful hit counter/cursor was rejected (D-12) precisely because it
    reintroduces order-dependence under concurrent workers. Calling
    `handle_request` twice for the same key must not consume, advance, or
    otherwise mutate anything -- both calls see the same immutable mapping.
    """
    key, response = _sample_fixture(CaseID="1")
    transport = FixtureReplayTransport({key: response})
    request = httpx.Request("GET", "https://example.test/a?CaseID=1")
    first = transport.handle_request(request)
    second = transport.handle_request(request)
    assert first is response
    assert second is response


def test_eight_threads_each_receive_their_own_fixture_via_barrier():
    """8 concurrent worker threads requesting 8 different keys must each get
    their own correct fixture -- a `threading.Barrier` forces genuine
    interleaving rather than accidentally-serialized execution.
    """
    entries = [
        _sample_fixture(method="GET", url=f"https://example.test/item{i}", CaseID=str(i))
        for i in range(8)
    ]
    fixtures = dict(entries)
    transport = FixtureReplayTransport(fixtures)
    barrier = threading.Barrier(8)
    results: list[httpx.Response | None] = [None] * 8
    errors: list[Exception] = []

    def worker(i: int) -> None:
        barrier.wait()
        request = httpx.Request("GET", f"https://example.test/item{i}?CaseID={i}")
        try:
            results[i] = transport.handle_request(request)
        except Exception as exc:  # noqa: BLE001 - surfaced via errors, not swallowed
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    for i, (_, expected_response) in enumerate(entries):
        assert results[i] is expected_response


def test_replay_client_drives_source_construction_unmodified():
    """`HttpxOdysseySource` is constructed exactly as production does -- only
    the transport differs -- proving the seam is transport-level, not a
    replay-aware branch inside the Source (D-08). `build_replay_client` is
    also exercised directly here as an alternate construction path.
    """
    fixtures = build_full_flow_fixtures()
    client = build_replay_client(fixtures)
    assert isinstance(client, httpx.Client)

    transport = FixtureReplayTransport(fixtures)
    source = HttpxOdysseySource(transport=transport, throttle=fast_replay_throttle())
    source.new_session()
    assert "ASP.NET_SessionId" in source.client.cookies
    assert ".ASPXFORMSPUBLICACCESS" in source.client.cookies


# -- Task 2: end-to-end replay run with zero sockets ----------------------------


def _run_full_flow(
    fixtures: dict[SemanticKey, httpx.Response], case_id: str = PRIMARY_CASE_ID
) -> tuple[str, str, ValidatedCase]:
    """Session GET -> node-select POST -> search POST -> detail GET -> parse,
    driven through `HttpxOdysseySource` exactly as production would construct
    and call it -- only the transport is swapped for a replay one.
    """
    transport = FixtureReplayTransport(fixtures)
    source = HttpxOdysseySource(transport=transport, throttle=fast_replay_throttle())
    source.new_session()
    search_html = source.fetch_search(DEFAULT_DATE_FROM, DEFAULT_DATE_TO)
    detail_html = source.fetch_detail(case_id)
    case = parse_case_detail(detail_html, {"case_id": case_id})
    return search_html, detail_html, case


def test_full_flow_runs_end_to_end_with_zero_sockets(monkeypatch):
    """TRAN-12's actual claim, asserted structurally: `socket.socket` and
    `socket.create_connection` are monkeypatched to raise, and the full
    session->node->search->detail->parse run must still complete. A test that
    merely observes fixture hits would still pass if some code path quietly
    reached out to the network -- this would not.
    """

    def _raise(*args: object, **kwargs: object) -> None:
        raise AssertionError("replay mode must not open a socket")

    monkeypatch.setattr(socket, "socket", _raise)
    monkeypatch.setattr(socket, "create_connection", _raise)

    fixtures = build_full_flow_fixtures()
    _, _, case = _run_full_flow(fixtures)
    assert isinstance(case, ValidatedCase)
    assert case.case_id == PRIMARY_CASE_ID
    assert case.parties


def test_node_select_date_field_check_is_real_not_stubbed():
    """D-08: the node-select step's structural check (`DateFiledOnAfter`
    present) must be the *actual* check `HttpxOdysseySource._select_node`
    runs, not a stub that always passes. Corrupting the captured node-select
    fixture's `DateFiledOnAfter` field name turns this check red -- proving a
    replay run's success elsewhere isn't a stubbed pass-through.
    """
    fixtures = build_full_flow_fixtures()
    nodeselect_key = next(
        key
        for key in fixtures
        if key[0] == "POST" and "NodeID" in dict(key[2]) and "SearchBy" not in dict(key[2])
    )
    nodeselect_response = fixtures[nodeselect_key]
    # The real portal markup spells the attribute `id="DateFiledOnAfter"
    # Name="DateFiledOnAfter"` (capital N) -- `_select_node`'s selector
    # (`input[name="DateFiledOnAfter"], #DateFiledOnAfter`) matches via
    # EITHER half, so both must be corrupted for this to be a genuine check.
    corrupted_html = (
        nodeselect_response.text.replace('id="DateFiledOnAfter"', 'id="Corrupted"')
        .replace('Name="DateFiledOnAfter"', 'Name="Corrupted"')
        .replace('name="DateFiledOnAfter"', 'name="Corrupted"')
    )
    fixtures[nodeselect_key] = httpx.Response(
        200, request=nodeselect_response.request, text=corrupted_html
    )

    transport = FixtureReplayTransport(fixtures)
    source = HttpxOdysseySource(transport=transport, throttle=fast_replay_throttle())
    source.new_session()
    with pytest.raises(ParserDriftError):
        source.fetch_search(DEFAULT_DATE_FROM, DEFAULT_DATE_TO)


def test_search_body_built_by_real_serialize_form_over_captured_node_select_page():
    """D-08: the search POST's hidden fields must come from the real
    `serialize_form` run over the real captured node-select page -- a
    serialization bug fails this test, not a stub standing in for it.
    """
    fixtures = build_full_flow_fixtures()
    nodeselect_response = next(
        response
        for key, response in fixtures.items()
        if key[0] == "POST" and "NodeID" in dict(key[2]) and "SearchBy" not in dict(key[2])
    )
    expected = serialize_form(BeautifulSoup(nodeselect_response.text, "lxml"))

    transport = _RecordingReplayTransport(fixtures)
    source = HttpxOdysseySource(transport=transport, throttle=fast_replay_throttle())
    source.new_session()
    source.fetch_search(DEFAULT_DATE_FROM, DEFAULT_DATE_TO)

    search_requests = [r for r in transport.recorded_requests if b"SearchBy" in r.content]
    assert len(search_requests) == 1
    sent = dict(parse_qsl(search_requests[0].content.decode()))
    assert sent["__VIEWSTATE"] == expected["__VIEWSTATE"]
    assert sent["__EVENTVALIDATION"] == expected["__EVENTVALIDATION"]
    assert sent["__VIEWSTATEGENERATOR"] == expected["__VIEWSTATEGENERATOR"]
    assert sent["SortBy"] == expected["SortBy"]


def test_missing_fixture_fails_fast_by_name_not_a_hang():
    """D-11's whole value: dropping one fixture must turn the run red with
    `UnmatchedFixtureError` naming the missing request -- not a timeout,
    not a hang against an IP-filtered portal.
    """
    fixtures = build_full_flow_fixtures()
    detail_key = next(
        key
        for key in fixtures
        if key[1].endswith("CaseDetail.aspx") and dict(key[2]).get("CaseID") == PRIMARY_CASE_ID
    )
    del fixtures[detail_key]

    transport = FixtureReplayTransport(fixtures)
    source = HttpxOdysseySource(transport=transport, throttle=fast_replay_throttle())
    source.new_session()
    source.fetch_search(DEFAULT_DATE_FROM, DEFAULT_DATE_TO)
    with pytest.raises(UnmatchedFixtureError) as exc_info:
        source.fetch_detail(PRIMARY_CASE_ID)
    message = str(exc_info.value)
    assert PRIMARY_CASE_ID in message
    assert "CaseDetail.aspx" in message


def test_replay_parsed_output_matches_direct_parse_of_same_fixture():
    """Replay adds no distortion: parsing through the replay flow must
    produce the same `ValidatedCase` as parsing the fixture file directly
    (`tests/test_real_fixture_parity.py`'s own approach, applied here to one
    fixture end-to-end through the transport).
    """
    fixtures = build_full_flow_fixtures()
    _, detail_html, replay_case = _run_full_flow(fixtures, case_id=PRIMARY_CASE_ID)

    direct_html = load_fixture("happy_path", PRIMARY_DETAIL_FIXTURE)
    direct_case = parse_case_detail(direct_html, {"case_id": PRIMARY_CASE_ID})

    assert detail_html == direct_html
    assert replay_case == direct_case
