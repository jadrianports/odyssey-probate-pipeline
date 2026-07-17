"""Tests for the typed Odyssey error hierarchy and classify_response (D-27, TRAN-07).

Check order under test: (1) a transport exception always wins and raises
BlockedError without inspecting the body; (2) an auth-expired body marker
raises AuthExpiredError, including the tie case where a Login.aspx marker
and an absent structural anchor are both present in the same page — the
fixed check order resolves the tie to auth-expired, never parser-drift;
(3) anything else (including an empty body) is the classifier's residual
None — parser-drift is raised later, by the completeness guard, not here.
"""

import logging

import httpx
import pytest

from src.common.logging import get_logger, log_failure
from src.sources.odyssey.errors import (
    AuthExpiredError,
    BlockedError,
    IncompleteCaseError,
    OdysseyError,
    ParserDriftError,
    UnmatchedFixtureError,
    classify_response,
)

WELL_FORMED_CASE_HTML = """
<html><body>
<table>
<tr><th class="ssTableHeader" id="PIr0c0">Role</th></tr>
<tr><td>Applicant</td></tr>
</table>
</body></html>
"""

LOGIN_BOUNCE_HTML = "<html><head><title>Login</title></head><body>Redirecting to Login.aspx</body></html>"

SEARCH_FORM_HTML = '<html><body><form><input name="DateFiledOnAfter" value=""></form></body></html>'

# Both a Login.aspx marker AND zero PIr0 structural anchors present in one page.
TIE_CASE_HTML = "<html><body>bounced to Login.aspx, no result table here</body></html>"


def test_classify_response_transport_exception_wins_over_body():
    exc = httpx.TimeoutException("timed out")
    with pytest.raises(BlockedError):
        classify_response(html=WELL_FORMED_CASE_HTML, exc=exc)


def test_classify_response_login_bounce_is_auth_expired():
    with pytest.raises(AuthExpiredError):
        classify_response(html=LOGIN_BOUNCE_HTML, exc=None)


def test_classify_response_search_form_echo_is_auth_expired():
    with pytest.raises(AuthExpiredError):
        classify_response(html=SEARCH_FORM_HTML, exc=None)


def test_classify_response_tie_resolves_to_auth_expired_not_parser_drift():
    with pytest.raises(AuthExpiredError):
        classify_response(html=TIE_CASE_HTML, exc=None)


def test_classify_response_empty_body_returns_none():
    assert classify_response(html="", exc=None) is None


def test_classify_response_well_formed_page_returns_none():
    assert classify_response(html=WELL_FORMED_CASE_HTML, exc=None) is None


@pytest.mark.parametrize(
    "error_cls",
    [AuthExpiredError, BlockedError, ParserDriftError, IncompleteCaseError],
)
def test_every_typed_error_carries_case_id_and_renders_it(error_cls):
    err = error_cls("boom", case_id="12345")
    assert err.case_id == "12345"
    assert "12345" in str(err)


def test_error_case_id_defaults_to_none_for_pre_detail_failures():
    err = BlockedError("connection dropped")
    assert err.case_id is None


def test_unmatched_fixture_error_renders_method_url_and_key():
    err = UnmatchedFixtureError("POST", "https://odyssey.mctx.org/Search.aspx", ("SearchBy", "6"))
    message = str(err)
    assert "POST" in message
    assert "https://odyssey.mctx.org/Search.aspx" in message
    assert "SearchBy" in message


def test_log_failure_emits_record_with_case_id_and_error_code_even_with_empty_message(caplog):
    logger = get_logger("test.odyssey.empty-message")
    err = OdysseyError("", case_id="99999")
    with caplog.at_level(logging.WARNING, logger="test.odyssey.empty-message"):
        log_failure(logger, err)
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.case_id == "99999"
    assert record.error_code == "odyssey-error"
