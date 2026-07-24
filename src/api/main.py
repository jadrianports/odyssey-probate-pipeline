"""FastAPI app entrypoint: lifespan wiring (pool/redis/migrations/seed),
CORS posture, error-handler installation, and router registration.

Bootstrap sequence mirrors `src/queue/worker.py::main()`'s own
migrate -> build_pool -> build a Redis client shape (RESEARCH.md/
04-PATTERNS.md), adapted to FastAPI's `lifespan` context manager instead of
a CLI `main()`. The API is its own OS process and opens its OWN
`ConnectionPool` (never shares one across a process boundary,
04-RESEARCH.md Open Q2).

Every later Phase 4 plan fills one of the five router stubs in place --
this module is not touched again to add a route.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import redis as redis_module
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.api import auth, cases, health, jobs, sse
from src.api.errors import install_exception_handlers
from src.common.logging import get_logger
from src.data.migrate import run_migrations
from src.data.pool import build_pool
from src.data.seed_users import seed_users
from src.webhook.consumer import consume_webhooks
from src.webhook.signing import _DEV_DEFAULT_SECRET

logger = get_logger(__name__)

# Bounded wait for the webhook consumer task to notice `stop.set()` on its
# own (XREADGROUP's block window, Plan 08) before cancelling it outright --
# keeps shutdown fast and avoids an orphaned task / "destroyed but pending"
# warning either way.
_WEBHOOK_TASK_SHUTDOWN_TIMEOUT_SECONDS = 6.0


def _env_flag(name: str, default: bool = False) -> bool:
    """Copied verbatim from `src.queue.worker` -- see that module for the
    original. Kept as a small standalone helper here rather than an
    import so `src/api/main.py` never depends on the worker/reaper
    process's own module for a one-line utility."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _cors_origins() -> list[str]:
    """`CORS_ALLOW_ORIGINS` is a comma-separated allowlist; unset/empty means
    no cross-origin access at all (D-29's safe default -- same-origin via
    Phase 6 nginx in production; the escape hatch is for a standalone Vite
    dev server)."""
    raw = os.environ.get("CORS_ALLOW_ORIGINS", "")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    dsn = os.environ.get("DATABASE_URL")
    run_migrations(dsn=dsn)

    pool = build_pool(dsn=dsn)
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    redis_client = redis_module.Redis.from_url(redis_url, decode_responses=True)

    seed_users(pool)

    app.state.pool = pool
    app.state.redis = redis_client

    # Webhook delivery (API-08, D-18): a lifespan-managed background task,
    # mirroring src/queue/worker.py's WorkerPoolHandle stop-event-then-join
    # shutdown shape. WEBHOOK_URL unset -> consume_webhooks returns almost
    # immediately (D-21 no-op) -- the task still exists and is still
    # awaited/cancelled cleanly on shutdown, so there is never an orphaned
    # task either way.
    webhook_url = os.environ.get("WEBHOOK_URL")
    if webhook_url and os.environ.get("WEBHOOK_SECRET", _DEV_DEFAULT_SECRET) == _DEV_DEFAULT_SECRET:
        logger.warning(
            "signing outbound webhooks with the dev-default WEBHOOK_SECRET -- "
            "set WEBHOOK_SECRET in production (D-08)"
        )

    webhook_stop = asyncio.Event()
    webhook_task = asyncio.create_task(consume_webhooks(redis_url, webhook_url, webhook_stop))
    app.state.webhook_task = webhook_task

    logger.info("API startup complete")
    try:
        yield
    finally:
        webhook_stop.set()
        try:
            await asyncio.wait_for(webhook_task, timeout=_WEBHOOK_TASK_SHUTDOWN_TIMEOUT_SECONDS)
        except TimeoutError:
            webhook_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await webhook_task
        redis_client.close()
        pool.close()
        logger.info("API shutdown complete")


app = FastAPI(lifespan=lifespan, title="Odyssey Probate API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

install_exception_handlers(app)

app.include_router(auth.router)
app.include_router(jobs.router)
app.include_router(cases.router)
app.include_router(sse.router)
app.include_router(health.router)
