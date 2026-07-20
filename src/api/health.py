"""Owns `GET /healthz`, `GET /metrics` (API-09/API-10) -- `/metrics` filled
by a later task in this same plan.

`/healthz` (D-15/D-16/D-17) probes db, redis, and the Odyssey portal as
THREE INDEPENDENT checks: the 200-vs-503 status code is keyed off db AND
redis only -- the portal is informational and rides in the body, never the
status code, and is skipped entirely (never DOWN) when `REPLAY` is set, so
a no-VPN reviewer machine never sees a red healthcheck (OPS-01).

This route is unauthenticated by necessity (D-03) -- a container
healthcheck cannot log in.
"""

from __future__ import annotations

import os

import httpx
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from src.api.deps import get_pool, get_sync_redis
from src.common.logging import get_logger

logger = get_logger(__name__)
router = APIRouter()

# Same literal src/sources/odyssey/httpx_source.py::BASE uses -- duplicated
# here rather than imported so this unauthenticated, informational-only
# reachability probe doesn't pull that module's full transport/session/
# retry machinery into the API process's health-check import graph.
_PORTAL_URL = "https://odyssey.mctx.org"
_PORTAL_PROBE_TIMEOUT_SECONDS = 3.0


def _env_flag(name: str, default: bool = False) -> bool:
    """Copied verbatim from `src.queue.worker`/`src.api.main` -- see those
    modules for the original. Kept standalone here too rather than
    imported, so `src/api/health.py` doesn't depend on either module for a
    one-line env-parsing utility."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _check_db(pool) -> bool:
    """`SELECT 1` through the shared pool -- any exception means DOWN."""
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        logger.warning("healthz: db check failed", exc_info=True)
        return False


def _check_redis(redis_client) -> bool:
    """`PING` the shared sync client -- any exception means DOWN."""
    try:
        return bool(redis_client.ping())
    except Exception:
        logger.warning("healthz: redis check failed", exc_info=True)
        return False


def _check_portal_live() -> str:
    """Cheap, short-timeout live reachability probe of the Odyssey host.

    Informational only (D-15) -- any exception or 5xx is reported as
    "down" but never raised, and this result never changes /healthz's
    status code."""
    try:
        response = httpx.head(_PORTAL_URL, timeout=_PORTAL_PROBE_TIMEOUT_SECONDS)
        return "down" if response.status_code >= 500 else "up"
    except Exception:
        return "down"


def _check_portal() -> str:
    """Replay-aware (D-16): reports "skipped" rather than probing live
    whenever `REPLAY` is set, so a no-VPN reviewer machine never sees a
    portal-caused red /healthz."""
    if _env_flag("REPLAY"):
        return "skipped"
    return _check_portal_live()


@router.get("/healthz")
def healthz(pool=Depends(get_pool), redis_client=Depends(get_sync_redis)):
    db_ok = _check_db(pool)
    redis_ok = _check_redis(redis_client)
    portal_status = _check_portal()
    body = {"db": db_ok, "redis": redis_ok, "portal": portal_status}
    status_code = 200 if (db_ok and redis_ok) else 503
    return JSONResponse(body, status_code=status_code)
