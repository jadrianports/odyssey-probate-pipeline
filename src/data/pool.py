"""The single shared `psycopg_pool.ConnectionPool` accessor (DATA-03).

Every later Phase 2 plan (03-07) imports `build_pool()` -- nothing in this
phase opens an ad-hoc `psycopg.connect()` outside this module. The pool
object itself (`ConnectionPool` and its `connection()` context manager) is
thread-safe by design [Context7-verified, RESEARCH.md Common Pitfalls
Pitfall 6] -- do NOT wrap `pool.connection()` calls in a manual
`threading.Lock`. That caution belongs to the Odyssey/ASP.NET session-lock
finding (Phase 1), not to Postgres/psycopg.
"""

from __future__ import annotations

import os

from psycopg_pool import ConnectionPool

# Sized min=4/max=12 per CLAUDE.md's rule of thumb (steady-state concurrent
# DB users = worker pool + reaper + API headroom; max = burst ceiling). The
# Phase 3 worker pool this sizing was reserved for now exists, resolving the
# Phase 2 min=2/max=8 note that used to sit here.
_DEFAULT_MIN_SIZE = 4
_DEFAULT_MAX_SIZE = 12


def build_pool(dsn: str | None = None) -> ConnectionPool:
    """Build and open a `ConnectionPool` for Postgres.

    Resolves the DSN from `dsn`, else the `DATABASE_URL` env var. Raises a
    clear `RuntimeError` rather than silently defaulting to a wrong host
    when neither is supplied.
    """
    resolved_dsn = dsn or os.environ.get("DATABASE_URL")
    if not resolved_dsn:
        raise RuntimeError(
            "build_pool() requires a DSN: pass dsn=... or set the DATABASE_URL "
            "env var (e.g. postgresql://odyssey:odyssey@localhost:5433/odyssey)."
        )
    return ConnectionPool(
        resolved_dsn,
        min_size=_DEFAULT_MIN_SIZE,
        max_size=_DEFAULT_MAX_SIZE,
        open=True,
    )
