"""Env-var operator account seeder for the `users` table (D-01/D-02).

Reads `ADMIN_PASSWORD`/`VIEWER_PASSWORD` from the environment, bcrypt-hashes
each, and inserts a corresponding `admin`/`viewer` row via
`INSERT ... ON CONFLICT (username) DO NOTHING` -- idempotent and safe to call
on every API process startup (`src/api/main.py`'s lifespan), not just a
fresh database. Username == role name for both seeded accounts (D-06:
seeded accounts only, no registration).

If a password env var is unset, that account is skipped with an info log --
this is a benign, expected state (e.g. a CI/test process that never reads
these vars), not a crash-worthy condition; it only protects OPS-01's "clean
`docker compose up` -> working login in ~60s" claim when the vars ARE set,
which is the compose default (D-02).

Never logs a password or its bcrypt hash -- only username/role, matching
`src/common/logging.py`'s no-PII/no-secret-value discipline (T-04-09).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import bcrypt

from src.common.logging import get_logger

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

logger = get_logger(__name__)

_SEED_ACCOUNTS = (
    ("admin", "admin", "ADMIN_PASSWORD"),
    ("viewer", "viewer", "VIEWER_PASSWORD"),
)

_INSERT_SQL = """
INSERT INTO users (username, password_hash, role)
VALUES (%(username)s, %(password_hash)s, %(role)s)
ON CONFLICT (username) DO NOTHING
"""


def seed_users(pool: "ConnectionPool") -> None:
    """Idempotently seed the admin/viewer accounts from the environment.

    Safe to call every process startup: an already-seeded account is a
    no-op via `ON CONFLICT (username) DO NOTHING`; an unset password env
    var skips that account (info-logged) rather than raising.
    """
    for username, role, env_var in _SEED_ACCOUNTS:
        password = os.environ.get(env_var)
        if not password:
            logger.info(
                "skipping user seed: %s unset",
                env_var,
                extra={"username": username, "role": role},
            )
            continue

        password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    _INSERT_SQL,
                    {"username": username, "password_hash": password_hash, "role": role},
                )
            conn.commit()
        logger.info("seeded user (or already present)", extra={"username": username, "role": role})
