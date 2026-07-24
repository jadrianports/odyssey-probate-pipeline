"""Unit tests for src/webhook/signing.py (WBHK-01/02/03).

Network-free, no requires_redis/requires_postgres marker needed -- pure-
function crypto helpers. The README's own worked test vector (D-06) is
this file's `_EXPECTED_V1` fixture so docs and code provably agree: the
same secret/timestamp/body/digest quadruple appears verbatim in the
README's "Verifying webhook signatures" section.
"""
from __future__ import annotations

from src.webhook.signing import build_signature_header, verify

# D-06 worked test vector -- pinned as an exact digest literal, computed
# once via hmac.new("whsec_test_dead_beef", f"{1700000000}.".encode() +
# _BODY, hashlib.sha256).hexdigest(). Docs, code, and this fixture all
# assert the same bytes/digest.
_SECRET = "whsec_test_dead_beef"
_TIMESTAMP = 1700000000
_BODY = b'{"job_id":"1","status":"completed"}'
_EXPECTED_V1 = "153212d7e318a8fb48650ac8242de7c358575bf03dec86e1837b3e3b8f044c43"


def _clean_env(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", _SECRET)
    monkeypatch.delenv("WEBHOOK_SECRET_PREVIOUS", raising=False)


def test_sign_produces_expected_digest():
    from src.webhook.signing import _sign

    assert _sign(_SECRET, _TIMESTAMP, _BODY) == _EXPECTED_V1


def test_readme_vector_verifies(monkeypatch):
    _clean_env(monkeypatch)
    header = build_signature_header(_TIMESTAMP, _BODY)
    assert header == f"t={_TIMESTAMP},v1={_EXPECTED_V1}"
    assert verify(header, _BODY, [_SECRET], now=_TIMESTAMP) is True


def test_tampered_body_fails(monkeypatch):
    _clean_env(monkeypatch)
    header = build_signature_header(_TIMESTAMP, _BODY)
    tampered_body = _BODY.replace(b"completed", b"cancelled")
    assert verify(header, tampered_body, [_SECRET], now=_TIMESTAMP) is False


def test_wrong_secret_fails(monkeypatch):
    _clean_env(monkeypatch)
    header = build_signature_header(_TIMESTAMP, _BODY)
    assert verify(header, _BODY, ["a-different-secret"], now=_TIMESTAMP) is False


def test_stale_timestamp_rejected(monkeypatch):
    _clean_env(monkeypatch)
    header = build_signature_header(_TIMESTAMP, _BODY)
    # Boundary inclusive: exactly 300s old still verifies (WBHK-01 adjacency).
    assert verify(header, _BODY, [_SECRET], now=_TIMESTAMP + 300) is True
    # 301s old fails.
    assert verify(header, _BODY, [_SECRET], now=_TIMESTAMP + 301) is False


def test_dual_secret_either_verifies(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "new-secret")
    monkeypatch.setenv("WEBHOOK_SECRET_PREVIOUS", "old-secret")
    header = build_signature_header(_TIMESTAMP, _BODY)

    v1_entries = [p for p in header.split(",") if p.startswith("v1=")]
    assert len(v1_entries) == 2

    # Current secret leads (D-11).
    assert verify(header, _BODY, ["new-secret"], now=_TIMESTAMP) is True
    # Consumer holding ONLY the old secret still verifies (D-10/D-13).
    assert verify(header, _BODY, ["old-secret"], now=_TIMESTAMP) is True


def test_single_secret_emits_one_v1(monkeypatch):
    _clean_env(monkeypatch)
    header = build_signature_header(_TIMESTAMP, _BODY)
    v1_entries = [p for p in header.split(",") if p.startswith("v1=")]
    assert len(v1_entries) == 1


def test_build_signature_header_field_order(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "new-secret")
    monkeypatch.setenv("WEBHOOK_SECRET_PREVIOUS", "old-secret")
    header = build_signature_header(_TIMESTAMP, _BODY)
    fields = header.split(",")
    assert fields[0].startswith("t=")
    assert fields[1].startswith("v1=")
    assert fields[2].startswith("v1=")


def test_malformed_header_fails_closed(monkeypatch):
    _clean_env(monkeypatch)
    # No t= field at all.
    assert verify("v1=deadbeef", _BODY, [_SECRET], now=_TIMESTAMP) is False
    # No v1= entry at all.
    assert verify(f"t={_TIMESTAMP}", _BODY, [_SECRET], now=_TIMESTAMP) is False
    # Completely empty header.
    assert verify("", _BODY, [_SECRET], now=_TIMESTAMP) is False
