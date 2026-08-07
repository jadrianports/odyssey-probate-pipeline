# odyssey-probate-pipeline

[![CI](https://github.com/jadrianports/odyssey-probate-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/jadrianports/odyssey-probate-pipeline/actions/workflows/ci.yml)

A containerized, queue-driven ETL service that discovers probate cases from a county Odyssey portal, enriches them from a property-appraisal API, stores them in Postgres, and exports a CRM-ready CSV.

![Odyssey operator dashboard: a fixture-replay scrape running, showing the live SSE progress bar and the honest replay-mode disclosure](assets/dashboard.png)

## Benchmark

| Engine | Median Wall Clock | ms/case | Image Size | Peak RSS |
|---|---|---|---|---|
| httpx | 2.75s | 250 ms | 71.56 MB | 35.77 MB |
| playwright | 2.96s | 269 ms | 550.82 MB | not measured — Playwright cannot run under fixture replay (the source factory rejects `engine="playwright"` combined with a replay transport, D-09) and this environment has no US/VPN egress to sample it live |

Wall-clock and ms/case figures are quoted, unchanged, from the committed live-portal run [`benchmarks/20260717T163207Z-live.md`](benchmarks/20260717T163207Z-live.md) (11 pinned CaseIDs, 8 workers, run once on 2026-07-17). Image size and peak RSS are quoted from [`benchmarks/FOOTPRINT.md`](benchmarks/FOOTPRINT.md), with each figure's exact producing command recorded there.

**What this table does and does not show.** The wall-clock delta between the two engines is small — 1.1x, not the headline. The real claim this project makes is about *footprint*, not speed: removing the browser dependency shrinks the shipped image by 7.7x and its peak memory by a proportional margin. The live wall-clock comparison was run once, on a specific date, on a specific machine — it is not re-run on demand (see the Methodology section below for why).

## Live Evidence

A real run against the live county portal on 2026-07-27 — not a fixture replay — discovered **212 cases** across two dashboard jobs (`06/01/2026`–`06/15/2026` and `06/16/2026`–`06/30/2026`, a session-authorization finding the report below explains). **212/212 work items done, 0 failed. 147/212 probate.** MCAD enrichment hit-rate **61/100 = 0.6100** — a floor on lookup success, not a measurement of true MCAD coverage, since a failed MCAD call and a genuine no-match are indistinguishable after the fact. Total wall-clock across both jobs: **127.692s**.

- The full run report — headline figures, per-job breakdown, recomputed field completeness, and the lifted friction log: [`benchmarks/20260803T202311Z-evidence.md`](benchmarks/20260803T202311Z-evidence.md)
- The anonymized harvest CSV — all 212 rows of the run above, with names, addresses, and dates of death replaced by this project's own anonymizer; the 212 cases themselves are real, public probate cases: [`benchmarks/20260803T201139Z-anonymized.csv`](benchmarks/20260803T201139Z-anonymized.csv)
- The live session-topology benchmark leg: [`benchmarks/20260728T002806Z-session-topology-live.md`](benchmarks/20260728T002806Z-session-topology-live.md) — at `n=13` this measured **1.15x** against the same **2.0x** modeled floor the Methodology note below discusses; a first attempt at `n=8` measured **0.77x** (shared faster) because it ran exactly one item per worker, capturing session-establishment cost rather than concurrent throughput, not throughput itself — both are committed, and the artifact's own sizing rationale explains the gap in full.

Where the real, un-anonymized data behind these numbers lives is covered in [Data & privacy](#data--privacy) below.

## Quickstart

```bash
git clone https://github.com/jadrianports/odyssey-probate-pipeline.git
cd odyssey-probate-pipeline
docker compose up -d --build --wait
```

Open **http://localhost:8080**. No `.env` file, no VPN, and no portal access are required — the stack runs in fixture-replay mode by default (`REPLAY=true`), so the **Runs** tab is already populated with two completed runs by the time you look at it. (The Dashboard landing page shows *live* progress only — it reads "No runs yet" until you start a scrape of your own; the two seeded runs live under **Runs**.)

Log in with either demo account (both declared in [`.env.example`](.env.example)):

- **`admin` / `admin`** — can submit a new scrape and requeue a failed item.
- **`viewer` / `viewer`** — read-only. **Try logging in as this account too** — every admin-only control (submit, requeue) is disabled for it, and that role separation is real backend work (JWT + RBAC) that is otherwise easy to miss just by looking at the admin view.

To reset to a completely empty stack (including the Postgres volume, so the boot seeder runs again from scratch):

```bash
docker compose down -v
```

Measured on this project's own dev machine (Windows 11, 12 logical processors, ~15.3 GiB RAM; full spec and caveats in [`benchmarks/FOOTPRINT.md`](benchmarks/FOOTPRINT.md)): the full stack reported healthy in **~31s** on a rebuild-from-clean-images run, and **~22s** on a subsequent `up`. These are evidence, not a promise — a genuinely first-ever pull on a stranger's machine will pay real registry and install time this measurement's warm build cache did not capture.

## Provenance

This rebuilds a working single-file production scraper originally written for a real client whose CRM CSV output format must still be honored byte for byte. That constraint is not self-imposed: the golden-file parity test and the normalized-schema fix below both exist because a real downstream consumer already depends on this exact CSV shape.

## Architecture

```mermaid
flowchart LR
    Browser["Reviewer's browser"] -->|":8080"| Nginx["nginx (front door)"]
    Nginx -->|"static bundle"| Browser
    Nginx -->|"/api/*"| API["FastAPI"]
    API -->|"SSE progress"| Browser
    API -->|"CSV export (GET /cases.csv)"| Browser
    API -->|"XADD jobs:discover"| RedisQ[("Redis Streams: jobs:discover")]
    RedisQ -->|"XREADGROUP"| Consumer["consumer (discoverer)"]
    Consumer -->|"seeds work_items"| Postgres[("Postgres")]
    RedisQ -->|"token bucket + dedup set"| Workers["worker pool (ThreadPoolExecutor)"]
    Workers -->|"FOR UPDATE SKIP LOCKED claim"| Postgres
    Workers -->|"upsert cases + parties"| Postgres
    Postgres --> MV[["crm_export materialized view"]]
    MV -->|"REFRESH CONCURRENTLY at job completion"| API
    Workers -->|"XADD webhooks:deliver"| RedisH[("Redis Streams: webhooks:deliver")]
    RedisH -->|"XREADGROUP"| WebhookConsumer["API webhook consumer"]
    WebhookConsumer -->|"POST"| N8N["n8n (WEBHOOK_URL, optional)"]
```

A few of the deliberate engineering choices a reviewer will look for: raw SQL over a hand-rolled `psycopg_pool` connection pool, no ORM anywhere; a Redis **Stream** with a Pending Entries List (not a plain list) so a crashed worker never silently loses an in-flight item; a Lua-scripted token bucket (not a two-command `INCR`/`EXPIRE` counter) for the rate limiter, so a crash mid-update can never leave it permanently stuck; and one `httpx` session per worker thread, because the portal holds a per-session writer lock that measured exactly 1.0x speedup when threads shared one session.

## How the demo works, and what it is replaying

The offline demo replays committed, scrubbed fixtures over a fixed date range (`06/01/2026`–`06/30/2026`, the range [`/healthz`](src/api/health.py) also reports back). That yields two runs and roughly **10 cases total** — the offline ceiling, not a representative sample. A live run against the real portal returns far more from a single page: this project's own pre-build reconnaissance against the live portal measured **200 case rows, 138 of them probate, from one search page, in 3.87 seconds**, before any browser-free code was written. No additional fixtures were synthesized to make the offline demo's case count look bigger — doing so would add PII surface and repository weight for a purely cosmetic benefit.

Run history labels replayed runs distinctly from live fetches — every run seeded by this demo records its engine as `httpx-replay`, never a bare `httpx`, so the sub-second durations you see in the dashboard are honestly fixture reads, not portal fetches, and cannot be mistaken for a live-engine timing.

## Running the browser profile

The default `docker compose up` never builds or starts a Playwright container — the lean image never pays for a browser it doesn't use. To build and run the browser-based control group that produced this README's `playwright` benchmark row:

```bash
docker compose --profile playwright up playwright-bench
```

This builds `Dockerfile.playwright` (the same base image plus the `dev` extra and a Chromium install) and runs the offline-safe replay leg by default. Activating the profile is the only way this image is ever built; it is excluded from a bare `up` by `profiles: [playwright]` in `docker-compose.yml`.

## n8n interop

n8n ships as an **optional, profile-gated compose service** — it never starts as part of a bare `docker compose up` (WBHK-05's safe-default posture is unaffected). Start it explicitly:

```bash
docker compose --profile n8n up
```

This pulls the official image pinned to `n8nio/n8n:1.123.67` (never `latest`, so the loop stays reproducible) and gives it its own isolated environment block — `WEBHOOK_SECRET`, `WEBHOOK_SECRET_PREVIOUS`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, and `NODE_FUNCTION_ALLOW_BUILTIN=crypto` (least-privilege, so the Verify Signature Code node's `require('crypto')` resolves). **`WEBHOOK_URL` is set on the `api` service only, never on `n8n`** — it is a reserved n8n environment variable (n8n's own public webhook base URL) with an unrelated meaning, so the two services' environment blocks are kept fully separate rather than shared or YAML-anchored together.

A committed, importable workflow lives at [`n8n/odyssey-completion-webhook.json`](n8n/odyssey-completion-webhook.json). It now runs the full **scheduled-and-signed loop** on one canvas, two triggers:

- **Webhook branch** — verifies the `X-Odyssey-Signature` header in raw-body mode (a Code node computing the HMAC over the exact signed bytes, never a reparsed/re-serialized body), then routes by event type to either the run summary or the drift alert (see "Verifying webhook signatures" below).
- **Schedule branch** — a daily Schedule Trigger mints a bearer token via `POST /token` (the seeded `admin` account) and calls `POST /jobs` with a rolling 7-day-overlap date window, exercising the same completion webhook the Webhook branch verifies.

To wire it up:

1. `docker compose --profile n8n up`, then open **http://localhost:5678**.
2. **Import from File** and select `n8n/odyssey-completion-webhook.json`.
3. The workflow imports **deactivated on purpose** (D-19) — an auto-firing `POST /jobs` on import would violate this project's politeness constraint the moment `REPLAY=false`. Review the canvas, then activate it deliberately (the **Active** toggle) once you're ready to let the schedule branch run.
4. Copy the **Webhook** node's Production URL (e.g. `http://localhost:5678/webhook/odyssey-job-completion`) and set it as the `api` service's `WEBHOOK_URL` — inside the compose network this is `http://n8n:5678/webhook/odyssey-job-completion` — then restart with `docker compose up -d api` so the webhook consumer picks up the new destination.
5. Submit a job (as `admin`, from the dashboard, or let the Schedule branch fire on its own once activated) and let it finish.
6. In n8n's execution log, confirm the Webhook branch's run populated `job_id`, `status`, `engine`, `duration`, `counts`, and `reported_vs_collected`, and that a Schedule-branch execution successfully minted a token and posted to `/jobs`.

Two things worth knowing before you look at the imported canvas: the delivered payload arrives **flat and fully stringified** — `counts` and `reported_vs_collected` are strings, not nested objects, because the producer (`src/realtime/publisher.py::xadd_webhook_event`) stringifies every field before it reaches the Redis Stream that `src/webhook/consumer.py` reads from; and a failed verification (bad signature, or a stale timestamp outside the 300s replay window) makes the Code node **throw** — the execution shows red in n8n's own list and the downstream Set node never touches unverified data. `WEBHOOK_URL` unset on `api` is still a documented, logged no-op — nothing breaks without it.

CI stays default-profile-only — no n8n container runs in the CI gate. The loop is validated by [`tests/test_n8n_workflow_json.py`](tests/test_n8n_workflow_json.py)'s structural/expression contract test plus a documented manual end-to-end walkthrough (the same evidence pattern used for this README's browser-vs-httpx benchmark's live leg).

## Verifying webhook signatures

Every completion webhook carries an `X-Odyssey-Signature` header shaped like `t=<unix-seconds>,v1=<hex-hmac-sha256>`. During a secret rotation window (see below) a second `v1=` entry appears, signed with the previous secret, so a consumer holding either secret verifies.

The recipe below is stdlib-only Python (`hmac`/`hashlib`/`time`, zero dependencies) and is behaviourally equivalent to `src/webhook/signing.py::verify()` -- same header shape, same signed string, same 300s window, same constant-time compare, and the same fail-closed answer on every malformed header. That equivalence is not a claim you have to take on trust: `tests/test_webhook_signing.py` extracts this exact code block out of this README, executes it, and asserts it returns the same value as `verify()` across a table of well-formed *and* malformed inputs -- so if the snippet and the implementation ever diverge, CI fails. It also asserts against the same worked test vector shown below.

(The two are not byte-identical: `verify()` additionally takes a caller-supplied secret list, to verify a dual-signed header during a rotation window, and an injectable `now` for testing. The snippet is the single-secret consumer case.)

```python
import hmac
import hashlib
import time

REPLAY_WINDOW_SECONDS = 300

MAX_TIMESTAMP_DIGITS = 20  # keeps int() clear of CPython's 4300-digit limit

def verify_webhook(header: str, raw_body: bytes, secret: str) -> bool:
    timestamp_value = None
    candidates = []
    for part in header.split(","):
        key, _, value = part.partition("=")
        if key == "t" and timestamp_value is None:
            timestamp_value = value
        elif key == "v1":
            candidates.append(value)

    # Fail closed on anything malformed -- this endpoint is unauthenticated, so
    # a bad header must return False, never raise. str.isdigit() alone is not
    # enough: it accepts "2"/"(1)"-style unicode numerics that int() rejects.
    if timestamp_value is None or not candidates:
        return False
    if not (timestamp_value.isascii() and timestamp_value.isdigit()):
        return False
    if len(timestamp_value) > MAX_TIMESTAMP_DIGITS:
        return False

    timestamp = int(timestamp_value)
    if abs(int(time.time()) - timestamp) > REPLAY_WINDOW_SECONDS:
        return False
    signed_string = f"{timestamp}.".encode() + raw_body
    expected = hmac.new(secret.encode(), signed_string, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, candidate) for candidate in candidates)
```

Worked test vector (also this repo's own `tests/test_webhook_signing.py` fixture -- `_sign` in `src/webhook/signing.py` computes the same digest):

```
secret    = "whsec_test_dead_beef"
timestamp = 1700000000
body      = b'{"job_id":"1","status":"completed"}'
header    = "t=1700000000,v1=153212d7e318a8fb48650ac8242de7c358575bf03dec86e1837b3e3b8f044c43"
```

The digest above is what `hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()` produces for this exact secret/timestamp/body -- copy-paste it into a REPL to confirm. Calling `verify_webhook(header, body, secret)` verbatim against this fixed, deliberately-old `timestamp` will correctly return `False` today: it is well outside the 300-second replay window, which is the point -- a genuine, real-time delivery signs with `int(time.time())` at send time and lands well inside the window.

Note the 300-second window above is the **verifier's** (consumer-side) constant -- adjust it to taste; the sender does not enforce it.

### Rotating the webhook secret

1. Move the current value into `WEBHOOK_SECRET_PREVIOUS` and set the new value in `WEBHOOK_SECRET`. The sender now dual-signs every delivery -- the header carries two `v1=` entries, current secret first.
2. Consumers switch to the new secret at their own pace: either secret verifies while the window is open.
3. Once every consumer has switched, unset `WEBHOOK_SECRET_PREVIOUS` to close the window -- deliveries go back to a single `v1=` entry.

### Two payload families, one verification recipe

Two event types now ride this same signed mechanism: the completion event shown above, and a drift alert from the parse-drift canary (below). Verification is byte-identical for both -- same `X-Odyssey-Signature` header, same signing over the same exact bytes, same 300-second replay window. The event type is a routing value read only *after* verification succeeds; it is never a factor in the signature check itself.

The drift alert's payload, produced by `build_drift_alert_payload()` (`src/realtime/publisher.py`):

| Field | Wire type | Meaning |
| --- | --- | --- |
| `event` | string, literal `"drift"` | the discriminator the n8n canvas switches on |
| `run_at` | string (ISO 8601) | when the canary run that raised the alert started |
| `exit_code` | string (int) | the canary's own exit code (`2` = drift) |
| `failed_checks` | string (JSON array) | named search-form fields that failed presence |
| `absent_fields` | string (JSON array) | load-bearing fields absent across the pinned set |
| `affected_count` | string (int) | number of distinct CaseIDs implicated |
| `pinned_count` | string (int) | size of the pinned CaseID set the run checked |
| `affected_case_ids` | string (JSON array) | the implicated CaseIDs themselves |

Redis Streams are flat string-to-string, so every field above arrives as a string regardless of its logical type -- the same wire behavior the completion payload's `counts` and `reported_vs_collected` fields already have. The three list-valued fields (`failed_checks`, `absent_fields`, `affected_case_ids`) are additionally JSON-encoded arrays: parse each with `json.loads` (or `JSON.parse` in the n8n canvas) before indexing into it. A comma-joined string was considered and rejected for this shape -- it cannot unambiguously distinguish an empty list from a single-element one.

The completion payload above is unchanged and carries no `event` field at all, so a consumer that treats "not the drift literal" as completion is correct today and stays forward-compatible if a third event type is ever added.

## Parse-drift canary

`tools/parse_drift_canary.py` fetches a pinned CaseID set through the shared token bucket, runs the existing parser unchanged, and exits `0` / `2` / `3` for clean / drift / inconclusive — never conflating "could not reach the portal" with "checked and clean". Run it offline, with no VPN and no Redis, against a committed fixture:

```bash
python tools/parse_drift_canary.py --detail-fixture tests/fixtures/scenarios/parser_drift_detail.html --json-only
```

With VPN egress up, the bare `python tools/parse_drift_canary.py` runs a full live check against the real portal. It is a host-run tool, so it reaches Redis on the demo stack's *published* port, not the container-internal one: it defaults to `redis://localhost:${REDIS_PORT}/0`, reading the same `REDIS_PORT` (default `6380`) this repo's own `docker-compose.yml` and `.env.example` already define — no `REDIS_URL=` prefix needed against a bare `docker compose up`. If the shared token bucket is unreachable (Redis down, wrong port), the live run exits `3` (inconclusive) with a named reason rather than a traceback — a run that can't check is never reported as clean or drift.

The full operator runbook — what each exit code means, how to confirm a drift verdict is real, how to fix and re-verify, and the inconclusive trap — lives in `tools/parse_drift_canary.py`'s own module docstring, right next to the code it describes.

## Development and tests

Full gate (what CI runs):

```bash
pytest tests/ -q -m "not live and not timing_sensitive"
```

Infra-free quick subset (no Postgres or Redis required):

```bash
pytest tests/ -q -m "not live and not timing_sensitive and not requires_postgres and not requires_redis"
```

The suite provisions its own Postgres database (`odyssey_test`, not the demo stack's `odyssey` database) and its own Redis logical database (`redis://localhost:6380/15`, not `/0`), so running `pytest` never disturbs a running demo stack's seeded jobs or cases. One benchmark test (`tests/test_session_bench.py`'s speedup-floor assertion) is registered `timing_sensitive` and deselected in CI, because a shared CI runner is a loaded machine and that test has repeatedly measured below its own floor under load — it is not weakened; it still reliably clears its 2.0x floor at 2.6–2.8x on a quiet machine, and the untuned, unmodified failing result is the one committed to this repository's own benchmark record (see Methodology below).

## Data & privacy

The anonymizer (`src/anonymize/anonymizer.py`) scrubs, for every committed fixture: **party names, street addresses, attorney names, attorney phone numbers, dates of death, and dates of birth.** It deliberately retains: **case numbers, case identifiers (CaseIDs), filing dates, case types, and case statuses** — these carry no personal detail and the parser's own tests need real ones.

Stated plainly, because the code's own docstring instructs this document to say so rather than imply a stronger guarantee: retaining case numbers and CaseIDs means the committed fixtures are **linkable back to real, public probate court cases** by anyone with portal access who looks up the retained identifier. This is a "don't republish PII" measure, not an "unlinkable" one — the fixtures are shape-preserving and de-identified, not anonymous.

Real scraped data — the kind that would include the fields above unscrubbed — lives only in a local Postgres instance and is never committed to this repository.

The PII scanner (`src/anonymize/ci_scan.py`) runs as the first, blocking step in CI: a leaking commit's otherwise-green tests can never mask a PII leak, because nothing downstream runs until this step passes. This scanner is treated as fallible, not authoritative — it has already produced one genuine false negative (a search-results-page caption it didn't yet walk), which was found and closed — so its gate stays hard rather than being trusted blindly.

The dashboard's live progress stream authenticates with a short-lived, header-carried ticket rather than a URL query parameter, so no credential ever appears in a request URL, an access log, or browser history — enforced by a permanent CI gate (`tests/test_no_query_param_credentials.py`), not just a point-in-time fix, and delivered via `@microsoft/fetch-event-source`, pinned at its exact 2021-04-25 release (`2.0.1`) as a deliberate choice.

## Methodology note

One committed benchmark measures below its own declared floor, and this section names it directly rather than omitting it. The official, CLI-default session-topology run (`benchmarks/20260720T091751Z-session-topology.md`, 8 workers, 11 items, the tool's own default 0.05s serialization delay) measured a **1.56x speedup against a declared 2.0x pass floor — a fail**, and it is committed exactly as produced.

The cause, as measured rather than guessed: this specific work-set size (11 items across 8 workers) dilutes a small, real serialization signal (0.05s per request) against comparable real Postgres and HTML-parsing overhead that both the shared and independent arms pay equally. A delay sweep run as a diagnostic (not committed as an alternative headline number) shows the underlying mechanism scales monotonically as the delay grows: 0.15s → 2.84x, 0.30s → 3.53x. Re-running the official benchmark with a longer delay to obtain a passing number was **prohibited by this project's own rules and was not done** — the artifact above stands as originally produced.

The point of stating this here is that a reviewer who independently finds the 1.56x number in `benchmarks/` finds it already disclosed and explained, not discovered.

## Deliberately Not Included

| Omission | Reason |
|---|---|
| An LLM / AI enrichment tier | Not present in the original script; bolting one on here would read as résumé-stuffing, not solving a real problem |
| Celery | Raw Redis Streams already show the queue mechanics — consumer groups, a Pending Entries List, `XAUTOCLAIM` recovery — that are the actual point of this demo |
| Kubernetes / Kafka | Absurd at this project's real scale of roughly 138 probate cases per county per run |
| An ORM | The target role explicitly screens for "no ORM crutches"; raw SQL over a hand-rolled pool is the point, not a gap |
| A Grafana dashboard | `/metrics` already exposes Prometheus counters; shipping a second service to draw one chart nobody asked for is the opposite of pragmatic |
| Coverage beyond one county | One source (Odyssey) proven well beats two sources done shallowly |

Where this genuinely falls short, in plain words: the session-topology benchmark above measured below its own declared floor and was not fixed by re-tuning. The **live** session-topology benchmark arm (the one that would measure the real portal's per-session lock directly, rather than a modeled reproduction of it) was never executed in any environment this project has run in, because none of them has US/VPN egress to the portal. Completion webhooks are delivered **signed** — every request carries an `X-Odyssey-Signature` HMAC-SHA256 header, dual-secret rotation included; see the copy-paste verification recipe and rotation runbook earlier in this README. And one benchmark-table cell above, Playwright's peak RSS, is recorded not-measured in `benchmarks/FOOTPRINT.md` for the two reasons stated there: the source factory rejects `engine="playwright"` combined with a replay transport by design, and this environment has no portal egress to measure it live either.

## Repo Hygiene

This section records what was swept before this milestone's close and what is knowingly carried, so a reader does not have to infer either.

Gated automatically as of this milestone:

- The linter (`ruff`) runs in CI over the whole repository.
- A CI check fails the build if a stale reference to the project's old default branch reappears in tracked content.
- A test bounds the synthetic name length in the committed anonymized fixtures, so a future fixture regeneration can't silently reintroduce unrealistically long synthetic names.
- The queue worker now classifies every typed scraper error it can encounter, including a loud catch-all for any future one it doesn't yet know about — so an unmapped error can no longer silently reduce worker concurrency instead of failing the one work item it affects.

One deliberate lint exclusion: the original single-file scraper (`montgomery_probate_odyssey_mctx_org.py`) is preserved unmodified as the "before" half of the benchmark comparison above, so the repository-wide lint skips it. Linting that file directly still reports its real findings — the exclusion preserves it as evidence, not as a problem being hidden.

Knowingly carried, not fixed:

- **A gap in the parse-drift canary's structural coverage.** One of five structural properties it pins has no real example anywhere in the harvest this project has run so far, so that pin can't be exercised yet — closing it needs a second live harvest, not a code change.
- **Demo-environment configuration doesn't survive a stack recreate.** The webhook URL and the n8n workflow canvas are set up by hand against the running containers and are not currently persisted, so a fresh `docker compose up` needs that setup redone.

See [Data & privacy](#data--privacy) above for how the committed fixtures are scrubbed before they ever reach this repository.

The default branch (`main`) now carries real branch protection: a GitHub ruleset blocks force-pushes and branch deletion, and requires the full CI suite — the PII scan, lint, backend tests, frontend tests, and the compose smoke test — to pass. In plain words, though: the repository owner holds a deliberate, always-on bypass of that requirement. Every commit in this repository's history has landed on `main` by direct push, never through a pull request, and GitHub's required-status-checks rule gates direct pushes the same way it gates a PR merge — without the bypass, the very push that applies this protection would have been rejected, along with every push after it. So the honest reading is: **the CI gate is advisory for the owner's own commits, and binding for anyone else's.** The bypass is scoped to the built-in repository-admin role rather than to a name, so it is revoked automatically if that role ever changes hands rather than persisting quietly. The configuration is committed, not clicked into a web UI — see [`.github/rulesets/main.json`](.github/rulesets/main.json) and the idempotent apply script at [`tools/apply_main_ruleset.sh`](tools/apply_main_ruleset.sh) to check it yourself rather than take this paragraph's word for it.
