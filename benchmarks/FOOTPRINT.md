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

## Cold Start (D-43, D-44)

**These figures are recorded as evidence, not enforced as a pass/fail
gate** — build time depends on the reviewer's own machine and network in
ways this project does not control (D-44).

**Measuring host:**

| | |
|---|---|
| OS | Windows 11 Home, build 10.0.26200 |
| CPU | 12 logical processors (1 physical package) |
| RAM | 15,658 MB (~15.3 GiB / commonly-advertised 16 GB) |

### First run (including build)

```
docker compose down -v
docker rmi redis-scrape-assessment-demo-seed:latest redis-scrape-assessment-migrate:latest \
  redis-scrape-assessment-reaper:latest redis-scrape-assessment-api:latest \
  redis-scrape-assessment-consumer:latest redis-scrape-assessment-worker:latest \
  redis-scrape-assessment-frontend:latest
docker compose up -d --build --wait --wait-timeout 600
```

| Measurement | Elapsed from `up` start |
|---|---|
| Full stack reports healthy/running (`up --wait` returns) | **31s** |
| Dashboard first answers on the published front-door port (`:8080`) | **~30s** (nginx's own startup log line, `frontend` container `StartedAt`) |
| Boot seeder (`demo-seed`) reaches a terminal state (exit 0) | **45s** (`docker inspect`'s `State.FinishedAt` minus the timed command's start) |

### Subsequent run ("thereafter")

```
docker compose down
docker compose up -d --wait --wait-timeout 600
```

| Measurement | Elapsed from `up` start |
|---|---|
| Full stack reports healthy/running (`up --wait` returns) | **22s** |

`demo-seed` correctly no-op'd on this run (`"demo data already present, submitting nothing (D-10)"`, `completed_jobs: 2`) — the named `postgres_data` volume was not removed for this leg, matching D-13's persistence contract.

### Honest caveat on what "cold" measured here

Per D-43's own text, removing this project's *tagged output images*
(`redis-scrape-assessment-*`) is what was done before the first-run timing
— and it is genuinely sufficient to catch a stale-layer-reliance bug,
which is D-43's stated purpose. It is **not**, however, a from-scratch
build on a machine with an empty Docker cache: this dev machine has built
these same Dockerfiles dozens of times across Phases 1–6, so Docker's
BuildKit layer cache and the underlying base-image layers were still warm.
The build log for the first run shows every base-image resolution
completing in 0.1–2.0s with no visible layer download, and the `RUN pip
install`/`RUN npm ci`/`RUN npm run build` steps all reported `CACHED`
rather than re-executing. Checking `docker images` for `python:3.12-slim`,
`node:22-alpine`, and `nginx:1.27-alpine` by name shows none tagged
locally (BuildKit's own cache store, not the classic image list, is what
served them) — consistent with a fully warm cache, not a fresh pull.

A reviewer's genuinely first-ever `docker compose up` on a clean machine
will pay real network + install time this measurement did not capture:
pulling `python:3.12-slim`, `node:22-alpine`, `nginx:1.27-alpine`,
`postgres:16-alpine`, and `redis:8-alpine` from the registry, plus a cold
`pip install`/`npm ci` with no local package cache. `postgres:16-alpine`
and `redis:8-alpine` were independently confirmed already present in this
machine's classic image list before this run (from unrelated projects on
this machine), so even a from-scratch clone here would not pay for those
two. The 31s/22s figures above should be read as "rebuild-only" timings on
a machine with a warm Docker build cache, not as a stranger's very first
run — which is exactly why D-44 treats this as disclosed evidence, not a
gate.

### Acceptance lines (captured against the first-run/cold stack, before the warm-run teardown)

| # | Check | Result |
|---|---|---|
| 1 | Migration one-shot (`migrate`) reached exit code 0 | **PASS** (`docker compose ps -a`: `migrate exited exit=0`) |
| 2 | Boot seeder (`demo-seed`) reached exit code 0 | **PASS** (`docker compose ps -a`: `demo-seed exited exit=0`) |
| 3 | Two runs visible via the run-history endpoint through the front door | **PASS** — `curl -s http://localhost:8080/api/token` (auth) then `GET http://localhost:8080/api/jobs`: `"total": 2`, `job_id: 1` (`cases_found: 10`) and `job_id: 2` (`cases_found: 0`), both `status: "completed"`, `engine: "httpx-replay"` |
| 4 | The CRM CSV export returns its header row plus at least one data row | **PASS** — `GET http://localhost:8080/api/cases.csv` through the front door: 1 header row + 10 data rows (`wc -l` = 11) |
| 5 | The API is not reachable on any directly published host port | **PASS** — `curl --max-time 3 http://localhost:8000/healthz` failed to connect (curl exit 7, "Failed to connect" — `api`'s own `ports:` publication was removed entirely, D-09; it is reachable only through nginx's `/api` proxy on `:8080`) |

All five acceptance lines read pass.
