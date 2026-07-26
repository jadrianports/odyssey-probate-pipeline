"""Network-free unit tests for tools/live_preflight.py (LIVE-02, D-16, D-19).

No `live`, `requires_postgres` or `requires_redis` marker -- every test here
runs in CI with no network and no services. Every check function under test
takes its dependencies (enricher, throttle) as parameters, so a fake stands
in for the real MCAD accessor/enricher with zero monkeypatching of module
internals.
"""

from __future__ import annotations

import threading

import tools.live_preflight as live_preflight
from src.sources.mcad.enricher import McadRequestError
from src.throttle.interface import (
    MCAD_BURST,
    MCAD_RATE_PER_SEC,
    ODYSSEY_BURST,
    ODYSSEY_RATE_PER_SEC,
)
from tools.live_preflight import (
    _render_mcad_concurrency_body,
    _split_sections,
    build_mcad_throttle,
    build_odyssey_throttle,
    check_mcad_concurrency,
    main,
    write_preflight_md,
)


class _FakeAccessor:
    """Mimics `McadTokenAccessor`'s single-shared-token behavior: the first
    `get_token()` call increments `fetch_count` (a genuine token fetch);
    every subsequent call returns the cached token with no additional
    fetch -- proving `token_fetches` measures token-endpoint requests, not
    `get_token()` call count.
    """

    def __init__(self) -> None:
        self.fetch_count = 0
        self._lock = threading.Lock()
        self._token: str | None = None

    def get_token(self) -> str:
        with self._lock:
            if self._token is None:
                self.fetch_count += 1
                self._token = "fake-mcad-token"
            return self._token


class _FakeEnricher:
    """Configurable per-name behavior map: a name maps to a returned dict (a
    "hit"), `None` (a "miss"), or a raised exception instance (an "error").
    Calls a shared `_FakeAccessor.get_token()` per lookup, mirroring
    `src/sources/mcad/enricher.py::McadEnricher.lookup`'s own per-lookup
    token access.
    """

    def __init__(self, accessor: _FakeAccessor, behaviors: dict[str, object]) -> None:
        self._accessor = accessor
        self._behaviors = behaviors

    def lookup(self, full_name: str, case_number: str | None = None):
        self._accessor.get_token()
        behavior = self._behaviors[full_name]
        if isinstance(behavior, BaseException):
            raise behavior
        return behavior


class _FakeThrottle:
    """Records every `acquire()`'d host_key and returns immediately -- lets a
    test assert the tool asked for the `mcad` key without a real Redis.
    """

    def __init__(self) -> None:
        self.acquired_keys: list[str] = []

    def acquire(self, host_key: str) -> None:
        self.acquired_keys.append(host_key)


class _FakeRedisClient:
    """A `register_script`-only stand-in -- enough for `RedisTokenBucket.__init__`,
    never opens a real connection.
    """

    def register_script(self, script: str):
        return lambda keys, args: "0"


def _eight_names() -> list[str]:
    return [f"SURNAME{i}" for i in range(8)]


def test_main_with_no_flags_prints_help_and_returns_2(capsys):
    exit_code = main([])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "--mcad-concurrency" in captured.out


def test_mcad_concurrency_runs_eight_threads_and_reports_per_thread_records():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {name: {"pid": index, "owner": "irrelevant"} for index, name in enumerate(names)}
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(enricher, names)

    assert result["settled"] is True
    assert result["threads"] == 8
    assert len(result["records"]) == 8
    for record in result["records"]:
        assert "name_index" in record
        assert "latency_s" in record
        assert "outcome" in record
        assert record["outcome"] == "hit"


def test_mcad_concurrency_single_error_does_not_propagate():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {name: {"pid": index} for index, name in enumerate(names)}
    behaviors[names[3]] = McadRequestError("MCAD search request failed: boom")
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(enricher, names)

    assert result["settled"] is True
    error_records = [r for r in result["records"] if r["outcome"] == "error"]
    assert len(error_records) == 1
    assert error_records[0]["error_class"] == "McadRequestError"
    # Never a response body -- only name_index/latency_s/outcome/error_class/
    # status_code are ever present on a record.
    assert set(error_records[0].keys()) <= {
        "name_index",
        "latency_s",
        "outcome",
        "error_class",
        "status_code",
    }


def test_mcad_concurrency_all_errors_reports_unsettled():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {name: McadRequestError("MCAD search request failed: boom") for name in names}
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(enricher, names)

    assert result["settled"] is False
    assert isinstance(result["reason"], str)
    assert result["reason"]


def test_mcad_concurrency_records_shared_accessor_token_fetch_count():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {name: {"pid": index} for index, name in enumerate(names)}
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(
        enricher, names, token_fetch_counter=lambda: accessor.fetch_count
    )

    # All 8 lookups called get_token() once each, but the shared,
    # lock-guarded accessor only fetched a new token once (cached
    # thereafter) -- token_fetches must reflect that single fetch, not the
    # eight get_token() calls.
    assert accessor.fetch_count == 1
    assert result["token_fetches"] == accessor.fetch_count


def test_mcad_concurrency_does_not_echo_lookup_payloads():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {
        name: {"pid": index, "owner": "SENTINEL-PAYLOAD-VALUE", "fullSitus": "SENTINEL-PAYLOAD-VALUE"}
        for index, name in enumerate(names)
    }
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(enricher, names)
    rendered = _render_mcad_concurrency_body(result)

    assert "SENTINEL-PAYLOAD-VALUE" not in rendered


def test_build_throttles_use_shipped_constants():
    fake_redis = _FakeRedisClient()

    odyssey_bucket = build_odyssey_throttle(fake_redis)
    mcad_bucket = build_mcad_throttle(fake_redis)

    assert odyssey_bucket._rate == ODYSSEY_RATE_PER_SEC
    assert odyssey_bucket._burst == ODYSSEY_BURST
    assert mcad_bucket._rate == MCAD_RATE_PER_SEC
    assert mcad_bucket._burst == MCAD_BURST


def test_write_preflight_md_merges_and_preserves_other_sections(tmp_path, monkeypatch):
    target = tmp_path / "10-PREFLIGHT.md"
    target.write_text(
        "# Phase 10: Live Harvest -- Preflight Findings\n\n"
        "## Heading A\n\n"
        "Original A body.\n\n"
        "## Heading B\n\n"
        "Original B body, must survive untouched.\n\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(live_preflight, "PREFLIGHT_MD", target)

    write_preflight_md({"Heading A": "Updated A body.\n"})

    written = target.read_text(encoding="utf-8")
    sections = _split_sections(written)
    assert sections["Heading A"].strip() == "Updated A body."
    assert sections["Heading B"].strip() == "Original B body, must survive untouched."
