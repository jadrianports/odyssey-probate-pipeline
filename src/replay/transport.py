"""FixtureReplayTransport -- semantic-key-keyed `httpx.BaseTransport` for offline
replay (D-08/D-10/D-11/D-12; TRAN-12).

**Intercept at the httpx transport layer (D-08).** `httpx.Client`'s `transport=`
constructor argument is the seam: everything above this module -- the Login.aspx
bounce, VIEWSTATE/EVENTVALIDATION echo, the node-select POST, `SortBy` in the
`<select>`, session establishment, form serialization -- still runs the *actual*
`HttpxOdysseySource` code path. This transport only ever answers "what did the
portal say for this request", never how to build one. A form-serialization bug in
production code still fails a replay test; fixtures are just what the real portal
said.

**Keyed on `semantic_key` (`src/replay/keys.py`), the same function the capture
path used to name each fixture file (D-10).** Lookup and capture agree by
construction, not convention. `SEMANTIC_FIELDS` deliberately excludes
`__VIEWSTATE`/`__EVENTVALIDATION`/`__VIEWSTATEGENERATOR` -- they are opaque,
per-session ASP.NET state regenerated on every response, and keying on them would
make every fixture single-use. The acknowledged cost (D-10's CARRY TO PLANNER) is
that semantic keying alone cannot catch a missing VIEWSTATE echo -- Plan 08's
`tests/test_odyssey_search.py::test_viewstate_echo` closes that gap with a
separate, explicit assertion against the outbound request itself; this module
does not attempt to.

**Never falls through to the network on a miss (D-11).** `handle_request` either
returns a recorded `httpx.Response` or raises `UnmatchedFixtureError` -- there is
no third path, no bare `None`, no synthesized 404. "Raise instead of falling
back" looks like unnecessary strictness until you know why: `odyssey.mctx.org` is
source-IP filtered, so a network call from replay mode (a bug, since replay mode's
entire point is zero network access) would not fail fast -- it would **hang until
timeout** (the portal drops packets rather than refusing). A silent fallthrough
would let CI reach a third-party county portal from a datacenter IP the operators
never agreed to receive traffic from, and would quietly break OPS-02's no-VPN
guarantee on a reviewer's machine. `UnmatchedFixtureError`'s message names the
method, the URL, and the semantic key that missed, so the fix (capture that
fixture, or fix the key) is obvious from the message alone.

**Holds no per-key state (D-12).** No hit counter, no cursor, no "next response
in sequence" pointer -- `handle_request` reads only the immutable `fixtures`
mapping it was constructed with. D-12 explicitly rejected a stateful per-key
counter: it would reintroduce the exact order-dependence under 8 concurrent
worker threads that sequential playback was rejected for. The default replay set
is therefore stateless (the demo/benchmark path); failure modes that genuinely
need two different responses for the same request (session expiry, retry) get
small scripted **scenario** fixtures (`tests/fixtures/scenarios/`, captured by
Plan 07, consumed via `tests/conftest.py::load_scenario`) driven by a separate
scripted transport -- not by making this one stateful.

Deliberately not `responses`, `pytest-httpx`, or `vcrpy` (RESEARCH.md §
Alternatives Considered): they match on URL+method (or full request equality)
and encourage cassette-style recording coupled to a third-party serialization
format. This hand-rolled `httpx.BaseTransport` subclass keyed on D-10's semantic
fields is a few dozen lines and gives exact control over D-11's hard-fail
behavior -- a library would need to be fought to get that rather than configured
for it.
"""

from __future__ import annotations

from collections.abc import Mapping

import httpx

from src.replay.keys import SemanticKey, semantic_key
from src.sources.odyssey.errors import UnmatchedFixtureError

__all__ = ["FixtureReplayTransport", "build_replay_client"]


class FixtureReplayTransport(httpx.BaseTransport):
    """Look up a pre-recorded `httpx.Response` by `semantic_key`, or raise.

    `fixtures` is treated as immutable -- this class never writes to it and
    holds no other mutable state, so concurrent `handle_request` calls from
    multiple worker threads are safe by construction (read-only dict access
    under CPython's GIL needs no additional locking here).
    """

    def __init__(self, fixtures: Mapping[SemanticKey, httpx.Response]) -> None:
        self._fixtures = fixtures

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Return the fixture matching `request`'s semantic key, or raise.

        Never returns `None`, never synthesizes a 404, never opens a socket --
        a miss is always `UnmatchedFixtureError(method, url, key)` (D-11).
        """
        key = semantic_key(request)
        try:
            return self._fixtures[key]
        except KeyError:
            raise UnmatchedFixtureError(request.method, str(request.url), key) from None


def build_replay_client(
    fixtures: Mapping[SemanticKey, httpx.Response], **kwargs: object
) -> httpx.Client:
    """Construct an `httpx.Client` wired to `FixtureReplayTransport(fixtures)`.

    This is the whole integration surface: `HttpxOdysseySource` (or any
    `OdysseySource` implementation) takes a `transport=` constructor argument
    and needs **no replay-aware branch inside it** -- the Source is
    constructed exactly as production does, with only the transport swapped.
    If the Source ever needed an `if replay_mode:` check, this seam would
    have been broken; the point of intercepting at the transport is that the
    code under test cannot tell it is being replayed.
    """
    return httpx.Client(transport=FixtureReplayTransport(fixtures), **kwargs)
