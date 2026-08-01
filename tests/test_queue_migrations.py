"""Schema-shape tests for the Wave-0 queue substrate (0005/0006/0007).

`pg_pool` (session-scoped, tests/conftest.py) applies every pending
migration -- including these three -- once at session start. These tests
verify the resulting `jobs`/`work_items` tables, the
`work_item_lease_seq` fencing-token sequence, the two partial indexes, and
`job_runs`' three new columns (D-13/D-14/Q6).
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.requires_postgres


def _column_types(cur, table_name: str) -> dict[str, str]:
    cur.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s",
        (table_name,),
    )
    return {row[0]: row[1] for row in cur.fetchall()}


def _check_clauses(cur, table_name: str) -> list[str]:
    cur.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = %s::regclass AND contype = 'c'",
        (table_name,),
    )
    return [row[0] for row in cur.fetchall()]


def test_jobs_table_shape_and_status_check(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = 'jobs'"
        )
        assert cur.fetchone() is not None
        column_types = _column_types(cur, "jobs")
        checks = _check_clauses(cur, "jobs")
    assert column_types["source"] == "text"
    assert column_types["date_from"] == "text"
    assert column_types["date_to"] == "text"
    assert column_types["overlap_days"] == "integer"
    assert column_types["status"] == "text"
    assert column_types["submitted_at"] == "timestamp with time zone"
    assert column_types["reported_count"] == "integer"
    assert column_types["degraded"] == "boolean"
    assert any(
        "queued" in clause and "running" in clause and "completed" in clause and "degraded" in clause
        for clause in checks
    )


def test_work_items_table_shape_and_status_check(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = 'work_items'"
        )
        assert cur.fetchone() is not None
        column_types = _column_types(cur, "work_items")
        checks = _check_clauses(cur, "work_items")
        cur.execute(
            "SELECT constraint_name FROM information_schema.table_constraints "
            "WHERE table_schema = 'public' AND table_name = 'work_items' "
            "AND constraint_type = 'UNIQUE'"
        )
        unique_constraints = cur.fetchall()
        cur.execute(
            "SELECT constraint_type FROM information_schema.table_constraints "
            "WHERE table_schema = 'public' AND table_name = 'work_items' "
            "AND constraint_type = 'FOREIGN KEY'"
        )
        fk = cur.fetchone()
    assert column_types["job_id"] == "bigint"
    assert column_types["case_id"] == "text"
    assert column_types["status"] == "text"
    assert column_types["claimed_by"] == "text"
    assert column_types["claimed_at"] == "timestamp with time zone"
    assert column_types["lease_token"] == "bigint"
    assert column_types["lease_expires_at"] == "timestamp with time zone"
    assert column_types["available_at"] == "timestamp with time zone"
    assert column_types["retry_count"] == "integer"
    assert column_types["requeue_count"] == "integer"
    assert column_types["last_error"] == "text"
    assert column_types["completed_at"] == "timestamp with time zone"
    assert column_types["created_at"] == "timestamp with time zone"
    assert any(
        "pending" in clause and "claimed" in clause and "done" in clause and "failed" in clause
        for clause in checks
    )
    assert len(unique_constraints) == 1  # UNIQUE (job_id, case_id)
    assert fk is not None


def test_work_item_lease_seq_is_strictly_increasing(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT sequence_name FROM information_schema.sequences "
            "WHERE sequence_schema = 'public' AND sequence_name = 'work_item_lease_seq'"
        )
        assert cur.fetchone() is not None
        cur.execute("SELECT nextval('work_item_lease_seq')")
        first = cur.fetchone()[0]
        cur.execute("SELECT nextval('work_item_lease_seq')")
        second = cur.fetchone()[0]
    assert second > first


def test_work_items_partial_indexes_exist(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE tablename = 'work_items' AND indexname = 'work_items_claim_idx'"
        )
        claim_idx = cur.fetchone()
        cur.execute(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE tablename = 'work_items' AND indexname = 'work_items_reaper_idx'"
        )
        reaper_idx = cur.fetchone()
    assert claim_idx is not None
    assert "WHERE" in claim_idx[1] and "status" in claim_idx[1]
    assert reaper_idx is not None
    assert "WHERE" in reaper_idx[1] and "status" in reaper_idx[1]


def test_job_runs_gained_job_link_and_snapshot_columns(db):
    with db.cursor() as cur:
        column_types = _column_types(cur, "job_runs")
        cur.execute(
            "SELECT constraint_type FROM information_schema.table_constraints "
            "WHERE table_schema = 'public' AND table_name = 'job_runs' "
            "AND constraint_type = 'FOREIGN KEY'"
        )
        fk = cur.fetchone()
    assert column_types["job_id"] == "bigint"
    assert column_types["reported_count"] == "integer"
    assert column_types["degraded"] == "boolean"
    assert fk is not None


def test_job_runs_gained_completeness_columns(db):
    """0009 adds six nullable completeness-snapshot columns (D-21): one INT
    denominator plus five NUMERIC(6,4) ratios whose suffixes match
    `CRM_LOAD_BEARING_FIELDS` in order. All six are nullable with no column
    default -- a DEFAULT of 0 would collapse "never measured" into
    "measured as absent" (the prohibition this plan's must_haves name).
    """
    with db.cursor() as cur:
        column_types = _column_types(cur, "job_runs")
        cur.execute(
            "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'job_runs' "
            "AND column_name LIKE 'completeness_%' ORDER BY column_name"
        )
        rows = cur.fetchall()
    assert column_types["completeness_cases"] == "integer"
    for name in (
        "completeness_case_number",
        "completeness_filing_date",
        "completeness_name",
        "completeness_role",
        "completeness_address",
    ):
        assert column_types[name] == "numeric"
    assert len(rows) == 6
    for _column_name, is_nullable, column_default in rows:
        assert is_nullable == "YES"
        assert column_default is None


def test_migrations_0005_0006_0007_are_idempotent(pg_pool):
    """Re-running the migration runner against an already-migrated DB
    applies nothing -- proves 0005/0006/0007 don't error on a second apply.
    """
    from src.data.migrate import run as run_migrations

    applied = run_migrations(pg_pool)
    assert applied == []
