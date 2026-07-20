"""FastAPI `Depends` injection points reading objects stashed on `app.state`.

`app.state.pool`/`app.state.redis` are built once, at `src/api/main.py`'s
lifespan startup, and torn down at shutdown -- every route pulls them via
`Depends(get_pool)`/`Depends(get_sync_redis)` rather than importing a
module-level singleton, so `tests/conftest.py`'s `api_client` fixture can
swap in the shared test-session `pg_pool`/`redis_client` fixtures via
`app.dependency_overrides` without touching route code.

Auth dependencies (`get_current_user`, `require_role(...)`) are added by
Plan 02 (API-06/API-07) -- not this plan's scope.
"""

from __future__ import annotations

import os

from fastapi import Request


def get_pool(request: Request):
    """The API's own `psycopg_pool.ConnectionPool`, built at lifespan startup."""
    return request.app.state.pool


def get_sync_redis(request: Request):
    """The API's own sync `redis.Redis` client, built at lifespan startup."""
    return request.app.state.redis


def get_redis_url() -> str:
    """`REDIS_URL` env var, defaulting to the compose Redis service."""
    return os.environ.get("REDIS_URL", "redis://localhost:6379/0")
