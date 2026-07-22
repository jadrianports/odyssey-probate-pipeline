"""Shared pytest fixtures and path helpers.

Extended by Plan 07 with two loaders over the fixture set Plan 07's `capture.py`
produced -- kept deliberately distinct per D-12: the stateless happy-path set and
the scripted scenario set must never be mixed by a shared loader, or the
scenario set's whole reason for existing (a stateless semantic key cannot return
two different responses for the same request) is defeated by accident.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import bcrypt
import httpx
import psycopg
import pytest
import redis
from fastapi.testclient import TestClient
from psycopg import sql

from src.api.deps import get_pool, get_sync_redis
from src.api.main import app as fastapi_app
from src.data.migrate import run as run_migrations
from src.data.pool import build_pool

FIXTURES_DIR = Path(__file__).parent / "fixtures"
HAPPY_PATH_DIR = FIXTURES_DIR / "happy_path"
SCENARIOS_DIR = FIXTURES_DIR / "scenarios"

# Deliberately OFF the demo stack (D-12): same server/port as
# docker-compose.yml's postgres service (host port 5433), but a distinct
# database (`odyssey_test`, not `odyssey`) so the `db` fixture's TRUNCATE
# teardown can never reach the demo stack's seeded rows. `pg_pool` below
# creates this database on demand if it does not exist yet. Override with
# TEST_DATABASE_URL (e.g. in CI, to point at its own service containers).
_TEST_DATABASE_URL_DEFAULT = "postgresql://odyssey:odyssey@localhost:5433/odyssey_test"

# Deliberately OFF the demo stack (D-12): port 6380 is the REDIS_PORT
# default plan 06-04 publishes in docker-compose.yml/.env.example (the demo
# stack's own services still talk to Redis internally at redis:6379/0);
# logical DB 15 (not 0, which every compose service uses) keeps test keys
# from colliding with the demo's Stream/Pub-Sub keys. Override with
# REDIS_URL (e.g. in CI, to point at its own service containers).
_TEST_REDIS_URL_DEFAULT = "redis://localhost:6380/15"

# Tables truncated between `requires_postgres` tests. The Phase 2 migrations
# create parties/cases/job_runs; Phase 3 Plan 01's migrations add
# jobs/work_items (queue substrate). The truncate is checked against
# information_schema rather than assumed to exist, so it still no-ops
# cleanly for any DB test that runs before the schema fixture applies
# migrations (RESEARCH.md Wave 0 Gaps; 02-01-PLAN.md Task 3 acceptance
# criteria).
_TRUNCATE_TABLES = ("parties", "cases", "job_runs", "work_items", "jobs", "users")


@pytest.fixture(scope="session")
def redis_client():
    """Session-scoped `redis.Redis` client for `requires_redis` tests.

    Points at `REDIS_URL`, defaulting to the compose Redis service. Mirrors
    `pg_pool`'s shape, but with no migration-equivalent step -- Redis holds
    no schema to apply first (RESEARCH.md Wave 0 Gaps).
    """
    url = os.environ.get("REDIS_URL", _TEST_REDIS_URL_DEFAULT)
    client = redis.Redis.from_url(url, decode_responses=True)
    yield client
    client.close()


def _ensure_database_exists(dsn: str) -> None:
    """Create the database named in `dsn` if it does not exist yet (T-06-02).

    Connects to the same server's `postgres` maintenance database with
    `autocommit=True` (`CREATE DATABASE` cannot run inside a transaction
    block), checks `pg_database` for a matching row, and issues `CREATE
    DATABASE` only when absent. A concurrent creation racing this check is
    caught narrowly as `psycopg.errors.DuplicateDatabase` -- benign, not
    swallowed as a bare `except Exception` (`tests/test_no_silent_except.py`'s
    AST gate forbids that in `src/`; this file follows the same discipline).
    Every other `psycopg.Error` propagates.

    `dbname` cannot be bound as a `%s` parameter (psycopg's parameter
    binding only covers values, not identifiers), so `CREATE DATABASE` is
    built with `psycopg.sql.Identifier` (WR-03, 06-REVIEW.md) rather than an
    f-string -- matching the project's stated SQL discipline elsewhere
    ("All SQL is bound via `%(name)s` parameters, never f-string-built") and
    correctly quoting/escaping `dbname` even if it ever contains a `"`.
    """
    target = psycopg.conninfo.conninfo_to_dict(dsn)
    dbname = target["dbname"]
    maintenance_dsn = psycopg.conninfo.make_conninfo(**{**target, "dbname": "postgres"})
    with psycopg.connect(maintenance_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,))
            exists = cur.fetchone() is not None
        if not exists:
            try:
                with conn.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
            except psycopg.errors.DuplicateDatabase:
                pass


@pytest.fixture(scope="session")
def pg_pool():
    """Session-scoped `psycopg_pool.ConnectionPool` for `requires_postgres` tests.

    Points at `TEST_DATABASE_URL`, defaulting to the suite's own
    `odyssey_test` database (D-12) -- never the demo stack's `odyssey`
    database. Self-provisions that database on a fresh clone's first run
    (`_ensure_database_exists`) so a developer who has never created a test
    database does not just get a connection error. This is the one pool
    every `requires_postgres`-marked test shares -- see DATA-03 and
    `src/data/pool.py`. Applies pending migrations once, at session start,
    via `src.data.migrate.run` (DATA-02) so the schema exists for every DB
    test in the run.
    """
    dsn = os.environ.get("TEST_DATABASE_URL", _TEST_DATABASE_URL_DEFAULT)
    _ensure_database_exists(dsn)
    pool = build_pool(dsn=dsn)
    run_migrations(pool)
    yield pool
    pool.close()


@pytest.fixture
def db(pg_pool):
    """Function-scoped connection with truncate-between-tests isolation.

    Transaction-rollback isolation is rejected (RESEARCH.md Pattern 3 /
    Pitfall 2): `REFRESH MATERIALIZED VIEW CONCURRENTLY` (Plan 05) cannot run
    inside a transaction block, so tests need a committed, clean table state
    between runs rather than a wrapping rollback. Teardown truncates only the
    tables that actually exist yet (`information_schema` lookup), so it is a
    clean no-op before the migrations that create them have run.
    """
    with pg_pool.connection() as conn:
        try:
            yield conn
        finally:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name = ANY(%s)",
                    (list(_TRUNCATE_TABLES),),
                )
                existing = [row[0] for row in cur.fetchall()]
                if existing:
                    cur.execute(f"TRUNCATE {', '.join(existing)} RESTART IDENTITY CASCADE")
            conn.commit()


_SEEDED_ADMIN_PASSWORD = "test-admin-pw"
_SEEDED_VIEWER_PASSWORD = "test-viewer-pw"


@pytest.fixture
def api_client(pg_pool, redis_client):
    """`fastapi.testclient.TestClient` wrapping `src.api.main.app`, with
    `get_pool`/`get_sync_redis` overridden to the SAME session-scoped
    `pg_pool`/`redis_client` fixtures every other `requires_postgres`/
    `requires_redis` test shares (04-CONTEXT.md key_links) -- never a
    second pool/client built from env vars during tests. Deliberately not
    entered as `with TestClient(app) as client:` -- the real FastAPI
    `lifespan` (migrations + its own `build_pool()` + `seed_users`) is not
    exercised here; routes read the DB/Redis exclusively through the
    overridden `Depends`, so `app.state.pool`/`app.state.redis` are never
    needed by a route under test.
    """
    fastapi_app.dependency_overrides[get_pool] = lambda: pg_pool
    fastapi_app.dependency_overrides[get_sync_redis] = lambda: redis_client
    client = TestClient(fastapi_app)
    yield client
    fastapi_app.dependency_overrides.clear()


@pytest.fixture
def seeded_users(db):
    """Function-scoped: inserts one admin + one viewer row into `users`
    with known bcrypt-hashed passwords (mirrors `_seed_job`'s
    `db.cursor()`/`db.commit()` shape, 04-PATTERNS.md Test Patterns), and
    returns the plaintext creds so an auth test can exercise `POST /token`.
    """
    accounts = {"admin": _SEEDED_ADMIN_PASSWORD, "viewer": _SEEDED_VIEWER_PASSWORD}
    with db.cursor() as cur:
        for username, password in accounts.items():
            password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode(
                "utf-8"
            )
            cur.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (%s, %s, %s) "
                "ON CONFLICT (username) DO NOTHING",
                (username, password_hash, username),
            )
    db.commit()
    return {
        "admin": {"username": "admin", "password": _SEEDED_ADMIN_PASSWORD},
        "viewer": {"username": "viewer", "password": _SEEDED_VIEWER_PASSWORD},
    }


def fixture_path(*parts: str) -> Path:
    """Return the absolute path to a fixture file under tests/fixtures/."""
    return FIXTURES_DIR.joinpath(*parts)


def load_fixture(*parts: str) -> str:
    """Read a fixture file under tests/fixtures/ as UTF-8 text."""
    return fixture_path(*parts).read_text(encoding="utf-8")


def load_happy_path_fixtures() -> dict[tuple, httpx.Response]:
    """Load every happy-path fixture into the `{semantic_key: httpx.Response}`
    mapping Plan 08's `FixtureReplayTransport` consumes (D-08).

    Reconstructs each fixture's semantic key from its `.json` sidecar -- the
    same key `src/replay/capture.py` derived the fixture's filename from -- so
    capture and replay agree by construction, not by convention (this plan's
    own stated goal). The key tuple shape matches
    `src.replay.keys.semantic_key`'s return type exactly:
    `(method, url_without_query_noise, sorted whitelisted field pairs)`.
    """
    mapping: dict[tuple, httpx.Response] = {}
    for sidecar_path in sorted(HAPPY_PATH_DIR.glob("*.json")):
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        html_path = sidecar_path.with_suffix(".html")
        html = html_path.read_text(encoding="utf-8")
        key_info = sidecar["semantic_key"]
        key = (
            key_info["method"],
            key_info["url"],
            tuple(sorted(key_info["fields"].items())),
        )
        request = httpx.Request(key_info["method"], sidecar["request_url"])
        mapping[key] = httpx.Response(200, request=request, text=html)
    return mapping


def load_scenario(name: str) -> dict:
    """Load a named scripted scenario sequence declaration (D-12) from
    `tests/fixtures/scenarios/manifest.json`.

    Returns the manifest entry with every `fixture` path resolved to loaded HTML
    text (relative to `tests/fixtures/scenarios/`, or `../happy_path/...` for an
    entry that intentionally reuses a real happy-path detail fixture rather than
    duplicating it -- see the `session-expiry-then-success` entry). A `blocked`
    entry has `kind: "transport-directive"` and no `sequence`/`fixture` key at
    all -- it is a directive to raise a transport exception, not an HTML body.

    Kept as a distinct function from `load_happy_path_fixtures` -- see this
    module's docstring for why the two must never be merged into one loader.
    """
    manifest = json.loads((SCENARIOS_DIR / "manifest.json").read_text(encoding="utf-8"))
    entry = dict(manifest["scenarios"][name])
    if entry.get("kind") == "sequence":
        resolved_sequence = []
        for step in entry["sequence"]:
            resolved_step = dict(step)
            resolved_step["html"] = (SCENARIOS_DIR / step["fixture"]).resolve().read_text(
                encoding="utf-8"
            )
            resolved_sequence.append(resolved_step)
        entry["sequence"] = resolved_sequence
    elif entry.get("kind") == "single":
        entry["html"] = (SCENARIOS_DIR / entry["fixture"]).read_text(encoding="utf-8")
    return entry
