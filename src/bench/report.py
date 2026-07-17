"""The comparison table + dated JSON artifact (D-01, D-02, D-05; TRAN-10).

This module renders `BenchResult` (`src/bench/runner.py`) two ways: a
markdown table for a human reviewer (`render_table`), and a dated JSON
artifact for re-derivability (`write_artifact`). Both share one rule --
**no number in either output exists in this module's source as a literal.**
Every figure comes from the `BenchResult` object passed in, which itself
came from a real `run_benchmark()` call.

**Ties render an explicit `1.0x`, never an omitted comparison (D-03's own
truth).** When both engines' medians happen to be equal, the honest
statement is "no measured difference this run" -- rendering nothing, or
raising a divide-by-zero, would both misrepresent that as either "not
compared" or "broken", when it is neither.

**Not-measured cells render an explicit marker -- never `0`, never
blank.** T-01-19/T-01-20's whole point: a gap must never be mistaken for a
measurement. `_fmt_measured` is the single formatting choke point every
numeric cell in `render_table` passes through, so this rule cannot be
missed for one column and applied to another by accident.

**The replay qualifier is attached to the table itself (D-02), not only to
surrounding prose.** Tables get screenshotted and copy-pasted independently
of whatever document they were rendered inside; the parse-plus-IO-not-the-
portal caveat has to travel with the number or it becomes a liability
(CONTEXT.md's own phrase) rather than an asset.

**Engine rows render in `ENGINE_ORDER` (runner.py's fixed, declared order),
never in whatever order `run_benchmark`'s caller happened to list
engines.** A table that reordered itself based on which engine finished
first would be a worse table to screenshot -- the whole point of a fixed
order is that the table reads the same on every run.
"""

from __future__ import annotations

import json
from pathlib import Path

from src.bench.runner import ENGINE_ORDER, BenchResult, EngineBenchResult, NotMeasured

__all__ = ["render_table", "write_artifact"]

_REPLAY_QUALIFIER = (
    "> **Replay leg -- parse + IO only, not the portal.** Every number above was "
    "produced by parsing committed fixture HTML through the real "
    "`HttpxOdysseySource` code path with zero network access. It measures this "
    "machine's parse+IO speed, not `odyssey.mctx.org` -- see `bench --live`'s table "
    "for a portal-measured number."
)

# The engine the "Speedup" column compares every other row against -- the
# engine this project's Core Value is about *replacing*. Playwright's own
# row always reads "1.0x (baseline)"; httpx's row is expressed relative to
# it, mirroring `spike_sessions.py`'s own `a/b`-ratio reporting style.
_BASELINE_ENGINE = "playwright"


def _ordered_engines(result: BenchResult) -> list[EngineBenchResult]:
    order_index = {name: i for i, name in enumerate(ENGINE_ORDER)}
    return sorted(result.engines, key=lambda e: order_index.get(e.engine, len(ENGINE_ORDER)))


def _fmt_measured(value: float | NotMeasured, unit: str, digits: int = 2) -> str:
    """The single formatting choke point for every measured/not-measured cell.

    Never `0` and never a blank string for an unmeasured value -- always the
    explicit marker with its reason attached.
    """
    if isinstance(value, NotMeasured):
        return f"not measured ({value.reason})"
    return f"{value:.{digits}f}{unit}"


def _fmt_seconds(value: float) -> str:
    return f"{value:.2f}s"


def _ratio_cell(baseline_median_s: float, this_median_s: float) -> str:
    """`baseline / this` as an `Nx` string, or `not-computable` on a zero
    median (impossible in a real run, possible in a test) -- never a raised
    `ZeroDivisionError`."""
    if baseline_median_s == 0 or this_median_s == 0:
        return "not-computable"
    if baseline_median_s == this_median_s:
        return "1.0x"
    return f"{baseline_median_s / this_median_s:.1f}x"


def render_table(result: BenchResult) -> str:
    """Render `result` as a markdown comparison table.

    See module docstring for the rules governing ties, not-measured cells,
    the replay qualifier, and engine row order. Returns a single string
    ending in a trailing newline.
    """
    engines = _ordered_engines(result)
    lines: list[str] = []
    lines.append(f"## Benchmark Results -- {result.leg.upper()} leg")
    lines.append("")
    lines.append(f"- **Run date:** {result.run_date}")
    lines.append(
        f"- **Case set:** {len(result.case_ids)} pinned CaseIDs "
        "(`tests/fixtures/benchmark_caseids.json`)"
    )
    lines.append(
        f"- **Workers:** {result.workers} (the measured configuration -- not "
        "extrapolated above 8; see `01-RECON.md` Concurrency Ceiling)"
    )
    lines.append(
        f"- **Throttle ceiling:** {result.throttle_rate_per_sec:.1f} req/s, burst "
        f"{result.throttle_burst} (`ODYSSEY_RATE_PER_SEC`, applied identically to "
        "every engine)"
    )
    lines.append(
        "- **Engine versions:** "
        + ", ".join(f"{name}={version}" for name, version in sorted(result.engine_versions.items()))
    )
    lines.append("")

    baseline = next((e for e in engines if e.engine == _BASELINE_ENGINE), None)
    show_ratio = len(engines) >= 2

    header = ["Engine", "Median", "Min-Max", "ms/case", "Peak RSS", "Image Size"]
    if show_ratio:
        header.append(f"Speedup vs {_BASELINE_ENGINE}")
    lines.append("| " + " | ".join(header) + " |")
    lines.append("|" + "|".join(["---"] * len(header)) + "|")

    for engine_result in engines:
        row = [
            engine_result.engine,
            _fmt_seconds(engine_result.median_s),
            f"{_fmt_seconds(engine_result.min_s)}-{_fmt_seconds(engine_result.max_s)}",
            f"{engine_result.ms_per_case:.0f} ms",
            _fmt_measured(engine_result.peak_rss_mb, " MB"),
            _fmt_measured(engine_result.image_size_mb, " MB"),
        ]
        if show_ratio:
            if baseline is None:
                row.append("not-computable")
            elif engine_result.engine == baseline.engine:
                row.append("1.0x (baseline)")
            else:
                row.append(_ratio_cell(baseline.median_s, engine_result.median_s))
        lines.append("| " + " | ".join(row) + " |")

    if result.leg == "replay":
        lines.append("")
        lines.append(_REPLAY_QUALIFIER)

    return "\n".join(lines) + "\n"


def _jsonable(value: float | NotMeasured) -> object:
    if isinstance(value, NotMeasured):
        return {"measured": False, "reason": value.reason}
    return value


def _engine_to_dict(engine_result: EngineBenchResult) -> dict:
    return {
        "engine": engine_result.engine,
        "workers": engine_result.workers,
        "case_count": engine_result.case_count,
        "warmup_duration_s": engine_result.warmup_duration_s,
        "run_durations_s": list(engine_result.run_durations_s),
        "median_s": engine_result.median_s,
        "min_s": engine_result.min_s,
        "max_s": engine_result.max_s,
        "ms_per_case": engine_result.ms_per_case,
        "peak_rss_mb": _jsonable(engine_result.peak_rss_mb),
        "image_size_mb": _jsonable(engine_result.image_size_mb),
    }


def _result_to_dict(result: BenchResult) -> dict:
    return {
        "leg": result.leg,
        "run_date": result.run_date,
        "case_ids": list(result.case_ids),
        "workers": result.workers,
        "throttle_rate_per_sec": result.throttle_rate_per_sec,
        "throttle_burst": result.throttle_burst,
        "engine_versions": dict(result.engine_versions),
        "engines": [_engine_to_dict(e) for e in _ordered_engines(result)],
    }


def write_artifact(result: BenchResult, directory: Path) -> Path:
    """Write `result` as the dated JSON artifact D-02 requires, under `directory`.

    Every raw run duration is present (not just the median -- T-01-19's
    re-derivability control), alongside the medians/min-max, the case set,
    worker count, throttle ceiling, engine versions, run date, and leg. The
    filename embeds the run timestamp and leg so successive runs accumulate
    rather than overwrite, and sorts chronologically
    (`sorted(glob.glob(...))[-1]` picks the most recent run).
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{result.run_date}-{result.leg}.json"
    path.write_text(json.dumps(_result_to_dict(result), indent=2), encoding="utf-8")
    return path
