# FOOTPRINT — Container Size, Peak RSS, Cold-Start (OPS-10, D-01/D-43/D-44)

The single source `06-09`'s README benchmark table may quote for the
footprint and cold-start columns. Every numeric figure below is accompanied
by the exact command that produced it. Every cell that could not be measured
in this environment carries a named reason instead of a number — never a
blank, never a guess (D-05).

## Image Size

Both images derive from the same base image (`python:3.12-slim`), the same
`WORKDIR`, and the same `COPY` set (`pyproject.toml`, `src/`, `migrations/`).
`Dockerfile.playwright`'s only differences are `pip install ".[dev]"` (the
dev extra that pulls Playwright) instead of `pip install "."`, plus
`playwright install --with-deps chromium`. The size delta below is therefore
attributable to the browser dependency and its system libraries alone, not
to a different base image or a broader `COPY` set.

| Profile | Dockerfile | Measured Size | Command |
|---|---|---|---|
| httpx | `Dockerfile` | **71.56 MB** | `python -m src.bench.runner --replay --images --out-dir benchmarks` |
| playwright | `Dockerfile.playwright` | **550.82 MB** | `python -c "from src.bench.images import measure_image_size; print(measure_image_size('playwright'))"` |

Both figures come from `docker image inspect --format '{{.Size}}'` against a
freshly-built tag (`odyssey-bench-httpx` / `odyssey-bench-playwright`), via
`src/bench/images.py::measure_image_size` — never estimated, never
hardcoded. The browser image is **7.7x** the lean image's size, entirely
attributable to Chromium and its system libraries (per the shared-base note
above).

The httpx figure was produced as a side effect of a `--replay --images` run
(`bench --replay`'s default engine list is httpx-only, D-09 — Playwright
cannot ride a replay transport), which also wrote a dated artifact pair:
`benchmarks/20260722T104201Z-replay.json` / `.md`. Those are committed as
produced alongside this file. The playwright figure required a direct call
to `measure_image_size('playwright')` since no replay run ever measures that
engine.

### Committed engine-comparison figures (quoted, not re-run)

The wall-clock (live-portal) engine comparison is quoted here from
`benchmarks/20260717T163207Z-live.md`, cited by filename. D-02/D-26 forbid
re-running a benchmark leg to obtain a better number — the figures below are
exactly what that committed artifact already shows, unchanged:

| Engine | Median | Min-Max | ms/case | Speedup vs playwright |
|---|---|---|---|---|
| httpx | 2.75s | 2.70s-2.81s | 250 ms | 1.1x |
| playwright | 2.96s | 2.83s-3.15s | 269 ms | 1.0x (baseline) |

(Run date `20260717T163207Z`, 11 pinned CaseIDs, 8 workers, 4.0 req/s
throttle ceiling — see the source artifact for full detail. **Not re-run for
this record.**)

<!-- gsd:write-continue -->
