"""FastAPI `Depends` injection points reading objects stashed on `app.state`.

`app.state.pool`/`app.state.redis` are built once, at `src/api/main.py`'s
lifespan startup, and torn down at shutdown -- every route pulls them via
`Depends(get_pool)`/`Depends(get_sync_redis)` rather than importing a
module-level singleton, so `tests/conftest.py`'s `api_client` fixture can
swap in the shared test-session `pg_pool`/`redis_client` fixtures via
`app.dependency_overrides` without touching route code.

Auth dependencies (`get_current_user`, `require_role(...)`, and the shared
`decode_access_token` helper) are Plan 02's scope (API-06/API-07): a bearer
JWT is decoded with a pinned single-algorithm allowlist (never the token's
own `alg` header, Pitfall #6) and the role is read only from the verified
signature, never a client-supplied field (T-04-04).

Phase 07 (SEC-01/SEC-02) extends `decode_access_token` with a symmetric
`required_scope` gate so the same single decode path serves both the
header-bearer route (`get_current_user`, `required_scope=None`) and the
short-TTL `scope=="sse"` ticket minted by `POST /sse-token`
(`get_current_user_from_query`, `required_scope=SSE_SCOPE`) -- no second,
weaker decode path is introduced (T-04-01).
"""

from __future__ import annotations

import os

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer

from src.common.logging import get_logger

logger = get_logger(__name__)


def get_pool(request: Request):
    """The API's own `psycopg_pool.ConnectionPool`, built at lifespan startup."""
    return request.app.state.pool


def get_sync_redis(request: Request):
    """The API's own sync `redis.Redis` client, built at lifespan startup."""
    return request.app.state.redis


def get_redis_url() -> str:
    """`REDIS_URL` env var, defaulting to the compose Redis service."""
    return os.environ.get("REDIS_URL", "redis://localhost:6379/0")


# --- Auth (API-06/API-07) ----------------------------------------------

# JWT_SECRET falls back to the exact same demo value docker-compose.yml's
# `api` service already ships inline (D-02 posture: a labeled, deliberately
# weak demo default, never a leaked secret). This keeps `python -m pytest`
# and any bare `uvicorn` invocation outside compose importable without a
# manually exported env var, while compose/production can still override it.
JWT_SECRET = os.environ.get("JWT_SECRET", "dev-only-demo-secret-change-me")
JWT_ALGORITHM = os.environ.get("JWT_ALGORITHM", "HS256")
JWT_EXPIRE_MINUTES = int(os.environ.get("JWT_EXPIRE_MINUTES", "60"))

# SEC-01/SEC-02 (Phase 07): the SSE stream's own scoped, short-TTL ticket.
# `SSE_SCOPE` is the `scope` claim value that marks a token as "stream-only";
# `SSE_TICKET_EXPIRE_SECONDS` keeps the replay window for a `?token=`-leaked
# value (access logs/proxies) down to ~60s instead of the general token's
# 60-minute TTL. Same `os.environ.get(..., default)` convention as above.
SSE_SCOPE = "sse"
SSE_TICKET_EXPIRE_SECONDS = int(os.environ.get("SSE_TICKET_EXPIRE_SECONDS", "60"))

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/token")

credentials_exception = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Could not validate credentials",
    headers={"WWW-Authenticate": "Bearer"},
)


def decode_access_token(token: str, *, required_scope: str | None = None) -> dict:
    """Decode + verify a bearer token minted by `POST /token` or `POST
    /sse-token` (SEC-01/SEC-02, Phase 07).

    Always pins an explicit single-algorithm allowlist -- never derives the
    algorithm from the token's own header (T-04-01, Pitfall #6). `leeway=5`
    absorbs container clock skew: the ~60s SSE ticket TTL is proportionally
    far more clock-skew sensitive than the general 60-minute token, and 5s
    is harmless for the general token too (RESEARCH A3).

    `required_scope` is the single shared decode path's symmetric gate:
    - `required_scope=None` (the default, used by every header-bearer
      caller) means "this must be a plain/general bearer carrying NO
      `scope` claim at all" -- an `sse`-scoped ticket is rejected here just
      as hard as a general bearer is rejected below. This closes the
      ticket -> general-route replay direction (T-07-02).
    - `required_scope="sse"` (used only by the SSE query-param path) means
      "this must carry `scope == 'sse'`" -- a general bearer (or any other
      scope) is refused. This closes the general-bearer -> stream direction
      (T-07-03).

    Both branches raise the SAME shared `credentials_exception` instance
    used by every other failure mode in this function -- a scope failure
    is indistinguishable from any other "not authenticated" failure at the
    response-shape level (T-04-01's "one 401 shape" convention).
    """
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM], leeway=5)
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError) as exc:
        raise credentials_exception from exc

    sub = payload.get("sub")
    role = payload.get("role")
    if sub is None or role is None:
        raise credentials_exception

    scope = payload.get("scope")
    if required_scope is None:
        if scope is not None:
            raise credentials_exception  # a scoped ticket must not work as a general bearer
    elif scope != required_scope:
        raise credentials_exception  # a general bearer (or wrong scope) must not open the stream

    return {"sub": sub, "role": role}


def get_current_user(token: str = Depends(oauth2_scheme)) -> dict:
    """The authenticated identity for any gated route (D-03's boundary).

    `required_scope=None` -- a minted `sse` ticket (Phase 07) is refused
    here (T-07-02): scope confusion in the ticket-replay direction.
    """
    return decode_access_token(token, required_scope=None)


def get_current_user_from_query(token: str | None = None) -> dict:
    """The SSE query-param auth path (D-05, API-05).

    Browser `EventSource` cannot set an `Authorization` header, so the SSE
    route (`GET /jobs/{id}/events?token=...`) takes the token as a plain
    query parameter instead of a bearer header. Reuses
    `decode_access_token`'s pinned-algorithm allowlist verbatim (T-04-01) --
    there is no second, weaker decode path for this route. `token` is
    optional at the FastAPI-signature level (rather than a required query
    param) so a wholly missing `?token=...` raises the SAME 401
    `credentials_exception` as a bad one, instead of FastAPI's generic 422
    validation error -- both are "not authenticated," not two different
    failure shapes.

    `required_scope=SSE_SCOPE` (Phase 07, SEC-02): a general/scope-less
    bearer is refused here (T-07-03) -- only a minted `sse` ticket opens
    the stream.
    """
    if not token:
        raise credentials_exception
    return decode_access_token(token, required_scope=SSE_SCOPE)


def require_role(role: str):
    """Dependency factory: 403s unless the verified JWT's role matches.

    The role comes only from `get_current_user`'s signature-verified
    payload, never a client-supplied field (T-04-04, API-07).
    """

    def _checker(user: dict = Depends(get_current_user)) -> dict:
        if user["role"] != role:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return user

    return _checker
