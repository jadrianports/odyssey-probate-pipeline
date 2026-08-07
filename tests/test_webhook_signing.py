"""Unit tests for src/webhook/signing.py (WBHK-01/02/03).

Network-free, no requires_redis/requires_postgres marker needed -- pure-
function crypto helpers. The README's own worked test vector (D-06) is
this file's `_EXPECTED_V1` fixture so docs and code provably agree: the
same secret/timestamp/body/digest quadruple appears verbatim in the
README's "Verifying webhook signatures" section.
"""
from __future__ import annotations

import pathlib
import re
import time

import pytest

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


# Every header below is attacker-controlled text that must produce `False`, not
# an exception. The last three are regressions: `verify()` originally guarded
# with `timestamp_value.lstrip("-").isdigit()`, and `str.isdigit()` returns True
# for superscript/circled unicode numerics that `int()` rejects, and imposes no
# length bound -- so `int()` also hit CPython's 4300-digit conversion limit.
# Found 2026-08-07 by the retroactive Phase 8 security audit (T-08-06).
_MALFORMED_HEADERS = [
    ("empty_header", ""),
    ("no_t_field", "v1=deadbeef"),
    ("no_v1_field", f"t={_TIMESTAMP}"),
    ("empty_t_value", "t=,v1=deadbeef"),
    ("non_numeric_t", "t=abc,v1=deadbeef"),
    ("whitespace_t", "t= ,v1=deadbeef"),
    ("float_t", "t=1700000000.5,v1=deadbeef"),
    ("negative_t", "t=-5,v1=deadbeef"),
    ("no_equals_anywhere", "garbage"),
    ("superscript_two_t", "t=²,v1=deadbeef"),
    ("circled_one_t", "t=①,v1=deadbeef"),
    ("arabic_indic_two_t", "t=٢,v1=deadbeef"),
    ("t_exceeds_int_str_limit", "t=" + "9" * 5000 + ",v1=deadbeef"),
]


@pytest.mark.parametrize("label,header", _MALFORMED_HEADERS, ids=[c[0] for c in _MALFORMED_HEADERS])
def test_verify_returns_false_and_never_raises(monkeypatch, label, header):
    """`verify()`'s docstring promises it never raises. Pin that per-input."""
    _clean_env(monkeypatch)
    assert verify(header, _BODY, [_SECRET], now=_TIMESTAMP) is False


def _readme_recipe():
    """Extract the consumer recipe from README.md and exec it.

    This is the test that was missing. The README asserts the snippet is
    behaviourally equivalent to `verify()`; nothing executed the snippet, so it
    drifted -- the published version raised KeyError/ValueError on five
    trivially-reachable malformed headers while `verify()` correctly returned
    False. Executing the real published bytes is the only way that claim stays
    honest.
    """
    readme = pathlib.Path(__file__).resolve().parents[1] / "README.md"
    text = readme.read_text(encoding="utf-8")

    heading = "## Verifying webhook signatures"
    assert heading in text, f"README.md no longer contains {heading!r}"
    after = text.split(heading, 1)[1]

    blocks = re.findall(r"```python\n(.*?)```", after, re.DOTALL)
    assert blocks, "no ```python block found under the README's verification section"
    snippet = blocks[0]
    assert "def verify_webhook(" in snippet, "first python block is not the verify recipe"

    namespace: dict = {}
    exec(compile(snippet, "README.md::verify_webhook", "exec"), namespace)  # noqa: S102
    return namespace["verify_webhook"]


def test_readme_recipe_matches_verify_on_the_worked_vector(monkeypatch):
    _clean_env(monkeypatch)
    verify_webhook = _readme_recipe()
    header = build_signature_header(_TIMESTAMP, _BODY)
    # The recipe reads the wall clock, so freeze it onto the pinned vector.
    monkeypatch.setattr(time, "time", lambda: float(_TIMESTAMP))
    assert verify_webhook(header, _BODY, _SECRET) is True
    assert verify(header, _BODY, [_SECRET], now=_TIMESTAMP) is True


@pytest.mark.parametrize("label,header", _MALFORMED_HEADERS, ids=[c[0] for c in _MALFORMED_HEADERS])
def test_readme_recipe_fails_closed_exactly_like_verify(monkeypatch, label, header):
    """Doc/code parity on the property that matters: the fail-closed answer.

    A consumer copy-pastes this snippet into an unauthenticated HTTP endpoint.
    If it raises instead of returning False, that is a remote 500 on their
    endpoint, reachable by anyone who can POST a header.
    """
    _clean_env(monkeypatch)
    verify_webhook = _readme_recipe()
    monkeypatch.setattr(time, "time", lambda: float(_TIMESTAMP))
    assert verify_webhook(header, _BODY, _SECRET) is False
    assert verify(header, _BODY, [_SECRET], now=_TIMESTAMP) is False


def test_readme_recipe_rejects_a_tampered_body(monkeypatch):
    _clean_env(monkeypatch)
    verify_webhook = _readme_recipe()
    header = build_signature_header(_TIMESTAMP, _BODY)
    monkeypatch.setattr(time, "time", lambda: float(_TIMESTAMP))
    assert verify_webhook(header, _BODY + b" ", _SECRET) is False


def test_readme_recipe_rejects_a_stale_timestamp(monkeypatch):
    _clean_env(monkeypatch)
    verify_webhook = _readme_recipe()
    header = build_signature_header(_TIMESTAMP, _BODY)
    monkeypatch.setattr(time, "time", lambda: float(_TIMESTAMP + 301))
    assert verify_webhook(header, _BODY, _SECRET) is False
