"""Production-side loader for the committed `tests/fixtures/happy_path/`
semantic-key fixture set (D-08/D-10/D-11/D-12) -- the network-free source of
truth for any process outside pytest that needs a `FixtureReplayTransport`
(PROJECT.md: "The demo must work offline via fixture replay, or it dies on
the reviewer's machine").

**Why this exists (03-08 deviation, Rule 2).** `src/queue/worker.py` and
`src/queue/consumer.py` had no fixture-replay wiring before this plan --
only `src/bench/runner.py` (a benchmark-only, non-production entry point)
and `tests/conftest.py` (test-only) built this mapping. Without it, the
docker-kill durability demo this plan exists to package could not run
without a live, VPN-gated `odyssey.mctx.org` connection, contradicting this
plan's own must_haves ("a fixture-replay engine default so the demo needs
no VPN/network") and PROJECT.md's offline-demo constraint. `src/` must not
depend on `tests/` (see `src/bench/runner.py`'s own docstring for the same
rule), so this module reads the fixture directory directly rather than
importing `tests/conftest.py::load_happy_path_fixtures` -- the third,
intentional duplication of this exact logic (`tests/conftest.py`,
`src/bench/runner.py`, and this module), each documented at its own call
site for the same "src/ must not depend on tests/" reason.

`load_replay_fixtures()` is `src/bench/runner.py::_build_replay_fixtures()`'s
mapping verbatim, widened by the same aliased session entry --
`HttpxOdysseySource.new_session()` GETs `SEARCH`
(`.../County/Search.aspx?ID=200`), a different semantic key than the
captured session fixture's own key (recorded from the real portal's
`Login.aspx` bounce, `GET .../County/default.aspx`). Without the alias, the
very first request any replay-mode worker/discoverer process makes
(`new_session()`) raises `UnmatchedFixtureError` before touching a single
search or detail page.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx

from src.replay.keys import SemanticKey, semantic_key
from src.sources.odyssey.errors import OdysseyError
from src.sources.odyssey.httpx_source import NODE, SEARCH, WARMUP_SEARCH_DATE

__all__ = ["load_replay_fixtures", "HAPPY_PATH_DIR"]

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Overridable via HAPPY_PATH_FIXTURES_DIR (the compose worker/consumer
# containers bind-mount `tests/fixtures/happy_path` read-only rather than
# baking test fixtures into the lean production image -- see Dockerfile's
# own comment) -- defaults to the committed repo-relative path for local/dev
# use exactly like `src/bench/runner.py::_HAPPY_PATH_DIR`.
HAPPY_PATH_DIR = Path(
    os.environ.get("HAPPY_PATH_FIXTURES_DIR")
    or (_REPO_ROOT / "tests" / "fixtures" / "happy_path")
)


def _load_happy_path_fixtures() -> dict[SemanticKey, httpx.Response]:
    """Mirror `tests/conftest.py::load_happy_path_fixtures` /
    `src/bench/runner.py::_load_happy_path_fixtures` for production use."""
    mapping: dict[SemanticKey, httpx.Response] = {}
    for sidecar_path in sorted(HAPPY_PATH_DIR.glob("*.json")):
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        html = sidecar_path.with_suffix(".html").read_text(encoding="utf-8")
        key_info = sidecar["semantic_key"]
        key: SemanticKey = (
            key_info["method"],
            key_info["url"],
            tuple(sorted(key_info["fields"].items())),
        )
        request = httpx.Request(key_info["method"], sidecar["request_url"])
        mapping[key] = httpx.Response(200, request=request, text=html)
    return mapping


def load_replay_fixtures() -> dict[SemanticKey, httpx.Response]:
    """The full semantic-key mapping `FixtureReplayTransport` needs to drive
    `HttpxOdysseySource` end to end with zero sockets: every captured
    happy-path fixture, plus one aliased session entry so
    `new_session()`'s own `GET SEARCH` resolves (see module docstring).

    Also widened by one aliased warm-up-search entry (10-07 retry fix,
    `HttpxOdysseySource._ensure_warmed_up`): the compose `worker`/`consumer`
    containers' `--replay` path calls `fetch_detail` with no preceding real
    `fetch_search` (`src/queue/worker.py::_process_item`), exactly like the
    production live shape -- without this alias the offline docker-kill demo
    (PROJECT.md's offline-demo constraint) would raise `UnmatchedFixtureError`
    on its first detail fetch. Reuses an existing captured search response's
    HTML verbatim; the warm-up's own result rows are never read.
    """
    fixtures = _load_happy_path_fixtures()
    session_response = next(
        (
            response
            for key, response in fixtures.items()
            if key[0] == "GET" and key[1].endswith("/default.aspx")
        ),
        None,
    )
    if session_response is None:
        raise OdysseyError(
            "replay fixtures missing a captured session/default.aspx entry under "
            f"{HAPPY_PATH_DIR} -- cannot run a network-free worker/discoverer"
        )
    session_request = httpx.Request("GET", SEARCH)
    aliased_key = semantic_key(session_request)
    fixtures[aliased_key] = httpx.Response(
        200,
        request=session_request,
        text=session_response.text,
        headers=[
            ("set-cookie", "ASP.NET_SessionId=demo00000000000000000000000; Path=/"),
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
    if search_response is None:
        raise OdysseyError(
            "replay fixtures missing a captured search-results entry under "
            f"{HAPPY_PATH_DIR} -- cannot warm up a network-free worker/discoverer session"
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
