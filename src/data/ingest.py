"""Single-process ingest: fixtures -> validate -> guarded upsert -> job_runs -> MV refresh (DATA-10).

Ties the phase together end to end: read the anonymized happy-path detail
fixtures, validate each to a `ValidatedCase` via the shared parser
(`src/sources/odyssey/parser.py`), upsert via Plan 04's guarded functions
(`upsert_case`/`upsert_parties`) while folding their own per-row RETURNING
results into a running tally, write exactly ONE `job_runs` row at
completion, and refresh the `crm_export` materialized view once (Plan 05).

A parse failure (`ParserDriftError`/`IncompleteCaseError`) is COUNTED, not
fatal (RESEARCH.md / 02-CONTEXT.md D-09) -- the run continues to the next
fixture and the failure is reflected in `job_runs.parse_failure_rate`
instead of aborting the whole batch.

The `job_runs` row's four case counts come straight from `upsert_case`'s
own `CaseUpsertResult.status` (inserted/updated/unchanged) -- never an
independently incremented counter -- so a run's summary matches what
actually changed in Postgres (threat T-02-02, repudiation).

The happy-path fixtures carry no `case_number` in their `.json` sidecar
(only the Odyssey-internal `CaseID`, used as `case_id`); the real case
number (`26-NNNNN-P`) is visible in the CaseDetail page itself, in the
"Case No. <span>...</span>" header, so it is extracted directly from the
HTML here rather than left blank -- a blank `case_number` for every
fixture would collide every case onto the same `ON CONFLICT (case_number)`
row and silently break the per-row tally this module exists to produce.
This is precisely why the ingest path names its provenance (260807-vfx):
these fixtures carry REAL case numbers, so a replay run over rows that
came from a live harvest is refused rather than silently applied -- see
`src/data/upsert.py`'s module docstring for the full guard mechanism.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from psycopg_pool import ConnectionPool

from src.common.logging import get_logger, log_failure
from src.data.migrate import run_migrations
from src.data.pool import build_pool
from src.data.refresh import refresh_crm_export
from src.data.upsert import provenance_for_engine, upsert_case, upsert_parties
from src.sources.odyssey.errors import IncompleteCaseError, ParserDriftError
from src.sources.odyssey.parser import parse_case_detail

logger = get_logger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_DEFAULT_FIXTURE_DIR = _REPO_ROOT / "tests" / "fixtures" / "happy_path"

# The CaseDetail page's own case-number header -- see module docstring.
_CASE_NUMBER_RE = re.compile(r"Case No\.\s*<span[^>]*>([^<]+)</span>")

_JOB_RUN_INSERT_SQL = """
INSERT INTO job_runs (engine, started_at, finished_at, duration_seconds,
                       cases_found, cases_new, cases_changed, cases_unchanged,
                       parse_failures, parse_failure_rate)
VALUES (%(engine)s, %(started_at)s, %(finished_at)s, %(duration_seconds)s,
        %(cases_found)s, %(cases_new)s, %(cases_changed)s, %(cases_unchanged)s,
        %(parse_failures)s, %(parse_failure_rate)s)
"""


@dataclass(frozen=True)
class JobRunSummary:
    """The exact shape of the one `job_runs` row a run writes."""

    engine: str
    started_at: datetime
    finished_at: datetime
    duration_seconds: float
    cases_found: int
    cases_new: int
    cases_changed: int
    cases_unchanged: int
    parse_failures: int
    parse_failure_rate: float


def _extract_case_number(html: str) -> str:
    """Pull the `26-NNNNN-P`-shaped case number from the CaseDetail page header.

    Returns `""` if the header is absent -- a missing case number is a data
    gap, not a reason to crash the run; the case still upserts (case_number
    is NOT NULL in the schema, so an empty string is the same "genuinely
    blank" convention `ValidatedCase` already uses for other fields).
    """
    match = _CASE_NUMBER_RE.search(html)
    return match.group(1).strip() if match else ""


def _build_case_info(sidecar_path: Path, html: str) -> dict:
    """Build the `case_info` dict `parse_case_detail` expects from a fixture's
    `.json` sidecar (`case_id`) plus the detail page's own header (`case_number`).
    """
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    case_id = sidecar.get("semantic_key", {}).get("fields", {}).get("CaseID", "")
    return {
        "case_id": case_id,
        "case_number": _extract_case_number(html),
    }


def ingest_fixtures(
    pool: ConnectionPool,
    engine: str = "replay",
    fixture_dir: Path | None = None,
    now: Callable[[], datetime] | None = None,
) -> JobRunSummary:
    """Validate every `detail_*.html` fixture under `fixture_dir`, upsert each
    with a per-row tally, write ONE `job_runs` row, and refresh the MV once.

    `now` is an injectable zero-arg clock (defaults to `datetime.now(UTC)`),
    called exactly twice -- at start and at finish -- so tests can assert an
    exact `duration_seconds` rather than a merely-non-negative one.
    """
    _now = now or (lambda: datetime.now(timezone.utc))
    fixture_dir = fixture_dir or _DEFAULT_FIXTURE_DIR
    # 260807-vfx: named once, from the same `engine` value this run records
    # on `job_runs.engine` below -- so the honest engine label and the write
    # guard can never disagree (mirrors src/queue/worker.py::worker_loop).
    provenance = provenance_for_engine(engine)

    started_at = _now()

    cases_found = 0
    cases_new = 0
    cases_changed = 0
    cases_unchanged = 0
    parse_failures = 0

    for html_path in sorted(fixture_dir.glob("detail_*.html")):
        sidecar_path = html_path.with_suffix(".json")
        html = html_path.read_text(encoding="utf-8")
        case_info = _build_case_info(sidecar_path, html)

        try:
            case = parse_case_detail(html, case_info)
        except (ParserDriftError, IncompleteCaseError) as exc:
            parse_failures += 1
            log_failure(logger, exc)
            continue

        cases_found += 1
        with pool.connection() as conn:
            case_result = upsert_case(conn, case, provenance=provenance)
            upsert_parties(conn, case, provenance=provenance)

        if case_result.status == "inserted":
            cases_new += 1
        elif case_result.status == "updated":
            cases_changed += 1
        elif case_result.status == "refused":
            # 260807-vfx: a provenance-refused write is folded into
            # cases_unchanged -- the honest bucket, since the stored row
            # genuinely did not change. `JobRunSummary`'s column set stays
            # untouched by design; the operator-visible signal for a
            # refusal is the single case-level WARNING `upsert.py` emits
            # where the actual decision is made, not a `job_runs` column.
            cases_unchanged += 1
        else:
            cases_unchanged += 1

    finished_at = _now()
    duration_seconds = (finished_at - started_at).total_seconds()
    total_attempts = cases_found + parse_failures
    parse_failure_rate = (parse_failures / total_attempts) if total_attempts else 0.0

    summary = JobRunSummary(
        engine=engine,
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=duration_seconds,
        cases_found=cases_found,
        cases_new=cases_new,
        cases_changed=cases_changed,
        cases_unchanged=cases_unchanged,
        parse_failures=parse_failures,
        parse_failure_rate=parse_failure_rate,
    )

    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                _JOB_RUN_INSERT_SQL,
                {
                    "engine": summary.engine,
                    "started_at": summary.started_at,
                    "finished_at": summary.finished_at,
                    "duration_seconds": summary.duration_seconds,
                    "cases_found": summary.cases_found,
                    "cases_new": summary.cases_new,
                    "cases_changed": summary.cases_changed,
                    "cases_unchanged": summary.cases_unchanged,
                    "parse_failures": summary.parse_failures,
                    "parse_failure_rate": summary.parse_failure_rate,
                },
            )
        conn.commit()

    refresh_crm_export(pool)

    logger.info(
        "ingest run complete",
        extra={
            "engine": summary.engine,
            "cases_found": summary.cases_found,
            "cases_new": summary.cases_new,
            "cases_changed": summary.cases_changed,
            "cases_unchanged": summary.cases_unchanged,
            "parse_failures": summary.parse_failures,
        },
    )
    return summary


def main(argv: list[str] | None = None) -> JobRunSummary:
    """CLI entry point: apply pending migrations, build the pool, ingest.

    Runnable as `python -m src.data.ingest [--engine replay]`. Migrations
    are applied via a short-lived pool (`run_migrations`) BEFORE the
    long-lived ingest pool is opened, mirroring the apply-migrations-before-
    pool-use decision this plan's `must_haves` require.
    """
    arg_parser = argparse.ArgumentParser(
        description="Ingest anonymized fixtures into Postgres (DATA-10)."
    )
    arg_parser.add_argument(
        "--engine",
        default="replay",
        help="Engine label recorded on the job_runs row (default: replay).",
    )
    args = arg_parser.parse_args(argv)

    dsn = os.environ.get("DATABASE_URL")
    run_migrations(dsn=dsn)

    pool = build_pool(dsn=dsn)
    try:
        summary = ingest_fixtures(pool, engine=args.engine)
    finally:
        pool.close()

    print(
        f"engine={summary.engine} cases_found={summary.cases_found} "
        f"cases_new={summary.cases_new} cases_changed={summary.cases_changed} "
        f"cases_unchanged={summary.cases_unchanged} parse_failures={summary.parse_failures} "
        f"parse_failure_rate={summary.parse_failure_rate:.4f} "
        f"duration_seconds={summary.duration_seconds:.3f}"
    )
    return summary


if __name__ == "__main__":
    main()
