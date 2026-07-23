"""Auth tests -- token issuance, username-enumeration resistance, and the
RBAC role gate (API-06, API-07).

Covers 04-02-PLAN.md's three tasks: `decode_access_token`/`require_role`
(deps.py, Task 1), `POST /token` (auth.py, Task 2), and the token-issuance +
enumeration + role-gate tests themselves (Task 3). Uses the shared
`api_client`/`seeded_users` fixtures from `tests/conftest.py` -- never a
second pool/client built from env vars.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jwt
import pytest

from src.api.deps import JWT_ALGORITHM, JWT_SECRET, SSE_SCOPE, decode_access_token, require_role

pytestmark = pytest.mark.requires_postgres


def _make_token(sub: str, role: str, *, expires_delta: timedelta) -> str:
    payload = {
        "sub": sub,
        "role": role,
        "exp": datetime.now(timezone.utc) + expires_delta,
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _make_sse_ticket(sub: str, role: str, *, expires_delta: timedelta) -> str:
    payload = {
        "sub": sub,
        "role": role,
        "scope": SSE_SCOPE,
        "exp": datetime.now(timezone.utc) + expires_delta,
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def test_decode_access_token_rejects_expired():
    expired = _make_token("admin", "admin", expires_delta=timedelta(minutes=-5))

    with pytest.raises(Exception) as exc_info:
        decode_access_token(expired)

    assert exc_info.value.status_code == 401


def test_decode_access_token_accepts_valid_token():
    token = _make_token("admin", "admin", expires_delta=timedelta(minutes=60))

    claims = decode_access_token(token)

    assert claims == {"sub": "admin", "role": "admin"}


def test_ticket_rejected_as_bearer():
    """SEC-02's symmetric direction (T-07-02, RESEARCH Pitfall 3): a minted
    `sse`-scoped ticket must not work as a general bearer -- `required_scope`
    defaults to `None`, which rejects any token carrying `scope=="sse"`.
    """
    ticket = _make_sse_ticket("admin", "admin", expires_delta=timedelta(seconds=60))

    with pytest.raises(Exception) as exc_info:
        decode_access_token(ticket)

    assert exc_info.value.status_code == 401


def test_decode_access_token_rejects_wrong_signing_key():
    payload = {
        "sub": "admin",
        "role": "admin",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=60),
    }
    wrong_key_token = jwt.encode(payload, "not-the-real-secret", algorithm=JWT_ALGORITHM)

    with pytest.raises(Exception) as exc_info:
        decode_access_token(wrong_key_token)

    assert exc_info.value.status_code == 401


def test_require_role_refuses_viewer_allows_admin():
    checker = require_role("admin")

    with pytest.raises(Exception) as exc_info:
        checker(user={"sub": "viewer", "role": "viewer"})
    assert exc_info.value.status_code == 403

    result = checker(user={"sub": "admin", "role": "admin"})
    assert result == {"sub": "admin", "role": "admin"}


def test_token_issued_for_valid_credentials(api_client, seeded_users):
    creds = seeded_users["admin"]

    response = api_client.post(
        "/token",
        data={"username": creds["username"], "password": creds["password"]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"

    decoded = jwt.decode(body["access_token"], JWT_SECRET, algorithms=[JWT_ALGORITHM])
    assert decoded["sub"] == "admin"
    assert decoded["role"] == "admin"
    expires_in = datetime.fromtimestamp(decoded["exp"], tz=timezone.utc) - datetime.now(
        timezone.utc
    )
    assert timedelta(minutes=55) < expires_in <= timedelta(minutes=60)


def test_unknown_user_and_wrong_password_return_identical_401(api_client, seeded_users):
    creds = seeded_users["admin"]

    unknown_response = api_client.post(
        "/token",
        data={"username": "no-such-user", "password": "whatever"},
    )
    wrong_password_response = api_client.post(
        "/token",
        data={"username": creds["username"], "password": "totally-wrong-password"},
    )

    assert unknown_response.status_code == wrong_password_response.status_code == 401
    assert unknown_response.json() == wrong_password_response.json()
    assert unknown_response.json()["detail"] == "Incorrect username or password"


def test_sse_token_unauthenticated(api_client):
    """SEC-01: an unauthenticated caller is refused (no header at all)."""
    response = api_client.post("/sse-token")

    assert response.status_code == 401


def test_sse_token_issued(api_client, seeded_users):
    """SEC-01: a header-authenticated caller mints a ~60s scope=="sse"
    ticket, mirroring test_token_issued_for_valid_credentials's mint-then-
    assert-decode shape."""
    creds = seeded_users["admin"]
    token = api_client.post(
        "/token",
        data={"username": creds["username"], "password": creds["password"]},
    ).json()["access_token"]

    response = api_client.post("/sse-token", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"

    decoded = jwt.decode(body["access_token"], JWT_SECRET, algorithms=[JWT_ALGORITHM])
    assert decoded["sub"] == "admin"
    assert decoded["role"] == "admin"
    assert decoded["scope"] == SSE_SCOPE
    expires_in = datetime.fromtimestamp(decoded["exp"], tz=timezone.utc) - datetime.now(
        timezone.utc
    )
    assert timedelta(seconds=0) < expires_in <= timedelta(seconds=65)


@pytest.mark.requires_redis
def test_viewer_refused_admin_succeeds_on_post_jobs(api_client, seeded_users, redis_client):
    """SC#3 end-to-end: a viewer-role token is refused (403) triggering a
    scrape via `POST /jobs`; an admin-role token succeeds (200). The role
    gate is `require_role("admin")` (T-04-04) -- proven here against the
    real route, not just `require_role`'s unit-level checker function.
    """
    from src.queue.dispatch import STREAM

    redis_client.delete(STREAM)
    idem_keys = redis_client.keys("idem:*")
    if idem_keys:
        redis_client.delete(*idem_keys)

    body = {"source": "odyssey", "date_from": "03/01/2026", "date_to": "03/31/2026"}

    viewer_creds = seeded_users["viewer"]
    viewer_token = api_client.post(
        "/token",
        data={"username": viewer_creds["username"], "password": viewer_creds["password"]},
    ).json()["access_token"]

    viewer_response = api_client.post(
        "/jobs", json=body, headers={"Authorization": f"Bearer {viewer_token}"}
    )
    assert viewer_response.status_code == 403

    admin_creds = seeded_users["admin"]
    admin_token = api_client.post(
        "/token",
        data={"username": admin_creds["username"], "password": admin_creds["password"]},
    ).json()["access_token"]

    admin_response = api_client.post(
        "/jobs", json=body, headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert admin_response.status_code == 200
    assert isinstance(admin_response.json()["job_id"], int)

    redis_client.delete(STREAM)
    idem_keys = redis_client.keys("idem:*")
    if idem_keys:
        redis_client.delete(*idem_keys)
