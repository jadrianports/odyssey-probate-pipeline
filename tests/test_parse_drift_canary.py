"""Network-free tests for `tools/parse_drift_canary.py`'s decision core
(11-06: D-01, D-04, D-05, CNRY-01/02).

No `live`, `requires_postgres` or `requires_redis` marker -- every test
here runs in CI with no network and no services
(`pytest tests/test_parse_drift_canary.py -q`). Every check function under
test takes its dependencies (`source`, `parse_fn`, `validate_fn`) as
parameters, so a fake stands in for the real `HttpxOdysseySource`/parser
with zero monkeypatching of module internals -- mirrors
`tests/test_live_preflight.py`'s own style.
"""

from __future__ import annotations

import re

import pytest

from src.sources.odyssey import contract
from src.sources.odyssey.errors import (
    AuthExpiredError,
    BlockedError,
    SessionUnauthorizedError,
)
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC
from src.throttle.redis_bucket import RedisTokenBucket
from tests.conftest import HAPPY_PATH_DIR
from tools.parse_drift_canary import (
    EXIT_CLEAN,
    EXIT_DRIFT,
    EXIT_INCONCLUSIVE,
    build_odyssey_throttle,
    check_search_form,
)

_NODESELECT_HTML = (HAPPY_PATH_DIR / "nodeselect_99d9802a977f.html").read_text(encoding="utf-8")


class _FakeRedisClient:
    """A `register_script`-only stand-in -- enough for `RedisTokenBucket.__init__`,
    never opens a real connection. Mirrors `tests/test_live_preflight.py`'s
    own `_FakeRedisClient`.
    """

    def register_script(self, script: str):
        return lambda keys, args: "0"


class _SearchOnlySource:
    """Fake source for `check_search_form`: `fetch_search` returns a fixed
    HTML body or raises a configured error. Records call count.
    """

    def __init__(self, *, html: str = "", error: Exception | None = None) -> None:
        self._html = html
        self._error = error
        self.calls = 0

    def fetch_search(self, date_from: str, date_to: str) -> str:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._html


# ---------------------------------------------------------------------------
# D-04 -- exit contract
# ---------------------------------------------------------------------------


def test_exit_codes_are_distinct_integers_excluding_one():
    codes = {EXIT_CLEAN, EXIT_DRIFT, EXIT_INCONCLUSIVE}
    assert codes == {0, 2, 3}
    assert 1 not in codes


# ---------------------------------------------------------------------------
# check_search_form (D-05)
# ---------------------------------------------------------------------------


def test_check_search_form_healthy_page_reports_every_field_ok():
    source = _SearchOnlySource(html=_NODESELECT_HTML)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is True
    assert result["failed_fields"] == []
    for name in contract.SEARCH_FORM_REQUIRED_FIELDS:
        assert result["fields"][name] == "ok"
    assert source.calls == 1


def test_check_search_form_reports_sortby_wrong_kind():
    mutated, count = re.subn(
        r'<select name="SortBy".*?</select>',
        '<input type="text" name="SortBy" value="fileddate">',
        _NODESELECT_HTML,
        count=1,
        flags=re.DOTALL,
    )
    assert count == 1, "expected to find exactly one SortBy <select> to mutate"
    source = _SearchOnlySource(html=mutated)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is True
    assert result["fields"]["SortBy"] == "wrong-kind"
    assert "SortBy" in result["failed_fields"]


def test_check_search_form_reports_absent_field():
    mutated, count = re.subn(
        r'<input[^>]*name="__EVENTVALIDATION"[^>]*/?>',
        "",
        _NODESELECT_HTML,
        count=1,
    )
    assert count == 1, "expected to find exactly one __EVENTVALIDATION input to remove"
    source = _SearchOnlySource(html=mutated)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is True
    assert result["fields"]["__EVENTVALIDATION"] == "absent"
    assert "__EVENTVALIDATION" in result["failed_fields"]


@pytest.mark.parametrize(
    "error",
    [
        SessionUnauthorizedError("public access error", case_id=None),
        AuthExpiredError("session bounced", case_id=None),
        BlockedError("timeout", case_id=None),
    ],
    ids=["session-unauthorized", "auth-expired", "blocked"],
)
def test_check_search_form_inconclusive_errors_never_raise_and_name_the_code(error):
    source = _SearchOnlySource(error=error)

    result = check_search_form(source, date_from="06/01/2026", date_to="06/02/2026")

    assert result["settled"] is False
    assert error.error_code in result["reason"]
    assert result["fields"] == {}
    assert result["failed_fields"] == []


def test_build_odyssey_throttle_wires_the_shipped_constants():
    throttle = build_odyssey_throttle(_FakeRedisClient())

    assert isinstance(throttle, RedisTokenBucket)
    assert throttle._rate is ODYSSEY_RATE_PER_SEC
    assert throttle._burst is ODYSSEY_BURST
