"""HMAC-SHA256 signing/verification for outbound completion webhooks
(WBHK-01/02/03).

Stripe-style header: `X-Odyssey-Signature: t=<unix-seconds>,v1=<lowercase
hex hmac-sha256>` (D-01/D-04), signed string `{timestamp}.{raw_body}`. When
`WEBHOOK_SECRET_PREVIOUS` is set, `build_signature_header` emits a second
`v1=` entry so a consumer holding EITHER secret verifies during a rotation
window (D-10/D-11). `verify()` is the exact logic the README's "Verifying
webhook signatures" recipe mirrors -- docs, code, and tests/test_webhook_
signing.py's `_EXPECTED_V1` fixture all agree on the same D-06 test vector.

Pure functions only -- no `except` clauses of any kind, so this module
introduces nothing for tests/test_no_silent_except.py's static gate to
inspect.
"""
from __future__ import annotations

import hmac
import hashlib
import os
import time

REPLAY_WINDOW_SECONDS = 300  # D-21: plain constant, no env knob.

# A real unix-seconds timestamp is 10 digits; 20 is generous headroom that still
# keeps `int()` clear of CPython's 4300-digit `int(str)` conversion limit, which
# raises ValueError rather than returning a number.
_MAX_TIMESTAMP_DIGITS = 20

_DEV_DEFAULT_SECRET = "dev-only-webhook-secret-change-me"  # D-07, mirrors JWT_SECRET's dev-default shape.


def _secrets() -> list[str]:
    """Current + optional previous secret, current first (D-11). Plan 02
    wires WEBHOOK_SECRET/WEBHOOK_SECRET_PREVIOUS into compose with the
    identical dev-default convention already used by JWT_SECRET."""
    current = os.environ.get("WEBHOOK_SECRET", _DEV_DEFAULT_SECRET)
    previous = os.environ.get("WEBHOOK_SECRET_PREVIOUS", "")
    return [current, previous] if previous else [current]


def _sign(secret: str, timestamp: int, body: bytes) -> str:
    signed_string = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode(), signed_string, hashlib.sha256).hexdigest()


def build_signature_header(timestamp: int, body: bytes) -> str:
    """`t=<ts>,v1=<sig_current>[,v1=<sig_previous>]` (D-01/D-10). Field
    order is stable: t= first, then current's v1=, then (only when the
    rotation window is open) previous's v1=."""
    parts = [f"t={timestamp}"]
    parts += [f"v1={_sign(secret, timestamp, body)}" for secret in _secrets()]
    return ",".join(parts)


def _parse_header(header: str) -> tuple[str | None, list[str]]:
    """Defensively split `header` into its `t=` value and every `v1=`
    candidate. Never raises -- a malformed or empty header yields
    `(None, [])`, which `verify()` below turns into a closed (False)
    result rather than an exception (WBHK-01 empty)."""
    timestamp_value: str | None = None
    candidates: list[str] = []
    for part in header.split(","):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        if key == "t" and timestamp_value is None:
            timestamp_value = value
        elif key == "v1":
            candidates.append(value)
    return timestamp_value, candidates


def _is_int_safe(value: str) -> bool:
    """True only for strings `int()` is guaranteed to accept without raising.

    `str.isdigit()` alone is NOT sufficient and was the original bug here: it
    returns True for superscript ("²") and circled ("①") numerics that
    `int()` rejects with ValueError, and it says nothing about length, so a
    5000-digit `t=` also reached `int()` and raised. Both cases are
    attacker-controlled header text, and `verify()` documents itself as never
    raising -- so the guard has to be ASCII-only *and* length-bounded. A leading
    `-` is tolerated so a negative timestamp still reaches the replay-window
    check (which rejects it) instead of short-circuiting on a different branch.

    This module carries no `except` clauses of any kind (see module docstring --
    tests/test_no_silent_except.py pins that statically), so this is a guard,
    not a caught exception.
    """
    digits = value[1:] if value.startswith("-") else value
    return (
        bool(digits)
        and digits.isascii()
        and digits.isdigit()
        and len(digits) <= _MAX_TIMESTAMP_DIGITS
    )


def verify(header: str, body: bytes, secrets: list[str], *, now: int | None = None) -> bool:
    """The README recipe, verbatim (D-05/D-06). `secrets` is caller-
    supplied so a consumer holding only ONE secret (e.g. only the old one,
    D-13's rotation integration test) can still verify against a
    dual-signed header. Fails closed -- never raises -- on a missing/
    malformed `t=`/`v1=` field (WBHK-01 empty)."""
    now = now if now is not None else int(time.time())
    timestamp_value, candidates = _parse_header(header)
    if timestamp_value is None or not candidates or not _is_int_safe(timestamp_value):
        return False
    timestamp = int(timestamp_value)
    if abs(now - timestamp) > REPLAY_WINDOW_SECONDS:
        return False
    signed_string = f"{timestamp}.".encode() + body
    return any(
        hmac.compare_digest(hmac.new(secret.encode(), signed_string, hashlib.sha256).hexdigest(), candidate)
        for secret in secrets
        for candidate in candidates
    )
