"""Engine selection by name (TRAN-09) -- the single choke point for engine construction.

`build_source` is the only place a `--engine` string becomes a concrete
`OdysseySource`. Two constraints are encoded here rather than left as
comments a caller might skip:

1. **An unknown engine name never silently defaults.** A typo would
   otherwise corrupt a benchmark result with no signal -- D-03/D-06 depend
   on the operator knowing which transport actually ran. An unrecognized
   value raises a typed error naming both accepted values.

2. **D-09: Playwright cannot ride an httpx replay transport.** It needs a
   real URL to `page.goto()`, and there is no seam at which a fixture could
   be injected into a browser navigation. Asking for `playwright` while also
   passing `transport=` (the same replay seam `HttpxOdysseySource` accepts --
   Plan 08's `FixtureReplayTransport`) is refused here rather than failing
   confusingly deep inside a browser launch. `bench --replay` (Plan 11)
   therefore benchmarks httpx only; `bench --live` produces the two-engine
   headline table.

   Rejected alternatives (CONTEXT.md D-09): a fixture server faking ASP.NET's
   stateful VIEWSTATE handshake for a browser-driven POST flow (real
   complexity for a non-headline number), and Playwright's own `page.route()`
   interception (a second replay implementation that would drift from
   `FixtureReplayTransport`, making the two-engine comparison meaningless).

`transport` is deliberately a keyword argument on `build_source` itself, not
a field on `OdysseyConfig` -- this mirrors `HttpxOdysseySource`'s own
constructor, which already accepts `transport=` as a seam separate from
`config` (Plan 02). `config.py` is out of this plan's declared
`files_modified`; routing the replay seam through `build_source`'s own
signature keeps `OdysseyConfig` untouched while still giving the factory
something concrete to reject for Playwright.
"""

from __future__ import annotations

import httpx

from src.sources.odyssey.config import OdysseyConfig
from src.sources.odyssey.errors import OdysseyError
from src.sources.odyssey.httpx_source import HttpxOdysseySource
from src.sources.odyssey.protocol import OdysseySource
from src.throttle.interface import RateLimiter

ACCEPTED_ENGINES = ("httpx", "playwright")
DEFAULT_ENGINE = "httpx"


def build_source(
    engine: str = DEFAULT_ENGINE,
    config: OdysseyConfig | None = None,
    *,
    throttle: RateLimiter | None = None,
    transport: httpx.BaseTransport | None = None,
) -> OdysseySource:
    """Dispatch an `--engine` name to a concrete `OdysseySource`.

    Case-insensitive (`"HTTPX"` resolves the same as `"httpx"`), but never
    silently defaults on an unrecognized value -- see module docstring.
    `transport` is the replay seam `HttpxOdysseySource` accepts directly
    (Plan 08); passing it with `engine="playwright"` raises (D-09).
    """
    normalized = engine.strip().lower()
    if normalized not in ACCEPTED_ENGINES:
        raise OdysseyError(
            f"unknown --engine {engine!r}: accepted values are {ACCEPTED_ENGINES!r}"
        )

    cfg = config or OdysseyConfig()

    if normalized == "playwright":
        if transport is not None:
            raise OdysseyError(
                "playwright cannot ride a replay transport (D-09): it navigates "
                "a real browser to a real URL, and there is no seam at which a "
                "fixture could be injected into that navigation. `bench --replay` "
                "benchmarks httpx only; use `bench --live` for the two-engine table."
            )
        # Imported lazily, not at module scope (03-08 fix, Rule 1): Playwright
        # is a [dev]-only dependency (OPS-06) deliberately absent from the
        # lean worker/reaper image (Dockerfile) -- every module that imports
        # `build_source` (src/queue/worker.py, src/queue/consumer.py) would
        # otherwise crash with ModuleNotFoundError before a single httpx-only
        # request, even when engine="httpx"/"replay" is the only thing ever
        # requested in that process. Deferring the import to this branch
        # means the playwright dependency is only ever touched when
        # engine="playwright" is actually asked for.
        from src.sources.odyssey.playwright_source import PlaywrightOdysseySource

        return PlaywrightOdysseySource(cfg, throttle=throttle)

    return HttpxOdysseySource(cfg, throttle=throttle, transport=transport)
