"""Boot-time demo seeder that makes the dashboard populated before a
reviewer ever looks at it (D-08, OPS-01).

**Why this exists.** A stranger who runs `docker compose up` on a clean
clone reaches a working, but EMPTY, dashboard -- nothing has ever called
`POST /jobs`. This script is the one-shot compose service
(`docker-compose.yml`'s `demo-seed`) that fixes that: it authenticates as
the seeded admin account and drives `POST /jobs` twice, exactly as a human
operator would from the dashboard's own submit form, then polls each job to
a terminal state before exiting.

**What this does NOT bypass, unlike its sibling `tools/seed_demo_work_items.py`.**
That script exists precisely because the search/discovery path had no
non-truncated fixture to terminate against at the time it was written, and
it seeds `work_items` directly from committed detail-fixture sidecars,
skipping discovery entirely. This script has no database client at all --
every dashboard row a reviewer sees is output the real pipeline produced,
never injected data (transparency, D-08). The search/discovery gap that
script was written around is closed (05-01-PLAN.md Task 3b): the two date
ranges below resolve, through the real `collect_all_pages` narrowing
recursion, to the two non-truncated committed search fixtures.

**Idempotency contract (D-10).** A repeated `docker compose up` must never
pile up duplicate runs. Before submitting anything, this script calls
`GET /jobs` and looks for an already-`completed` job; if one exists, it
logs that demo data is already present and exits 0 having submitted
nothing. (`dispatch()`'s own SETNX idempotency reservation is a second,
independent backstop against a genuine double-submit race -- see
`src/queue/dispatch.py`.)

**Why two runs, not one (D-38).** Phase 5 built a run-history view; a
single seeded run would leave it showing exactly one row forever, and would
never exercise the upsert's update path on a second pass over overlapping
data. The two committed replay sub-ranges (`06/01/2026`-`06/15/2026` then
`06/16/2026`-`06/30/2026`, together spanning `/healthz`'s `_REPLAY_RANGE`)
are submitted in order, each polled to a terminal state before the next is
submitted.

**Failure is loud, not silent (D-08).** A submitted job that never reaches
a terminal state within the configured timeout, or an admin login that
never succeeds within its own bounded retry budget, makes this script exit
non-zero -- it doubles as a startup smoke test for the whole stack, not
merely a data seeder.

Runnable as `python -m tools.demo_seed` (the `demo-seed` compose service's
own command); every configuration value is read from the environment with
a documented default, so the compose invocation passes no CLI arguments.
"""

from __future__ import annotations

import argparse
import os
import time
from typing import Callable

import httpx

from src.common.logging import get_logger

logger = get_logger(__name__)

# The two committed replay sub-ranges (05-01-PLAN.md Task 3b) -- together
# spanning src/api/health.py's _REPLAY_RANGE (06/01/2026-06/30/2026). Order
# matters: the second run's overlapping upsert exercises the update path,
# not merely two disjoint inserts (D-38).
_DATE_RANGES: tuple[tuple[str, str], ...] = (
    ("06/01/2026", "06/15/2026"),
    ("06/16/2026", "06/30/2026"),
)

_SOURCE = "odyssey"

_TERMINAL_STATUSES = frozenset({"completed", "degraded", "failed"})

# Bounded retry budget for POST /token -- a race between the api
# healthcheck flipping green and uvicorn fully serving requests must not
# fail the whole boot (this service's own depends_on already gates on
# service_healthy, but a handful of retries here costs nothing and closes
# the last sliver of that race).
_AUTH_ATTEMPTS = 5
_AUTH_RETRY_DELAY_SECONDS = 2.0

_HTTP_TIMEOUT_SECONDS = 10.0


def authenticate(
    client: httpx.Client,
    username: str,
    password: str,
    *,
    attempts: int = _AUTH_ATTEMPTS,
    retry_delay_seconds: float = _AUTH_RETRY_DELAY_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str | None:
    """`POST /token`, bearer token on success, `None` once the retry budget
    is exhausted. Never raises -- the caller decides whether that means a
    non-zero exit (D-08)."""
    for attempt in range(1, attempts + 1):
        try:
            response = client.post("/token", data={"username": username, "password": password})
            response.raise_for_status()
            return response.json()["access_token"]
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            logger.warning(
                "demo-seed: /token attempt failed",
                extra={"attempt": attempt, "attempts": attempts, "error_code": type(exc).__name__},
            )
            if attempt < attempts:
                sleep_fn(retry_delay_seconds)
    return None


def count_completed_jobs(client: httpx.Client, headers: dict) -> int:
    """`GET /jobs?limit=50` and count items whose `status` is a terminal
    "already ran" status -- `completed` or `degraded` (D-10's no-op check).
    `degraded` is included alongside `completed` because a prior seeded run
    that finished degraded (e.g. a transient reported-vs-collected mismatch,
    or the reclaim-path poison-pill circuit breaker, CR-01) is still a run
    that happened -- treating it as "not seeded" would resubmit both date
    ranges again on the next `docker compose up`, the exact duplicate-run
    pile-up this check exists to prevent. `failed` is deliberately excluded:
    a job whose own attempt to run failed outright is not "demo data
    present" and should be retried. Reuses an existing, tested endpoint
    rather than a one-off SQL query. See 06-RESEARCH.md assumption A2 on the
    `limit=50` scale assumption."""
    response = client.get("/jobs", params={"limit": 50}, headers=headers)
    response.raise_for_status()
    items = response.json().get("items", [])
    return sum(1 for item in items if item.get("status") in {"completed", "degraded"})


def submit_job(client: httpx.Client, headers: dict, date_from: str, date_to: str) -> int:
    """`POST /jobs` for `_SOURCE` over `[date_from, date_to]`, `overlap_days=0`."""
    response = client.post(
        "/jobs",
        json={"source": _SOURCE, "date_from": date_from, "date_to": date_to, "overlap_days": 0},
        headers=headers,
    )
    response.raise_for_status()
    return response.json()["job_id"]


def wait_for_terminal(
    client: httpx.Client,
    headers: dict,
    job_id: int,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    sleep_fn: Callable[[float], None] = time.sleep,
    time_fn: Callable[[], float] = time.monotonic,
) -> str | None:
    """Poll `GET /jobs/{job_id}` until `status` is terminal, or `None` once
    `timeout_seconds` has elapsed with no terminal status seen.

    A per-poll `httpx.HTTPStatusError`/`httpx.TransportError` is treated the
    same as a not-yet-terminal status -- logged, then retried on the next
    poll -- rather than raised immediately (WR-02, 06-REVIEW.md). Without
    this, a single transient 5xx or dropped connection anywhere in this
    multi-minute polling window (plausible right after boot, which is
    exactly when this script runs) would abort the whole seed run even
    though the underlying job may well go on to complete fine. Still bounded
    by the same `deadline` as the happy path, so a genuinely-unreachable API
    still times out rather than polling forever.
    """
    deadline = time_fn() + timeout_seconds
    while True:
        try:
            response = client.get(f"/jobs/{job_id}", headers=headers)
            response.raise_for_status()
            status = response.json()["status"]
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            logger.warning(
                "demo-seed: transient error polling GET /jobs/{job_id} -- retrying",
                extra={"job_id": job_id, "error_code": type(exc).__name__},
            )
        else:
            if status in _TERMINAL_STATUSES:
                return status
        if time_fn() >= deadline:
            return None
        sleep_fn(poll_interval_seconds)


def run(
    client: httpx.Client,
    *,
    admin_username: str,
    admin_password: str,
    timeout_seconds: float,
    poll_interval_seconds: float,
    sleep_fn: Callable[[float], None] = time.sleep,
    time_fn: Callable[[], float] = time.monotonic,
) -> int:
    """The seeder's whole flow (D-08/D-10/D-38): authenticate, no-op check,
    submit-and-poll the two replay sub-ranges in order. Returns 0 on success
    (including the no-op path); non-zero on auth failure, an HTTP error
    talking to the API, or a job that never reaches a terminal state within
    `timeout_seconds`.
    """
    token = authenticate(client, admin_username, admin_password, sleep_fn=sleep_fn)
    if token is None:
        logger.error("demo-seed: authentication failed after retry budget exhausted")
        return 1
    headers = {"Authorization": f"Bearer {token}"}

    try:
        completed = count_completed_jobs(client, headers)
    except (httpx.HTTPStatusError, httpx.TransportError) as exc:
        logger.error(
            "demo-seed: GET /jobs no-op check failed", extra={"error_code": type(exc).__name__}
        )
        return 1

    if completed > 0:
        logger.info(
            "demo-seed: demo data already present, submitting nothing (D-10)",
            extra={"completed_jobs": completed},
        )
        return 0

    for date_from, date_to in _DATE_RANGES:
        try:
            job_id = submit_job(client, headers, date_from, date_to)
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            logger.error(
                "demo-seed: POST /jobs failed",
                extra={"date_from": date_from, "date_to": date_to, "error_code": type(exc).__name__},
            )
            return 1
        logger.info(
            "demo-seed: submitted job",
            extra={"job_id": job_id, "date_from": date_from, "date_to": date_to},
        )

        try:
            status = wait_for_terminal(
                client,
                headers,
                job_id,
                timeout_seconds=timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                sleep_fn=sleep_fn,
                time_fn=time_fn,
            )
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            logger.error(
                "demo-seed: polling GET /jobs/{job_id} failed",
                extra={"job_id": job_id, "error_code": type(exc).__name__},
            )
            return 1

        if status is None:
            logger.error(
                "demo-seed: job never reached a terminal state within timeout",
                extra={"job_id": job_id, "timeout_seconds": timeout_seconds},
            )
            return 1
        logger.info("demo-seed: job reached terminal state", extra={"job_id": job_id, "status": status})

    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point -- `argparse.ArgumentParser` even though the compose
    invocation passes no arguments (project-wide script shape, matches
    `tools/seed_demo_work_items.py`). Every value comes from the
    environment, documented default in parentheses:

    - `API_BASE` (`http://api:8000`)
    - `ADMIN_USERNAME` (`admin`)
    - `ADMIN_PASSWORD` (`admin`)
    - `DEMO_SEED_TIMEOUT_SECONDS` (`300`)
    - `DEMO_SEED_POLL_INTERVAL_SECONDS` (`2`)
    """
    arg_parser = argparse.ArgumentParser(
        description="Boot-time demo seeder: authenticate, no-op if demo data exists, "
        "else submit two replay-range jobs via POST /jobs and poll each to terminal (D-08)."
    )
    arg_parser.parse_args(argv)

    api_base = os.environ.get("API_BASE", "http://api:8000")
    admin_username = os.environ.get("ADMIN_USERNAME", "admin")
    admin_password = os.environ.get("ADMIN_PASSWORD", "admin")
    timeout_seconds = float(os.environ.get("DEMO_SEED_TIMEOUT_SECONDS", "300"))
    poll_interval_seconds = float(os.environ.get("DEMO_SEED_POLL_INTERVAL_SECONDS", "2"))

    with httpx.Client(base_url=api_base, timeout=httpx.Timeout(_HTTP_TIMEOUT_SECONDS)) as client:
        return run(
            client,
            admin_username=admin_username,
            admin_password=admin_password,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )


if __name__ == "__main__":
    raise SystemExit(main())
