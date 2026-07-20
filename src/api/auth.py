"""Owns `POST /token` (OAuth2 password flow, API-06).

Verifies a seeded `users` row via `bcrypt.checkpw` and mints an HS256 JWT
(`sub` + `role` + `exp`) via PyJWT. The unknown-username and
wrong-password branches raise the SAME 401 -- no username enumeration
(T-04-02). This route is unauthenticated by necessity (D-03); it is the
only user endpoint (D-06 -- no registration, no password-change, no user
CRUD).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm

from src.api.deps import JWT_ALGORITHM, JWT_EXPIRE_MINUTES, JWT_SECRET, get_pool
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
