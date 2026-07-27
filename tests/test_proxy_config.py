"""Tests for per-source transport config and Odyssey-only proxy mounts (D-25, TRAN-11).

Pure configuration assertions — no network is touched and none may be.
"""

from __future__ import annotations

import httpx
import pytest

from src.sources.odyssey.config import (
    ODYSSEY_PROXY_URL,
    OdysseyConfig,
    build_mcad_transport,
    build_odyssey_mounts,
)
from src.sources.odyssey.errors import OdysseyError


def test_no_proxy_returns_exact_empty_dict():
    mounts = build_odyssey_mounts(None)
    assert mounts == {}
    assert mounts is not None


def test_proxy_configured_yields_single_odyssey_host_mount():
    mounts = build_odyssey_mounts("http://127.0.0.1:8888")
    assert list(mounts.keys()) == ["all://odyssey.mctx.org"]
    assert isinstance(mounts["all://odyssey.mctx.org"], httpx.HTTPTransport)


def test_https_proxy_scheme_also_accepted():
    mounts = build_odyssey_mounts("https://proxy.example.com:3128")
    assert list(mounts.keys()) == ["all://odyssey.mctx.org"]


def test_rejected_scheme_raises_typed_error_naming_it():
    with pytest.raises(OdysseyError) as exc_info:
        build_odyssey_mounts("ftp://x")
    assert "ftp" in str(exc_info.value)


def test_malformed_url_raises_typed_error():
    with pytest.raises(OdysseyError):
        build_odyssey_mounts("not-a-url")


def test_scheme_only_no_netloc_raises_typed_error():
    with pytest.raises(OdysseyError):
        build_odyssey_mounts("http://")


def test_empty_string_proxy_url_returns_no_mounts_not_a_raise():
    """10-07 live defect: Compose resolves `${ODYSSEY_PROXY_URL:-}` to `""`
    when the var is unset -- it can never emit "absent" for a declared key.
    Only `None` was ever treated as absent, so the empty string fell through
    to validation and raised, killing discovery before a single request went
    out. Empty must be treated the same as `None`: no mounts, no raise.
    """
    mounts = build_odyssey_mounts("")
    assert mounts == {}


def test_whitespace_only_proxy_url_returns_no_mounts_not_a_raise():
    """Same trap, whitespace-padded -- a `.env` value like `ODYSSEY_PROXY_URL= `
    must not be treated as configured either."""
    mounts = build_odyssey_mounts("   ")
    assert mounts == {}


def test_malformed_non_empty_url_still_rejected_after_empty_string_fix():
    """The empty/whitespace carve-out must not widen into accepting junk --
    a genuinely malformed non-empty value is still a typed error."""
    with pytest.raises(OdysseyError):
        build_odyssey_mounts("notaurl")
    with pytest.raises(OdysseyError):
        build_odyssey_mounts("ftp://x")


def test_mcad_transport_builder_never_returns_odyssey_mounts(monkeypatch):
    monkeypatch.delenv(ODYSSEY_PROXY_URL, raising=False)
    transport_unset = build_mcad_transport()
    client_unset = httpx.Client(transport=transport_unset, trust_env=False)
    assert client_unset._mounts == {}

    monkeypatch.setenv(ODYSSEY_PROXY_URL, "http://127.0.0.1:8888")
    transport_set = build_mcad_transport()
    client_set = httpx.Client(transport=transport_set, trust_env=False)
    assert client_set._mounts == {}


def test_odyssey_config_reads_proxy_url_from_environment(monkeypatch):
    monkeypatch.setenv(ODYSSEY_PROXY_URL, "http://127.0.0.1:9999")
    config = OdysseyConfig()
    assert config.proxy_url == "http://127.0.0.1:9999"
    assert list(config.mounts.keys()) == ["all://odyssey.mctx.org"]


def test_odyssey_config_defaults_to_no_proxy_when_env_unset(monkeypatch):
    monkeypatch.delenv(ODYSSEY_PROXY_URL, raising=False)
    config = OdysseyConfig()
    assert config.proxy_url is None
    assert config.mounts == {}


def test_client_built_with_odyssey_mounts_routes_only_odyssey_host():
    mounts = build_odyssey_mounts("http://127.0.0.1:8888")
    client = httpx.Client(mounts=mounts)
    mount_patterns = {pattern.pattern for pattern in client._mounts}
    assert mount_patterns == {"all://odyssey.mctx.org"}
    assert len(client._mounts) == 1
