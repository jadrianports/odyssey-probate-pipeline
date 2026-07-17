"""Tests for `ScriptedTransport` (Task 1, this file) and reactive session
renewal (Task 2, TRAN-06/D-28 -- appended below the Task 1 marker).

VALIDATION.md's pinned path for TRAN-06.
"""

from __future__ import annotations

import httpx
import pytest

from src.replay.scripted import ScriptedTransport
from src.sources.odyssey.errors import UnmatchedFixtureError

# -- Task 1: ScriptedTransport -- sequenced replies, per-instance cursor -----


def _response(url: str, text: str) -> httpx.Response:
    return httpx.Response(200, request=httpx.Request("GET", url), text=text)


def test_scripted_transport_returns_steps_in_declared_order():
    url = "https://example.test/a"
    step1, step2 = _response(url, "one"), _response(url, "two")
    key = ("GET", url, ())
    transport = ScriptedTransport({key: [step1, step2]})
    request = httpx.Request("GET", url)

    assert transport.handle_request(request) is step1
    assert transport.handle_request(request) is step2


def test_scripted_transport_repeats_final_response_once_sequence_is_exhausted():
    url = "https://example.test/a"
    step1, step2 = _response(url, "one"), _response(url, "two")
    key = ("GET", url, ())
    transport = ScriptedTransport({key: [step1, step2]})
    request = httpx.Request("GET", url)

    transport.handle_request(request)  # step1
    transport.handle_request(request)  # step2
    third = transport.handle_request(request)
    fourth = transport.handle_request(request)
    assert third is step2
    assert fourth is step2


def test_scripted_transport_unmatched_key_raises_and_opens_no_socket():
    transport = ScriptedTransport({})
    request = httpx.Request("GET", "https://example.test/missing")
    with pytest.raises(UnmatchedFixtureError) as exc_info:
        transport.handle_request(request)
    message = str(exc_info.value)
    assert "GET" in message
    assert "https://example.test/missing" in message


def test_scripted_transport_two_instances_have_independent_cursors():
    url = "https://example.test/a"
    step1, step2 = _response(url, "one"), _response(url, "two")
    key = ("GET", url, ())
    first_instance = ScriptedTransport({key: [step1, step2]})
    second_instance = ScriptedTransport({key: [step1, step2]})
    request = httpx.Request("GET", url)

    assert first_instance.handle_request(request) is step1
    assert first_instance.handle_request(request) is step2
    # second_instance's own cursor was never advanced by first_instance's calls.
    assert second_instance.handle_request(request) is step1


def test_scripted_transport_single_step_sequence_repeats_forever():
    """A one-entry sequence (e.g. a reused session/node-select fixture) is
    already "exhausted" after its first return and must keep serving that
    same response -- this is how Task 2's re-auth tests reuse a constant
    session fixture without a dedicated single-response code path."""
    url = "https://example.test/session"
    only_step = _response(url, "landing-page")
    key = ("GET", url, ())
    transport = ScriptedTransport({key: [only_step]})
    request = httpx.Request("GET", url)

    assert transport.handle_request(request) is only_step
    assert transport.handle_request(request) is only_step
    assert transport.handle_request(request) is only_step
