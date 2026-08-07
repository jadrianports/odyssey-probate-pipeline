"""SQL-layer provenance guard (DATA-04, DATA-05, quick task 260807-vfx).

`ValidatedCase`'s type layer and `_run_case_upsert`'s completeness-guard SQL
belt (`tests/test_upsert_completeness_guard.py`) both protect a stored row's
CONTENT from being blanked by a bad parse. Neither protects a stored row's
PROVENANCE: nothing stops a replay job's `ON CONFLICT DO UPDATE` from
overwriting a genuinely-populated LIVE row with a genuinely-populated REPLAY
row, because the anonymized replay fixtures carry real `case_number`/
`case_id` values (`src/data/ingest.py`'s module docstring) and collide on the
exact ON CONFLICT keys the live harvest uses. This already happened: on
2026-08-02 08:44 a replay job overwrote two of the 212 real rows
(`26-50281-P`, `26-50289-P`), corrupting `case_type` in the process.

This module proves a second, independent SQL-layer guard closes that gap --
mirroring `test_upsert_completeness_guard.py`'s own argument for why a
second, independent belt is needed even though the type layer already
exists: the type layer is only as strong as every call site that remembers
to use it, and `provenance_write_allowed`/`case_provenance_write_allowed`
make the refusal a property of the SQL itself, not of Python discipline.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.requires_postgres


# ---------------------------------------------------------------------------
# Task 1: the two SQL guard functions' truth table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stored, incoming, expected",
    [
        ("replay", "replay", True),
        ("live", "replay", False),
        (None, "replay", False),
        ("live", "live", True),
        (None, "live", True),
        ("replay", "live", True),
        ("live", None, False),
    ],
)
def test_provenance_write_allowed_truth_table(db, stored, incoming, expected):
    result = db.execute(
        "SELECT provenance_write_allowed(%s, %s)", (stored, incoming)
    ).fetchone()[0]
    assert result is expected


def test_case_provenance_write_allowed_agrees_with_the_direct_call(db):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id, provenance) VALUES (%s, %s, %s)",
            ("26-90001-P", "CID-90001", "live"),
        )
    db.commit()

    direct = db.execute(
        "SELECT provenance_write_allowed(%s, %s)", ("live", "replay")
    ).fetchone()[0]
    via_case = db.execute(
        "SELECT case_provenance_write_allowed(%s, %s)", ("26-90001-P", "replay")
    ).fetchone()[0]
    assert via_case == direct is False


def test_case_provenance_write_allowed_for_a_nonexistent_case_refuses_replay(db):
    result = db.execute(
        "SELECT case_provenance_write_allowed(%s, %s)", ("26-NONEXISTENT-P", "replay")
    ).fetchone()[0]
    assert result is False


def test_provenance_check_constraint_rejects_bogus_value_accepts_null(db):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id) VALUES (%s, %s)",
            ("26-90002-P", "CID-90002"),
        )
    db.commit()

    import psycopg

    with pytest.raises(psycopg.errors.CheckViolation):
        with db.cursor() as cur:
            cur.execute(
                "UPDATE cases SET provenance = %s WHERE case_number = %s",
                ("bogus", "26-90002-P"),
            )
    db.rollback()

    with db.cursor() as cur:
        cur.execute(
            "UPDATE cases SET provenance = NULL WHERE case_number = %s",
            ("26-90002-P",),
        )
    db.commit()
