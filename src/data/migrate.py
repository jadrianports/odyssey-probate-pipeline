"""Numbered-.sql migration runner with a `schema_migrations` apply-once ledger (DATA-02).

Applies `migrations/*.sql` in filename order exactly once, tracked in a
`schema_migrations` table living in the same transactional system as the
schema it tracks (RESEARCH.md Don't Hand-Roll -- not a side JSON file that
can drift after a partial failure). Each file applies inside one
transaction; a failure rolls back that file's DDL and stops the run, so
`schema_migrations` never records a file that didn't fully apply
(threat T-02-08).

The runner never interpolates a filename or any other value directly into
executed SQL -- migration file contents are trusted, developer-authored
DDL (threat T-02-01); the `schema_migrations` bookkeeping INSERT is
parameterized (psycopg `%s` binding), never string-built.

Two call shapes, both used elsewhere in this phase: `run(pool)` for callers
that already hold a `ConnectionPool` (the conftest fixture), and
`run_migrations(dsn)` for callers that only have a DSN (the ingest CLI,
Plan 06). Also runnable directly: `python -m src.data.migrate` reads
`DATABASE_URL`.
"""

from __future__ import annotations

import os
from pathlib import Path

from psycopg import Connection
from psycopg_pool import ConnectionPool

from src.data.pool import build_pool

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent.parent / "migrations"

_CREATE_LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename    TEXT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def _discover_migrations() -> list[Path]:
    """Numbered `.sql` files under `migrations/`, sorted by filename so the
    leading `NNNN_` prefix gives deterministic apply order.
    """
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


def apply_migrations(conn: Connection) -> list[str]:
    """Apply any not-yet-recorded `migrations/*.sql` files on `conn`, in
    filename order. Returns the filenames applied this call (empty if the
    schema was already up to date -- proves apply-once idempotency).
    """
    with conn.cursor() as cur:
        cur.execute(_CREATE_LEDGER_SQL)
    conn.commit()

    with conn.cursor() as cur:
        cur.execute("SELECT filename FROM schema_migrations")
        already_applied = {row[0] for row in cur.fetchall()}

    applied: list[str] = []
    for path in _discover_migrations():
        if path.name in already_applied:
            continue
        sql = path.read_text(encoding="utf-8")
        with conn.cursor() as cur:
            cur.execute(sql)
            cur.execute(
                "INSERT INTO schema_migrations (filename) VALUES (%s)",
                (path.name,),
            )
        conn.commit()
        applied.append(path.name)
    return applied


def run(pool: ConnectionPool) -> list[str]:
    """Apply pending migrations using a connection drawn from `pool`."""
    with pool.connection() as conn:
        return apply_migrations(conn)


def run_migrations(dsn: str | None = None) -> list[str]:
    """Apply pending migrations against `dsn` (or the `DATABASE_URL` env
    var), opening and closing its own short-lived pool. This is the shape
    the ingest CLI (Plan 06) and `python -m src.data.migrate` both use.
    """
    pool = build_pool(dsn=dsn)
    try:
        return run(pool)
    finally:
        pool.close()


if __name__ == "__main__":
    applied_files = run_migrations(dsn=os.environ.get("DATABASE_URL"))
    if applied_files:
        print(f"Applied {len(applied_files)} migration(s): {', '.join(applied_files)}")
    else:
        print("No pending migrations.")
