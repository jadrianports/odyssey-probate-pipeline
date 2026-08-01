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
from bs4 import BeautifulSoup

from src.common.logging import get_logger, log_failure
from src.sources.odyssey.errors import (
    AuthExpiredError,
    BlockedError,
    IncompleteCaseError,
    OdysseyError,
    ParserDriftError,
    SessionUnauthorizedError,
    UnmatchedFixtureError,
    classify_response,
)
from src.sources.odyssey.parser import parse_case_detail
from tests.conftest import load_fixture
from tests.test_odyssey_session import PUBLIC_ACCESS_ERROR_HTML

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


# -- Phase 11 D-07/D-08: the session-authorization stub gets its own typed --
# -- error, checked between the auth-expired-marker check and the residual --
# -- None return (classify_response's third of four fixed-order steps). --


def test_public_access_stub_classifies_as_session_unauthorized():
    with pytest.raises(SessionUnauthorizedError) as exc_info:
        classify_response(html=PUBLIC_ACCESS_ERROR_HTML, exc=None, case_id="12345")
    err = exc_info.value
    assert err.error_code == "session-unauthorized"
    assert err.case_id == "12345"


def test_auth_expired_marker_wins_over_stub_markers():
    body = LOGIN_BOUNCE_HTML.replace(
        "</body>", "Public Access Error - Mode ISAPI</body>"
    )
    with pytest.raises(AuthExpiredError):
        classify_response(html=body, exc=None)


def test_single_stub_marker_is_not_enough():
    body = "<html><body>Public Access Error - no corroborating token here</body></html>"
    assert classify_response(html=body, exc=None) is None


def test_transport_exception_still_wins_over_stub_body():
    exc = httpx.TimeoutException("timed out")
    with pytest.raises(BlockedError):
        classify_response(html=PUBLIC_ACCESS_ERROR_HTML, exc=exc)


@pytest.mark.parametrize(
    "error_cls",
    [AuthExpiredError, BlockedError, ParserDriftError, IncompleteCaseError, SessionUnauthorizedError],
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


# -- TRAN-07, extended: each code proven against its own real captured
# scenario fixture (tests/fixtures/scenarios/, Plan 07, D-12), not only the
# hand-built literals above. See manifest.json for how each fixture maps to
# its error code; `blocked` has no HTML fixture by design (the portal drops
# packets rather than serving a page for a connection that never completed
# -- see test_classify_response_transport_exception_wins_over_body above,
# which is that code's own dedicated evidence: a genuine transport
# exception, not a captured body).


def test_real_captured_login_bounce_fixture_classifies_as_auth_expired():
    html = load_fixture("scenarios", "auth_expired_login_bounce.html")
    with pytest.raises(AuthExpiredError):
        classify_response(html=html, exc=None)


def test_real_captured_tie_case_fixture_classifies_as_auth_expired_not_parser_drift():
    """The tie case, proven against real captured HTML rather than
    `TIE_CASE_HTML`'s hand-built literal above: this is the real, already-
    anonymized node-select fixture, replayed here as a detail fetch that
    landed on the search form. It carries both the `DateFiledOnAfter`
    auth-expired marker AND zero `PIr0` structural anchors (it's a
    node-select page, not a case detail page) -- D-27's fixed check order
    must still resolve the tie to `AuthExpiredError`, never
    `ParserDriftError`, against real portal-shaped HTML.
    """
    html = load_fixture("scenarios", "auth_expired_detail_as_search_form.html")
    assert not BeautifulSoup(html, "lxml").select("th.ssTableHeader[id^='PIr0']"), (
        "fixture must genuinely lack the PIr0 structural anchor for this to be a real tie"
    )
    with pytest.raises(AuthExpiredError):
        classify_response(html=html, exc=None)


def test_real_captured_parser_drift_fixture_raises_parser_drift_via_parse_case_detail():
    """`classify_response` itself returns `None` for this page (no
    auth-expired marker) -- parser-drift is the completeness guard's
    residual, raised by `parse_case_detail`/`validate()`, exactly as D-27's
    module docstring describes. Derived from a real captured detail fixture
    with every `PIr0`/`PIr1` id-token stripped; the role/name header TEXT
    survives, but the structural scaffolding `validate()` depends on does
    not.
    """
    html = load_fixture("scenarios", "parser_drift_detail.html")
    assert classify_response(html=html, exc=None) is None
    with pytest.raises(ParserDriftError):
        parse_case_detail(html, {"case_id": "2876734"})


def test_log_failure_emits_record_with_case_id_and_error_code_even_with_empty_message(caplog):
    logger = get_logger("test.odyssey.empty-message")
    err = OdysseyError("", case_id="99999")
    with caplog.at_level(logging.WARNING, logger="test.odyssey.empty-message"):
        log_failure(logger, err)
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.case_id == "99999"
    assert record.error_code == "odyssey-error"
