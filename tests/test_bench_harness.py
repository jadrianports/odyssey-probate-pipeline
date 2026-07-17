"""Benchmark harness tests (TRAN-10) -- VALIDATION.md's pinned path for this
requirement.

Task 1 (below the Task 1 marker) drives `src.bench.runner.run_benchmark` in
`--replay` mode against the committed `tests/fixtures/happy_path/` set, with
small `runs`/`workers` values for speed: warmup discard, median/min-max over
the remainder, the empty-CaseID-list refusal, the one-element-sample guard,
the D-09 playwright+replay refusal, and equal workers/case-id-set across
engines. Task 2 (below the Task 2 marker) extends this file with
`src.bench.report`/`src.bench.images` behavior: tie renders `1.0x`,
not-measured cells render explicitly, the replay qualifier appears on a
replay table and not a live one, the artifact round-trips every raw
duration, and `measure_image_size` returns `NotMeasured` when the Docker CLI
is absent.

Runs entirely offline -- no live portal access, no VPN, no Docker required.
"""

from __future__ import annotations

import json
import statistics
import tempfile
from pathlib import Path

import pytest

from src.bench import runner as bench_runner
from src.bench.runner import BenchResult, EngineBenchResult, NotMeasured, run_benchmark
from src.sources.odyssey.errors import OdysseyError
from src.throttle.interface import InProcessTokenBucket

# tests/fixtures/benchmark_caseids.json's own pinned list -- every one of
# these CaseIDs has a corresponding tests/fixtures/happy_path/detail_*
# fixture (verified during this plan's own implementation), so real
# `--replay` runs against the full committed pinned list, not a stand-in
# subset.
PRIMARY_CASE_IDS = ["2877182", "2876993", "2877445"]


def _fast_throttle() -> InProcessTokenBucket:
    """No meaningful delay -- replay mode makes zero real requests, so
    there is nothing to be polite to (mirrors Plan 08's
    `tests/test_replay_mode.py::fast_replay_throttle`)."""
    return InProcessTokenBucket(1000.0, 1000)


class _FakeSource:
    """A network-free, browser-free `OdysseySource` test double.

    Records every `fetch_detail` call it receives (its own instance id +
    the case_id) so orchestration behavior (warmup discard, equal
    workers/case-id-set across engines) can be asserted directly, without
    depending on real fixtures or real timing noise.
    """

    _next_instance_id = 0

    def __init__(self, *, delay_s: float = 0.0) -> None:
        self.instance_id = _FakeSource._next_instance_id
        _FakeSource._next_instance_id += 1
        self._delay_s = delay_s
        self.calls: list[str] = []
        self.closed = False

    def fetch_search(self, date_from: str, date_to: str) -> str:  # pragma: no cover - unused here
        raise NotImplementedError

    def fetch_next_page(self, current_html: str) -> str | None:  # pragma: no cover - unused here
        return None

    def fetch_detail(self, case_id: str) -> str:
        if self._delay_s:
            import time

            time.sleep(self._delay_s)
        self.calls.append(case_id)
        return f"<html>fake detail for {case_id}</html>"

    def close(self) -> None:
        self.closed = True


def _fake_build_source_fn(recorded: dict[str, list[_FakeSource]]):
    """Return a `build_source_fn` that builds `_FakeSource` instances and
    records every one it creates, keyed by engine name."""

    def _build(engine: str, **kwargs: object) -> _FakeSource:
        instance = _FakeSource()
        recorded.setdefault(engine, []).append(instance)
        return instance

    return _build


# -- Task 1: run_benchmark orchestration (warmup discard, median/min-max, guards) --


def test_warmup_is_discarded_median_computed_over_remainder():
    recorded: dict[str, list[_FakeSource]] = {}
    result = run_benchmark(
        ["httpx"],
        runs=5,
        workers=2,
        case_ids=PRIMARY_CASE_IDS,
        throttle=_fast_throttle(),
        build_source_fn=_fake_build_source_fn(recorded),
        measure_rss=False,
    )
    engine_result = result.engines[0]
    # runs=5 -> 1 discarded warmup + 4 measured samples.
    assert len(engine_result.run_durations_s) == 4
    assert engine_result.median_s == pytest.approx(statistics.median(engine_result.run_durations_s))
    assert engine_result.min_s == min(engine_result.run_durations_s)
    assert engine_result.max_s == max(engine_result.run_durations_s)
    # Every worker instance made exactly `runs` (5) full passes over the
    # case-id set (warmup included) -- the warmup happened, it just isn't
    # in run_durations_s / the median.
    total_calls = sum(len(inst.calls) for inst in recorded["httpx"])
    assert total_calls == 5 * len(PRIMARY_CASE_IDS)


def test_single_measured_run_yields_median_equals_min_equals_max():
    recorded: dict[str, list[_FakeSource]] = {}
    result = run_benchmark(
        ["httpx"],
        runs=2,  # 1 warmup + 1 measured -- must not crash on a 1-element sample
        workers=2,
        case_ids=PRIMARY_CASE_IDS,
        throttle=_fast_throttle(),
        build_source_fn=_fake_build_source_fn(recorded),
        measure_rss=False,
    )
    engine_result = result.engines[0]
    assert len(engine_result.run_durations_s) == 1
    assert engine_result.median_s == engine_result.min_s == engine_result.max_s
    assert engine_result.median_s == engine_result.run_durations_s[0]


def test_runs_below_two_raises():
    with pytest.raises(OdysseyError):
        run_benchmark(["httpx"], runs=1, workers=2, case_ids=PRIMARY_CASE_IDS, throttle=_fast_throttle())


def test_empty_case_ids_raises_typed_error_naming_the_file():
    with pytest.raises(OdysseyError) as exc_info:
        run_benchmark(["httpx"], runs=3, workers=2, case_ids=[], throttle=_fast_throttle())
    message = str(exc_info.value)
    assert "benchmark_caseids.json" in message or "case_ids" in message


def test_playwright_replay_raises_naming_d09():
    with pytest.raises(OdysseyError) as exc_info:
        run_benchmark(
            ["playwright"],
            runs=2,
            workers=2,
            replay=True,
            case_ids=PRIMARY_CASE_IDS,
            throttle=_fast_throttle(),
        )
    message = str(exc_info.value).lower()
    assert "playwright" in message
    assert "replay" in message


def test_both_engines_receive_equal_workers_and_identical_case_id_set():
    recorded: dict[str, list[_FakeSource]] = {}
    run_benchmark(
        ["httpx", "playwright"],
        runs=3,
        workers=4,
        case_ids=PRIMARY_CASE_IDS,
        throttle=_fast_throttle(),
        build_source_fn=_fake_build_source_fn(recorded),
        measure_rss=False,
    )
    assert len(recorded["httpx"]) == 4
    assert len(recorded["playwright"]) == 4

    httpx_ids = {cid for inst in recorded["httpx"] for cid in inst.calls}
    playwright_ids = {cid for inst in recorded["playwright"] for cid in inst.calls}
    assert httpx_ids == playwright_ids == set(PRIMARY_CASE_IDS)


def test_engine_result_carries_every_required_field():
    recorded: dict[str, list[_FakeSource]] = {}
    result = run_benchmark(
        ["httpx"],
        runs=3,
        workers=2,
        case_ids=PRIMARY_CASE_IDS,
        throttle=_fast_throttle(),
        build_source_fn=_fake_build_source_fn(recorded),
        measure_rss=False,
    )
    engine_result = result.engines[0]
    assert engine_result.engine == "httpx"
    assert engine_result.workers == 2
    assert engine_result.case_count == len(PRIMARY_CASE_IDS)
    assert engine_result.ms_per_case == pytest.approx(
        (engine_result.median_s / len(PRIMARY_CASE_IDS)) * 1000.0
    )
    assert isinstance(engine_result.peak_rss_mb, NotMeasured)  # measure_rss=False


def test_worker_instances_are_closed_after_each_engine_leg():
    recorded: dict[str, list[_FakeSource]] = {}
    run_benchmark(
        ["httpx"],
        runs=2,
        workers=3,
        case_ids=PRIMARY_CASE_IDS,
        throttle=_fast_throttle(),
        build_source_fn=_fake_build_source_fn(recorded),
        measure_rss=False,
    )
    assert all(inst.closed for inst in recorded["httpx"])


def test_peak_rss_sampling_never_raises_and_is_measured_or_explicitly_not():
    from src.bench.runner import _sample_peak_rss

    for engine in ("httpx", "playwright"):
        value = _sample_peak_rss(engine)
        assert isinstance(value, (float, NotMeasured))
        if isinstance(value, NotMeasured):
            assert value.reason


# -- Task 1: the real harness end to end, offline (proves it is real, not a stub) --


def test_run_benchmark_replay_httpx_runs_for_real_against_committed_fixtures():
    """No fake sources here: the real `build_source("httpx", ...)` +
    `FixtureReplayTransport` + committed `tests/fixtures/happy_path/` set,
    proving `bench --replay` is a genuine, executable harness."""
    result = run_benchmark(
        ["httpx"],
        runs=2,
        workers=2,
        replay=True,
        case_ids=PRIMARY_CASE_IDS,
        throttle=_fast_throttle(),
    )
    assert result.leg == "replay"
    engine_result = result.engines[0]
    assert engine_result.engine == "httpx"
    assert len(engine_result.run_durations_s) == 1
    assert engine_result.median_s >= 0.0
    assert engine_result.case_count == len(PRIMARY_CASE_IDS)


def test_run_benchmark_replay_zero_sockets(monkeypatch):
    """Mirrors Plan 08's zero-socket proof, applied to the benchmark harness
    itself: `socket.socket`/`socket.create_connection` monkeypatched to
    raise, and a full `--replay` run must still complete."""
    import socket

    def _raise(*args: object, **kwargs: object) -> None:
        raise AssertionError("bench --replay must not open a socket")

    monkeypatch.setattr(socket, "socket", _raise)
    monkeypatch.setattr(socket, "create_connection", _raise)

    result = run_benchmark(
        ["httpx"],
        runs=2,
        workers=2,
        replay=True,
        case_ids=PRIMARY_CASE_IDS,
        throttle=_fast_throttle(),
    )
    assert result.engines[0].case_count == len(PRIMARY_CASE_IDS)


def test_default_case_ids_load_the_full_committed_pinned_list():
    """No `case_ids=` override -- exercises `load_benchmark_caseids()`
    directly, proving the default path reads the real committed file."""
    from src.bench.caseids import load_benchmark_caseids

    result = run_benchmark(
        ["httpx"],
        runs=2,
        workers=2,
        replay=True,
        throttle=_fast_throttle(),
    )
    assert result.case_ids == tuple(load_benchmark_caseids())


def test_engine_versions_recorded():
    result = run_benchmark(
        ["httpx"],
        runs=2,
        workers=2,
        replay=True,
        case_ids=PRIMARY_CASE_IDS,
        throttle=_fast_throttle(),
    )
    assert "httpx" in result.engine_versions
    assert "python" in result.engine_versions


def test_throttle_ceiling_recorded_on_result():
    result = run_benchmark(
        ["httpx"],
        runs=2,
        workers=2,
        replay=True,
        case_ids=PRIMARY_CASE_IDS,
        throttle=_fast_throttle(),
    )
    assert result.throttle_rate_per_sec > 0
    assert result.throttle_burst > 0


def test_no_literal_spike_or_recalled_figures_in_bench_source():
    """T-01-19's grep-gate control, asserted directly rather than only via
    an external grep: no spike figure or recalled image size appears as a
    literal anywhere `src/bench/` -- guards this specific file from ever
    regressing that control even if the external grep step is skipped."""
    import re

    from src.bench import runner as runner_module

    source = Path(runner_module.__file__).read_text(encoding="utf-8")
    banned = re.compile(r"\b(3\.87|4\.05|3\.89|1\.44|2\.8x|400MB)\b")
    assert not banned.search(source)




# -- Task 2: report.py / images.py -----------------------------------------


def _engine_result(
    engine: str,
    *,
    median_s: float = 1.0,
    min_s: float | None = None,
    max_s: float | None = None,
    peak_rss_mb: object = 10.0,
    image_size_mb: object = 5.0,
    case_count: int = 3,
    workers: int = 2,
) -> EngineBenchResult:
    return EngineBenchResult(
        engine=engine,
        workers=workers,
        case_count=case_count,
        warmup_duration_s=median_s,
        run_durations_s=(median_s,),
        median_s=median_s,
        min_s=min_s if min_s is not None else median_s,
        max_s=max_s if max_s is not None else median_s,
        ms_per_case=(median_s / case_count) * 1000.0,
        peak_rss_mb=peak_rss_mb,
        image_size_mb=image_size_mb,
    )


def _bench_result(engines: tuple[EngineBenchResult, ...], *, leg: str = "live") -> BenchResult:
    return BenchResult(
        leg=leg,
        run_date="20260718T000000Z",
        case_ids=("1", "2", "3"),
        workers=2,
        throttle_rate_per_sec=4.0,
        throttle_burst=4,
        engine_versions={"python": "3.12.10", "httpx": "0.28.1"},
        engines=engines,
    )


def test_render_table_ties_render_explicit_1_0x():
    from src.bench.report import render_table

    result = _bench_result(
        (_engine_result("httpx", median_s=2.0), _engine_result("playwright", median_s=2.0))
    )
    table = render_table(result)
    assert "1.0x" in table


def test_render_table_not_measured_cell_renders_explicit_marker_never_zero_or_blank():
    from src.bench.report import render_table

    result = _bench_result(
        (
            _engine_result("httpx", peak_rss_mb=NotMeasured("resource unavailable")),
            _engine_result("playwright", image_size_mb=NotMeasured("docker not found")),
        )
    )
    table = render_table(result)
    assert "not measured" in table.lower()
    # No column renders an unmeasured cell as a bare 0.
    for line in table.splitlines():
        if "httpx" in line or "playwright" in line:
            cells = [c.strip() for c in line.strip("|").split("|")]
            assert "0" not in cells
            assert "" not in cells


def test_render_table_replay_leg_carries_qualifier_live_does_not():
    from src.bench.report import render_table

    replay_result = _bench_result((_engine_result("httpx"),), leg="replay")
    live_result = _bench_result((_engine_result("httpx"), _engine_result("playwright")), leg="live")

    replay_table = render_table(replay_result)
    live_table = render_table(live_result)

    assert "parse" in replay_table.lower() and "not the portal" in replay_table.lower()
    assert "not the portal" not in live_table.lower()


def test_render_table_zero_median_ratio_renders_not_computable_not_raises():
    from src.bench.report import render_table

    result = _bench_result(
        (_engine_result("httpx", median_s=0.0), _engine_result("playwright", median_s=0.0))
    )
    table = render_table(result)  # must not raise ZeroDivisionError
    assert "not-computable" in table


def test_render_table_engine_rows_in_fixed_declared_order_regardless_of_run_order():
    from src.bench.report import render_table

    reversed_result = _bench_result((_engine_result("playwright"), _engine_result("httpx")))
    table = render_table(reversed_result)
    assert table.index("httpx") < table.index("playwright")


def test_write_artifact_round_trips_every_raw_run_duration():
    from src.bench.report import write_artifact

    engine_result = EngineBenchResult(
        engine="httpx",
        workers=2,
        case_count=3,
        warmup_duration_s=1.5,
        run_durations_s=(1.1, 1.2, 1.3, 1.05),
        median_s=1.15,
        min_s=1.05,
        max_s=1.3,
        ms_per_case=383.3,
        peak_rss_mb=42.0,
        image_size_mb=NotMeasured("docker not found"),
    )
    result = _bench_result((engine_result,), leg="replay")

    with tempfile.TemporaryDirectory() as tmp:
        path = write_artifact(result, Path(tmp))
        assert path.exists()
        data = json.loads(path.read_text(encoding="utf-8"))

    assert data["leg"] == "replay"
    assert data["workers"] == 2
    assert len(data["engines"]) == 1
    httpx_entry = data["engines"][0]
    assert httpx_entry["run_durations_s"] == [1.1, 1.2, 1.3, 1.05]
    assert httpx_entry["warmup_duration_s"] == 1.5
    assert httpx_entry["median_s"] == 1.15
    assert httpx_entry["image_size_mb"]["measured"] is False
    assert "docker not found" in httpx_entry["image_size_mb"]["reason"]


def test_measure_image_size_returns_not_measured_when_docker_cli_absent(monkeypatch):
    from src.bench import images as bench_images

    monkeypatch.setattr(bench_images.shutil, "which", lambda _name: None)
    result = bench_images.measure_image_size("httpx")
    assert isinstance(result, NotMeasured)
    assert "docker" in result.reason.lower()


def test_measure_image_size_returns_not_measured_when_dockerfile_missing(tmp_path, monkeypatch):
    """Docker CLI present but no Dockerfile at the expected path (Phase 6's
    scope, not yet written in this phase) -- must return `NotMeasured`, not
    raise and not fabricate a size."""
    from src.bench import images as bench_images

    monkeypatch.setattr(bench_images.shutil, "which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(bench_images, "_REPO_ROOT", tmp_path)
    result = bench_images.measure_image_size("httpx")
    assert isinstance(result, NotMeasured)


def test_bench_runner_module_reference():
    # Sanity: the module under test really is src.bench.runner (guards
    # against an accidental import-path typo silently testing nothing).
    assert bench_runner.__name__ == "src.bench.runner"
