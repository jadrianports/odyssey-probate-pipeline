"""`job_runs` summary proof: accurate found/new/changed/unchanged and
parse-failure rate (DATA-10, 02-06-PLAN.md Task 2).

Covers all five behaviors from the Task 2 `<action>` block against the
running Postgres (`pg_pool`/`db` fixtures, Plans 01/03):

- a first ingest run over the real happy-path fixtures records one
  `job_runs` row with every case counted as new;
- an immediate, unmodified second run records a new `job_runs` row with
  every case counted as unchanged (idempotent re-run, reflected in the
  summary -- not merely in the DB rows);
- mutating one stored case's `case_type` directly, then re-running, yields
  exactly one `cases_changed` -- the completeness guard's own COALESCE
  belt (Plan 04) is what makes the re-parsed, genuinely-populated value win
  over the corrupted stored one, which is exactly the "changed" signal
  this test is proving is wired through to `job_runs`;
- a batch that includes the parser-drift scenario fixture alongside real
  fixtures records `parse_failures >= 1` and a `parse_failure_rate` that
  matches `failures / (found + failures)`, proving a parse failure is
  counted, not fatal;
- `engine`, `started_at`/`finished_at`, and `duration_seconds` are
  populated, using the injectable `now` clock for an exact (not merely
  non-negative) duration assertion.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.data.ingest import ingest_fixtures
from tests.conftest import HAPPY_PATH_DIR, SCENARIOS_DIR

pytestmark = pytest.mark.requires_postgres

DETAIL_FIXTURES = sorted(HAPPY_PATH_DIR.glob("detail_*.html"))


def _job_run_count(db) -> int:
    return db.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0]


def _fixed_clock(start: datetime, delta: timedelta):
    """A deterministic zero-arg `now` -- `ingest_fixtures` calls it exactly
    twice (started_at, finished_at), so this yields an EXACT duration.
    """
    values = iter([start, start + delta])

    def _now() -> datetime:
        return next(values)

    return _now


def test_at_least_one_happy_path_detail_fixture_exists():
    """Guard against a silently-empty corpus making every count below vacuous."""
    assert DETAIL_FIXTURES, "no detail_*.html fixtures found under tests/fixtures/happy_path/"


def test_first_run_records_all_new(pg_pool, db):
    before = _job_run_count(db)

    summary = ingest_fixtures(pg_pool, engine="replay")

    assert summary.cases_found == len(DETAIL_FIXTURES)
    assert summary.cases_new == summary.cases_found
    assert summary.cases_changed == 0
    assert summary.cases_unchanged == 0
    assert summary.parse_failures == 0
    assert summary.parse_failure_rate == 0.0

    assert _job_run_count(db) == before + 1


def test_immediate_rerun_records_all_unchanged(pg_pool, db):
    ingest_fixtures(pg_pool, engine="replay")
    before = _job_run_count(db)

    summary = ingest_fixtures(pg_pool, engine="replay")

    assert summary.cases_found == len(DETAIL_FIXTURES)
    assert summary.cases_new == 0
    assert summary.cases_changed == 0
    assert summary.cases_unchanged == summary.cases_found

    assert _job_run_count(db) == before + 1


def test_one_mutated_case_reports_exactly_one_changed(pg_pool, db):
    ingest_fixtures(pg_pool, engine="replay")

    row = db.execute(
        "SELECT case_number FROM cases ORDER BY case_number LIMIT 1"
    ).fetchone()
    case_number = row[0]
    db.execute(
        "UPDATE cases SET case_type = %s WHERE case_number = %s",
        ("MUTATED-FOR-TEST", case_number),
    )
    db.commit()

    summary = ingest_fixtures(pg_pool, engine="replay")

    assert summary.cases_new == 0
    assert summary.cases_changed == 1
    assert summary.cases_unchanged == summary.cases_found - 1


def test_drift_fixture_in_batch_records_parse_failure_and_rate(pg_pool, db, tmp_path):
    batch_dir: Path = tmp_path / "batch"
    batch_dir.mkdir()

    for html_path in DETAIL_FIXTURES[:2]:
        shutil.copy(html_path, batch_dir / html_path.name)
        shutil.copy(
            html_path.with_suffix(".json"), batch_dir / html_path.with_suffix(".json").name
        )

    drift_html = (SCENARIOS_DIR / "parser_drift_detail.html").read_text(encoding="utf-8")
    (batch_dir / "detail_zzdrift.html").write_text(drift_html, encoding="utf-8")
    (batch_dir / "detail_zzdrift.json").write_text(
        json.dumps({"semantic_key": {"fields": {"CaseID": "0000000"}}}),
        encoding="utf-8",
    )

    summary = ingest_fixtures(pg_pool, engine="replay", fixture_dir=batch_dir)

    assert summary.cases_found == 2
    assert summary.parse_failures >= 1
    expected_rate = summary.parse_failures / (summary.cases_found + summary.parse_failures)
    assert summary.parse_failure_rate == pytest.approx(expected_rate)


def test_engine_and_timestamps_populated_with_exact_injected_duration(pg_pool, db):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    delta = timedelta(seconds=5)

    summary = ingest_fixtures(
        pg_pool, engine="replay", now=_fixed_clock(start, delta)
    )

    assert summary.engine == "replay"
    assert summary.started_at == start
    assert summary.finished_at == start + delta
    assert summary.duration_seconds == pytest.approx(delta.total_seconds())

    row = db.execute(
        "SELECT engine, started_at, finished_at, duration_seconds FROM job_runs "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row[0] == "replay"
    assert row[1] is not None
    assert row[2] is not None
    assert float(row[3]) == pytest.approx(delta.total_seconds())


def test_engine_flag_is_recorded_verbatim(pg_pool, db):
    summary = ingest_fixtures(pg_pool, engine="live")
    assert summary.engine == "live"

    row = db.execute(
        "SELECT engine FROM job_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row[0] == "live"
