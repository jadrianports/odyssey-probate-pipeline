"""Contract tests for the JSON log formatter (OPS-07, D-30/D-42).

Pins the shape `_JsonFormatter` in `src.common.logging` must produce: one
parseable JSON object per line, caller `extra={...}` keys promoted to
top-level fields (never nested), the four base fields present, reserved
`LogRecord` internals excluded, the pre-existing cp1252 ASCII-safety
guarantee preserved, and a non-serializable `extra` value degraded to its
string form rather than raising.

These tests build records directly via `logging.LogRecord(...)` (injecting
caller fields into `record.__dict__`) for the formatter-only behaviors, and
a real `logger.warning(..., extra={...})` call through a capturing handler
for the `log_failure()` round-trip -- exercising the actual call path per
the plan's action text. `caplog` is deliberately not used: its default
handler bypasses the formatter under test.

No `requires_postgres` / `requires_redis` marker -- this module must run in
the infra-free quick subset.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import pytest

from src.common.logging import log_failure
from src.sources.odyssey.errors import AuthExpiredError


@pytest.fixture
def formatter_cls():
    """Import `_JsonFormatter` lazily so collection succeeds pre-Task 2.

    Until Task 2 lands this class, every test below fails at fixture
    resolution (an ImportError surfaced as a per-test failure) rather than
    at module import time (which would abort collection for the whole
    file) -- keeping `pytest tests/test_json_logging.py -q` a normal
    red run, not a collection error.
    """
    from src.common.logging import _JsonFormatter

    return _JsonFormatter


def _make_record(
    msg: str,
    *,
    extra: dict[str, object] | None = None,
    level: int = logging.INFO,
    logger_name: str = "test.json_logging",
) -> logging.LogRecord:
    record = logging.LogRecord(
        name=logger_name,
        level=level,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=(),
        exc_info=None,
    )
    if extra:
        record.__dict__.update(extra)
    return record


class _CaptureHandler(logging.Handler):
    """Captures formatted output (not raw records) from a real logger call."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def test_extra_fields_are_promoted_to_top_level_json_keys(formatter_cls):
    record = _make_record("hello", extra={"job_id": 7, "case_id": "CV-1"})
    parsed = json.loads(formatter_cls().format(record))
    assert parsed["job_id"] == 7
    assert parsed["case_id"] == "CV-1"


def test_base_fields_present_and_correct(formatter_cls):
    record = _make_record("hello world", level=logging.WARNING, logger_name="my.logger")
    parsed = json.loads(formatter_cls().format(record))
    assert set(("timestamp", "level", "logger", "message")).issubset(parsed.keys())
    assert parsed["message"] == "hello world"
    assert parsed["level"] == "WARNING"
    assert parsed["logger"] == "my.logger"


def test_reserved_logrecord_internals_are_excluded(formatter_cls):
    record = _make_record("hello", extra={"job_id": 1})
    parsed = json.loads(formatter_cls().format(record))
    for reserved_key in ("args", "msg", "exc_info", "pathname", "lineno", "stack_info", "created"):
        assert reserved_key not in parsed, f"{reserved_key!r} leaked into JSON output"
    # Only the caller's extra key plus the four base fields should appear.
    assert set(parsed.keys()) == {"timestamp", "level", "logger", "message", "job_id"}


def test_non_ascii_message_stays_ascii_safe_and_parseable(formatter_cls):
    record = _make_record("café case — drift detected")
    line = formatter_cls().format(record)
    line.encode("ascii")  # must not raise UnicodeEncodeError
    parsed = json.loads(line)
    assert "caf" in parsed["message"]


def test_output_is_exactly_one_line(formatter_cls):
    record = _make_record("line1\nline2 with embedded newline")
    line = formatter_cls().format(record)
    assert "\n" not in line
    parsed = json.loads(line)
    assert parsed["message"] == "line1\nline2 with embedded newline"


def test_log_failure_emits_one_warning_record_with_top_level_fields(formatter_cls):
    logger = logging.getLogger("test.json_logging.log_failure")
    logger.setLevel(logging.WARNING)
    handler = _CaptureHandler()
    handler.setFormatter(formatter_cls())
    logger.addHandler(handler)
    try:
        err = AuthExpiredError("session bounced to login/search form", case_id="CV-99")
        log_failure(logger, err, selector="th.ssTableHeader")
        assert len(handler.lines) == 1
        parsed = json.loads(handler.lines[0])
        assert parsed["level"] == "WARNING"
        assert parsed["case_id"] == "CV-99"
        assert parsed["error_code"] == "auth-expired"
        assert parsed["selector"] == "th.ssTableHeader"
    finally:
        logger.removeHandler(handler)


def test_non_json_serializable_extra_value_is_coerced_to_string(formatter_cls):
    when = datetime(2026, 7, 22, tzinfo=timezone.utc)
    record = _make_record("hello", extra={"observed_at": when})
    line = formatter_cls().format(record)  # must not raise
    parsed = json.loads(line)
    assert isinstance(parsed["observed_at"], str)


def test_logger_exception_call_includes_traceback_and_exception_type(formatter_cls):
    """10-07 live finding (b): `consume_once`'s `logger.exception(...)` call
    already carries `exc_info=True`, but this formatter previously read only
    `record.getMessage()` and `extra` -- it never consulted `record.exc_info`
    at all, so every exception logged anywhere in the system was silently
    reduced to its bare message with zero traceback and zero exception type.
    Diagnosing the 10-07 proxy defect required manually reproducing the call
    stack inside the container because the logs alone gave no such detail.
    """
    logger = logging.getLogger("test.json_logging.exception_detail")
    logger.setLevel(logging.ERROR)
    handler = _CaptureHandler()
    handler.setFormatter(formatter_cls())
    logger.addHandler(handler)
    try:
        try:
            raise ValueError("boom")
        except ValueError:
            logger.exception("discovery failed", extra={"job_id": 5})
        assert len(handler.lines) == 1
        parsed = json.loads(handler.lines[0])
        assert "exception" in parsed
        assert "ValueError" in parsed["exception"]
        assert "boom" in parsed["exception"]
    finally:
        logger.removeHandler(handler)


def test_no_exc_info_omits_exception_field(formatter_cls):
    """A record with no exception attached carries no `exception` key at
    all -- the field is additive, not a permanent top-level slot."""
    record = _make_record("hello", extra={"job_id": 1})
    parsed = json.loads(formatter_cls().format(record))
    assert "exception" not in parsed
