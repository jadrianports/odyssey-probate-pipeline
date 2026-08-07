"""Migration-runner and schema-shape tests (DATA-01, DATA-02, DATA-06, DATA-10).

`pg_pool` (session-scoped, tests/conftest.py) already ran
`src.data.migrate.run` once at session start -- by the time any test here
executes, that "first run" has already applied all four migration files.
These tests verify that outcome (all four recorded, tables/MV present,
exact schema shape from RESEARCH Pattern 1/2) and then explicitly prove
the apply-once ledger by invoking the runner again and asserting it is a
no-op.
"""

from __future__ import annotations

import pytest

from src.data.migrate import run as run_migrations

pytestmark = pytest.mark.requires_postgres


def _column_types(cur, table_name: str) -> dict[str, str]:
    cur.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s",
        (table_name,),
    )
    return {row[0]: row[1] for row in cur.fetchall()}


def _insert_case_with_parties(db, case_number, case_id, parties):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id) VALUES (%s, %s)",
            (case_number, case_id),
        )
        for ordinal, party in enumerate(parties):
            cur.execute(
                "INSERT INTO parties (case_number, party_ordinal, role, name, address, dod) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    case_number,
                    ordinal,
                    party["role"],
                    party["name"],
                    party.get("address"),
                    party.get("dod"),
                ),
            )
    db.commit()


# --- Task 3: migration runner + schema_migrations ledger ------------------


def test_all_migrations_applied_and_recorded(db):
    """The session-start run (pg_pool fixture) applied every migration file
    on disk -- proven by exactly those rows in `schema_migrations`. Phase 3
    Plan 01 adds 0005/0006/0007 to the original four; Phase 4 Plan 01 adds
    0008 (users table, D-01); Phase 11 Plan 04 adds 0009 (`job_runs`
    completeness snapshot columns, D-21) (DATA-02 apply-once); quick task
    260807-vfx adds 0010 (`cases.provenance` + the two SQL write-guard
    functions that stop a replay job from overwriting a live-harvested row).
    """
    with db.cursor() as cur:
        cur.execute("SELECT filename FROM schema_migrations ORDER BY filename")
        applied = [row[0] for row in cur.fetchall()]
    assert applied == [
        "0001_create_cases.sql",
        "0002_create_parties.sql",
        "0003_create_job_runs.sql",
        "0004_create_crm_export_mv.sql",
        "0005_create_jobs.sql",
        "0006_create_work_items.sql",
        "0007_alter_job_runs.sql",
        "0008_create_users.sql",
        "0009_alter_job_runs_completeness.sql",
        "0010_alter_cases_provenance.sql",
    ]


def test_rerun_is_a_noop(pg_pool):
    """Calling the runner again against an already-migrated DB applies
    nothing -- proves apply-once idempotency (DATA-02).
    """
    applied = run_migrations(pg_pool)
    assert applied == []


def test_tables_and_mv_exist(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = ANY(%s)",
            (["cases", "parties", "job_runs"],),
        )
        tables = {row[0] for row in cur.fetchall()}
        cur.execute("SELECT matviewname FROM pg_matviews WHERE matviewname = 'crm_export'")
        mv = cur.fetchone()
    assert tables == {"cases", "parties", "job_runs"}
    assert mv is not None


# --- Task 1: cases/parties/job_runs schema shape ---------------------------


def test_cases_unique_constraints_and_text_dates(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT constraint_name FROM information_schema.table_constraints "
            "WHERE table_schema = 'public' AND table_name = 'cases' "
            "AND constraint_type = 'UNIQUE'"
        )
        unique_constraints = {row[0] for row in cur.fetchall()}
        column_types = _column_types(cur, "cases")
    assert len(unique_constraints) == 2  # case_number, case_id
    assert column_types["filing_date"] == "text"
    assert column_types["case_number"] == "text"
    assert column_types["case_id"] == "text"


def test_parties_composite_pk_and_fk_and_text_dod(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT kcu.column_name FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON tc.constraint_name = kcu.constraint_name "
            " AND tc.table_schema = kcu.table_schema "
            "WHERE tc.table_schema = 'public' AND tc.table_name = 'parties' "
            "AND tc.constraint_type = 'PRIMARY KEY'"
        )
        pk_columns = {row[0] for row in cur.fetchall()}
        cur.execute(
            "SELECT constraint_type FROM information_schema.table_constraints "
            "WHERE table_schema = 'public' AND table_name = 'parties' "
            "AND constraint_type = 'FOREIGN KEY'"
        )
        fk = cur.fetchone()
        column_types = _column_types(cur, "parties")
    assert pk_columns == {"case_number", "party_ordinal"}
    assert fk is not None
    assert column_types["dod"] == "text"


def test_parties_role_accepts_other_unknown(db):
    """`parties.role` has no CHECK restricting values to applicant/decedent
    -- an "Other/Unknown" role inserts cleanly, verbatim (D-19).
    """
    _insert_case_with_parties(
        db,
        "PR-0001",
        "case-id-0001",
        [{"role": "Other/Unknown", "name": "Jane Doe"}],
    )
    with db.cursor() as cur:
        cur.execute("SELECT role FROM parties WHERE case_number = %s", ("PR-0001",))
        role = cur.fetchone()[0]
    assert role == "Other/Unknown"


# --- Task 2: crm_export role->slot pivot MV --------------------------------


def test_mv_pivot_last_match_wins_and_drops_other_roles(db):
    """A case with an applicant, a decedent, and an Other/Unknown party:
    the MV exposes the applicant/decedent slots and drops the third role
    from the projection -- but the third party remains stored in `parties`
    (DATA-06, D-03).
    """
    _insert_case_with_parties(
        db,
        "PR-0002",
        "case-id-0002",
        [
            {"role": "Applicant", "name": "First Applicant", "address": "1 Main St"},
            {
                "role": "Decedent",
                "name": "Jane Decedent",
                "address": "2 Oak St",
                "dod": "01/02/2020",
            },
            {"role": "Other/Unknown", "name": "Guardian Person", "address": "3 Elm St"},
        ],
    )
    with db.cursor() as cur:
        cur.execute("REFRESH MATERIALIZED VIEW crm_export")
    db.commit()
    with db.cursor() as cur:
        cur.execute(
            "SELECT applicant_name, decedent_name, decedent_dod FROM crm_export "
            "WHERE case_number = %s",
            ("PR-0002",),
        )
        row = cur.fetchone()
        cur.execute("SELECT count(*) FROM parties WHERE case_number = %s", ("PR-0002",))
        party_count = cur.fetchone()[0]
    assert row == ("First Applicant", "Jane Decedent", "01/02/2020")
    assert party_count == 3


def test_mv_pivot_last_applicant_match_wins(db):
    """Two applicant-shaped roles on the same case: the LAST one in
    document order wins (party_ordinal DESC / D-03).
    """
    _insert_case_with_parties(
        db,
        "PR-0003",
        "case-id-0003",
        [
            {"role": "Applicant", "name": "First Applicant"},
            {"role": "Petitioner", "name": "Second Applicant"},
        ],
    )
    with db.cursor() as cur:
        cur.execute("REFRESH MATERIALIZED VIEW crm_export")
    db.commit()
    with db.cursor() as cur:
        cur.execute(
            "SELECT applicant_name FROM crm_export WHERE case_number = %s",
            ("PR-0003",),
        )
        applicant_name = cur.fetchone()[0]
    assert applicant_name == "Second Applicant"


def test_crm_export_unique_index_is_plain(db):
    """A plain UNIQUE index on `case_number` (no WHERE, no expression) --
    required by `REFRESH MATERIALIZED VIEW CONCURRENTLY` (DATA-07, Plan 05).
    """
    with db.cursor() as cur:
        cur.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'crm_export_case_number_idx'"
        )
        indexdef = cur.fetchone()[0]
    assert "UNIQUE" in indexdef
    assert "WHERE" not in indexdef
    assert "case_number" in indexdef
