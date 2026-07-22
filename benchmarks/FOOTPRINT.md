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

## Peak RSS

`src/bench/runner.py::_sample_peak_rss` prefers POSIX's `resource` module
(`RUSAGE_SELF`, `RUSAGE_CHILDREN` for Playwright) and falls back to `psutil`
where `resource` doesn't exist. This dev machine is Windows — neither path
is available there (confirmed by the two committed live/replay artifacts
above, both recording `not measured ('resource' module unavailable on this
platform (win32) and psutil is not installed)`). The measurement below runs
instead **inside a Linux container**, on the compose network, where
`resource` genuinely is available.

| Profile | Measured Peak RSS | Command |
|---|---|---|
| httpx | **35.77 MB** | `MSYS_NO_PATHCONV=1 docker compose run --rm -v "//c/Users/James/Desktop/Projects/redis-scrape-assessment/tests/fixtures/benchmark_caseids.json:/app/tests/fixtures/benchmark_caseids.json:ro" worker python -m src.bench.runner --replay --out-dir /tmp/bench` |
| playwright | not measured — see reason below | — |

This is **the containerized Linux figure, not a host figure** — the number
comes from `RUSAGE_SELF.ru_maxrss` sampled inside the running `worker`
service's own container (`Dockerfile`'s `python:3.12-slim` base), over the
same `--replay` leg as the image-size measurement above. The one-off
`docker compose run --rm` bind-mounts `tests/fixtures/benchmark_caseids.json`
in addition to the service's own `tests/fixtures/happy_path` mount (the
compose file mounts only the fixture subtree the long-lived `worker`
service needs, not the pinned-CaseID file `load_benchmark_caseids()` also
requires for this ad-hoc invocation), and writes its dated artifact to
`/tmp/bench` inside the ephemeral container — never `benchmarks/` on the
host — so it cannot collide with a committed host artifact. The run
completed cleanly with no `NotMeasured` value, so no workaround was needed
for the httpx leg.

**The browser profile's peak RSS is not measured, for two named reasons
(D-05):**

1. **The source factory rejects this combination by design.**
   `src/sources/odyssey/factory.py::build_source` raises a typed
   `OdysseyError` when `engine="playwright"` is combined with a `transport=`
   (the replay seam) — Playwright needs a real URL to `page.goto()`, and
   there is no seam at which a fixture could be injected into a browser
   navigation (D-09). There is no way to drive the browser engine offline
   inside this container to sample its RSS.
2. **No portal egress exists in this environment.** The live leg (the only
   way to drive Playwright without a replay transport) requires US/VPN
   egress to `odyssey.mctx.org`, which this dev/CI environment does not
   have (the same constraint that has kept the live engine-comparison leg
   itself un-re-runnable since `20260717T163207Z`).

Per this plan's own prohibition, no bespoke RSS-sampling harness was built
to fill this cell — that would be a new measurement of a different thing,
presented in a column of benchmark numbers. The gap is recorded exactly as
the shortfall it is.

<!-- gsd:write-continue -->
