"""Per-source transport configuration — Odyssey-only proxy mounts (D-25, TRAN-11).

Odyssey needs US/VPN egress; MCAD is reachable without one (PROJECT.md
§Environment, CONTEXT.md §Environment Constraints — both measured, not
assumed). Routing both sources through one global proxy setting would tunnel
MCAD needlessly and couple the enricher's reliability to the portal's
workaround. Instead, `build_odyssey_mounts` uses httpx's `mounts` mechanism
to route only the Odyssey host through an optional proxy transport, so:

- A reviewer with a proxy sets `ODYSSEY_PROXY_URL` once, without accidentally
  tunneling an API that already works.
- MCAD's client (`build_mcad_transport`) never proxies, regardless of that
  env var, and stays decoupled from Odyssey's proxy reliability entirely.

The rejected alternative is a global "secure-scheme proxy" env-var-style
setting: httpx reads several environment-variable-named proxy settings by
default (the secure-scheme-prefixed one and the generic `ALL_PROXY`) — this
module deliberately does not rely on that default env-proxy behavior for
either client. Odyssey's
proxy comes only from the explicit `ODYSSEY_PROXY_URL` value threaded through
`OdysseyConfig`; MCAD's client construction must pass `trust_env=False` so
httpx's own default env-proxy behavior can never apply to it either.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from urllib.parse import urlparse

import httpx

from src.sources.odyssey.errors import OdysseyError

ODYSSEY_PROXY_URL = "ODYSSEY_PROXY_URL"

_ODYSSEY_HOST_MOUNT_KEY = "all://odyssey.mctx.org"

_ALLOWED_PROXY_SCHEMES = ("http", "https")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)


def build_odyssey_mounts(proxy_url: str | None) -> dict[str, httpx.HTTPTransport]:
    """Build the Odyssey client's `mounts` mapping for an optional proxy.

    Returns `{}` (no mounts at all — not a mount pointing at nothing) when
    `proxy_url` is `None` OR empty/whitespace-only. The latter carve-out
    exists because Docker Compose resolves a declared-but-unset
    `${ODYSSEY_PROXY_URL:-}` to `""`, never to an absent key (10-07 live
    defect: this is genuinely how Compose behaves for every reviewer, not a
    one-off misconfiguration) — treating only `None` as absent left every
    Compose-launched process one empty env var away from discovery dying
    before a single request went out. Otherwise validates the URL before
    constructing any transport (RESEARCH.md Security Domain, threat
    T-01-03): the scheme must be `http` or `https` and a netloc must be
    present, or a typed `OdysseyError` is raised naming the rejected value.
    This is config hygiene on a primary boundary rather than an exploitable
    injection surface — the proxy target is operator-supplied local config
    (an env var or CLI flag), never something an external user can set —
    but an unvalidated scheme would otherwise fail confusingly deep inside
    httpx's own transport construction, far from its actual cause.
    """
    if proxy_url is None or not proxy_url.strip():
        return {}
    parsed = urlparse(proxy_url)
    if parsed.scheme not in _ALLOWED_PROXY_SCHEMES or not parsed.netloc:
        raise OdysseyError(
            f"invalid {ODYSSEY_PROXY_URL} {proxy_url!r}: scheme must be one of "
            f"{_ALLOWED_PROXY_SCHEMES!r} and a host must be present"
        )
    return {_ODYSSEY_HOST_MOUNT_KEY: httpx.HTTPTransport(proxy=proxy_url)}


def build_mcad_transport() -> httpx.HTTPTransport:
    """Return a plain, unproxied transport for the MCAD client.

    MCAD is deliberately never proxied, regardless of `ODYSSEY_PROXY_URL` or
    any other configuration — see module docstring. Callers constructing an
    MCAD `httpx.Client` from this transport must also pass `trust_env=False`
    so httpx's own default env-proxy behavior cannot apply to this client
    either; this function's return value alone (no `mounts=` argument at the
    call site) is what keeps MCAD's mounts mapping empty.
    """
    return httpx.HTTPTransport()


def _default_proxy_url() -> str | None:
    return os.environ.get(ODYSSEY_PROXY_URL)


@dataclass(frozen=True)
class OdysseyConfig:
    """Odyssey transport configuration: proxy, timeout, and identity.

    `proxy_url` defaults from the `ODYSSEY_PROXY_URL` environment variable,
    read lazily at instantiation (not at class-definition/import time) so a
    test can set the env var and construct a fresh config afterward.
    """

    proxy_url: str | None = field(default_factory=_default_proxy_url)
    timeout_s: float = 30.0
    user_agent: str = _UA

    @property
    def mounts(self) -> dict[str, httpx.HTTPTransport]:
        """The `mounts=` mapping to pass to `httpx.Client` for this config."""
        return build_odyssey_mounts(self.proxy_url)
