"""Owns `POST /token` (OAuth2 password flow, API-06) and `POST /sse-token`
(SEC-01, Phase 07).

Verifies a seeded `users` row via `bcrypt.checkpw` and mints an HS256 JWT
(`sub` + `role` + `exp`) via PyJWT. The unknown-username and
wrong-password branches raise the SAME 401 -- no username enumeration
(T-04-02). This route is unauthenticated by necessity (D-03); it is the
only user endpoint (D-06 -- no registration, no password-change, no user
CRUD).

`POST /sse-token` mints a short-TTL (~60s) `scope=="sse"` ticket for a
header-authenticated caller, gated by the existing `Depends(get_current_user)`
-- no new auth mechanism, no new signing key. Originally closed
`06-SECURITY.md`'s AR-06-WR05 residual-medium finding by keeping a leaked
ticket's replay window short; Phase 09 (D-22) closes the same finding at
its source by retiring the query-parameter transport entirely -- the
ticket now rides only in an `Authorization: Bearer` header, never a URL.
The short TTL remains valuable defense-in-depth regardless of transport
(T-07-01).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm

from src.api.deps import (
    JWT_ALGORITHM,
    JWT_EXPIRE_MINUTES,
    JWT_SECRET,
    SSE_SCOPE,
    SSE_TICKET_EXPIRE_SECONDS,
    get_current_user,
    get_pool,
)
from src.common.logging import get_logger

logger = get_logger(__name__)
router = APIRouter()

_INCORRECT_CREDENTIALS_EXCEPTION = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Incorrect username or password",
    headers={"WWW-Authenticate": "Bearer"},
)

_LOOKUP_SQL = "SELECT password_hash, role FROM users WHERE username = %(username)s"


@router.post("/token")
def login(form: OAuth2PasswordRequestForm = Depends(), pool=Depends(get_pool)):
    with pool.connection() as conn:
        row = conn.execute(_LOOKUP_SQL, {"username": form.username}).fetchone()

    if row is None:
        # Unknown username -- identical 401 to a wrong password, below.
        raise _INCORRECT_CREDENTIALS_EXCEPTION

    password_hash, role = row
    if not bcrypt.checkpw(form.password.encode("utf-8"), password_hash.encode("utf-8")):
        raise _INCORRECT_CREDENTIALS_EXCEPTION

    expire = datetime.now(timezone.utc) + timedelta(minutes=JWT_EXPIRE_MINUTES)
    token = jwt.encode(
        {"sub": form.username, "role": role, "exp": expire},
        JWT_SECRET,
        algorithm=JWT_ALGORITHM,
    )
    logger.info("issued access token", extra={"username": form.username, "role": role})
    return {"access_token": token, "token_type": "bearer"}


@router.post("/sse-token")
def mint_sse_ticket(user: dict = Depends(get_current_user)):
    """Mint a short-TTL `scope=="sse"` ticket for the caller's own identity
    (SEC-01, T-07-01/T-07-02). `Depends(get_current_user)` already 401s an
    unauthenticated request for free -- `OAuth2PasswordBearer`'s
    `auto_error` defaults to `True` -- and, since `get_current_user` calls
    `decode_access_token(token, required_scope=None)`, a caller presenting
    an existing `sse` ticket as its own bearer is refused here too: no
    scope self-escalation loop. No new secret/algorithm: reuses
    `JWT_SECRET`/`JWT_ALGORITHM` exactly as `POST /token` does.
    """
    expire = datetime.now(timezone.utc) + timedelta(seconds=SSE_TICKET_EXPIRE_SECONDS)
    token = jwt.encode(
        {"sub": user["sub"], "role": user["role"], "scope": SSE_SCOPE, "exp": expire},
        JWT_SECRET,
        algorithm=JWT_ALGORITHM,
    )
    # Never log the token value itself (WR-05 redaction posture).
    logger.info("issued sse ticket", extra={"username": user["sub"], "role": user["role"]})
    return {"access_token": token, "token_type": "bearer"}
