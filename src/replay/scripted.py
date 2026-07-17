"""ScriptedTransport -- sequenced `httpx.BaseTransport` for the D-12 scenario
fixtures (session-expiry-then-success, and any future multi-step scenario).

**Why this is a second transport, not a stateful `FixtureReplayTransport`.**
A stateless semantic key (`src/replay/keys.py`) cannot return two different
responses for the same request -- but a handful of failure-mode scenarios
genuinely need exactly that ("the Login bounce once, then the real page" for
TRAN-06's retry contract). D-12 considered adding a per-key hit counter
directly to `FixtureReplayTransport` and rejected it: under the 8-worker
pool that transport also serves, a shared cursor would make *which* response
a given worker sees depend on request arrival order -- reintroducing the
exact order-dependence sequential fixture playback was rejected for in the
first place. The resolution is two transports with two jobs: `transport.py`
(Plan 08) stays stateless and serves the default happy-path set the 8-worker
demo/benchmark path hammers; this module serves small scripted scenarios,
one at a time, in a single-threaded test. Keeping them separate is what lets
the default set stay stateless -- `src/replay/transport.py` is not modified
by this plan (`grep -cE 'self\\._(hits|cursor|calls|counter)' src/replay/transport.py`
must keep returning 0).

**Not safe to share across the 8-worker pool.** `ScriptedTransport` holds a
per-key cursor (`self._cursor`) that mutates on every `handle_request` call
-- by design, since "return step 1 then step 2" is the entire point. Two
threads racing the same key would see a nondeterministic step order. This is
fine and expected: a scripted scenario is driven by a single-threaded test
constructing its own `HttpxOdysseySource`, never by the worker pool. Each
`ScriptedTransport` instance owns an independent cursor dict, so two
instances built from the same sequence data never interfere with each other
even when tests run in parallel processes.

**Reads the manifest as data.** The sequences this transport is constructed
with come from `tests/fixtures/scenarios/manifest.json`
(`tests/conftest.py::load_scenario`) plus, where a scenario also needs a
session/node-select step, the already-loaded happy-path fixture mapping
(`tests/conftest.py::load_happy_path_fixtures`) -- both are data-loading
functions, not hand-authored Python literals standing in for what the
portal actually said.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import httpx

from src.replay.keys import SemanticKey, semantic_key
from src.sources.odyssey.errors import UnmatchedFixtureError

__all__ = ["ScriptedTransport"]


class ScriptedTransport(httpx.BaseTransport):
    """Serve a declared sequence of responses per semantic key, in order.

    **Deliberately not safe to share across the 8-worker pool** (see module
    docstring) -- construct one per single-threaded test. The
    concurrency-safe transport for the shared happy-path set is
    `src/replay/transport.py::FixtureReplayTransport`.
    """

    def __init__(self, sequences: Mapping[SemanticKey, Sequence[httpx.Response]]) -> None:
        self._sequences: dict[SemanticKey, list[httpx.Response]] = {
            key: list(responses) for key, responses in sequences.items()
        }
        self._cursor: dict[SemanticKey, int] = {}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Return the next declared response for `request`'s semantic key.

        A key absent from the declared sequences raises
        `UnmatchedFixtureError(method, url, key)`, exactly as
        `FixtureReplayTransport` does -- no network fallthrough here either
        (D-11 applies equally to scenario tests: an unexpected request
        against `odyssey.mctx.org` from a scripted test is a bug, and
        reaching the real, IP-filtered portal would hang rather than fail).

        Once a key's declared sequence is exhausted, its final response
        repeats on every subsequent request -- the scenario's steady state.
        A "bounce once, then the real page" scenario needs the real page to
        keep being served on any request after the retry, not to run out
        and raise on a third call.
        """
        key = semantic_key(request)
        try:
            sequence = self._sequences[key]
        except KeyError:
            raise UnmatchedFixtureError(request.method, str(request.url), key) from None
        index = self._cursor.get(key, 0)
        response = sequence[min(index, len(sequence) - 1)]
        self._cursor[key] = index + 1
        return response
