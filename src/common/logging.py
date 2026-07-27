"""Structured JSON logging for typed Odyssey failures (OPS-07, D-30/D-42).

Every record is serialized as exactly one JSON object per line: the base
fields `timestamp`, `level`, `logger`, `message`, plus whatever correlation
fields a call site supplied via `logger.info(msg, extra={...})` — those
`extra` keys are promoted to TOP-LEVEL JSON fields, never nested and never
stringified into the message. This is unconditional; there is no env var,
flag, or environment sniff that selects a plain-text mode instead (D-30).

The Windows console is cp1252 (PROJECT.md/STATE.md): any non-ASCII character
written to stdout under that codepage raises `UnicodeEncodeError` and can
crash a run mid-scrape. `_JsonFormatter` preserves the exact guarantee the
previous plain-text formatter provided — the whole serialized line is passed
through `str.encode("ascii", errors="backslashreplace")` at format time, so
this swap changes HOW a record is serialized, never whether cp1252 output is
safe.

Per RESEARCH.md's Security Domain and threat T-01-01/T-06-04 (high /
mitigate), log records for typed failures carry ONLY `case_id`, `error_code`,
and — when the caller supplies it via `**extra` — a failing selector/field
name for correlation. This prohibition is unchanged by the JSON serializer:
callers of `log_failure`, and every other call site passing `extra={...}`,
MUST NOT pass party names, addresses, phone numbers, or DOD values. A JSON
line "feels safe to expand" is exactly the failure mode this restates against
— the formatter promotes only what a call site already passes; it never
sources a new field from the record itself. The Odyssey session cookie and
the MCAD JWT are logged as presence/expiry only, never by value — this
module has no code path that accepts or logs a raw credential value.
"""

from __future__ import annotations

import json
import logging

from src.sources.odyssey.errors import OdysseyError


class _JsonFormatter(logging.Formatter):
    """Emits one JSON object per record.

    `extra={...}` keys (job_id, case_id, worker_id, error_code, username,
    count, trigger, source — the pre-existing call sites) become top-level
    fields, not nested. A value that isn't JSON-serializable (e.g. a
    `datetime`) is coerced to its string form via `default=str` rather than
    raising — one bad field must never suppress a log line. Preserves the
    ASCII-safe guarantee: the whole line is passed through the same
    `encode("ascii", errors="backslashreplace")` the previous formatter
    applied, so a cp1252 Windows console never raises `UnicodeEncodeError`.
    """

    _RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()) | {
        "message",
        "asctime",
    }

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in self._RESERVED:
                payload[key] = value
        # 10-07 live finding (b): `logger.exception(...)` sets `exc_info` on
        # the record, but nothing previously read it -- every exception
        # logged anywhere in the system was silently reduced to its bare
        # message, with no traceback and no exception type. Additive only:
        # a record with no exception attached carries no `exception` key.
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        line = json.dumps(payload, default=str)
        return line.encode("ascii", errors="backslashreplace").decode("ascii")


_CONFIGURED_LOGGERS: set[str] = set()


def get_logger(name: str) -> logging.Logger:
    """Return a stdlib logger configured for structured JSON output.

    Idempotent per logger name — calling this repeatedly for the same `name`
    does not stack duplicate handlers.
    """
    logger = logging.getLogger(name)
    if name not in _CONFIGURED_LOGGERS:
        handler = logging.StreamHandler()
        handler.setFormatter(_JsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        _CONFIGURED_LOGGERS.add(name)
    return logger


def log_failure(logger: logging.Logger, err: OdysseyError, **extra: object) -> None:
    """Emit exactly one WARNING record for a typed Odyssey failure.

    The record's `extra` dict always carries `case_id` and `error_code`, even
    when `err`'s own message is empty — an empty message must never cause the
    log record itself to be omitted. Additional correlation fields (a failing
    selector or field name) may be passed via `**extra`; PII MUST NOT be
    passed this way (see module docstring).
    """
    payload: dict[str, object] = {"case_id": err.case_id, "error_code": err.error_code}
    payload.update(extra)
    logger.warning(str(err), extra=payload)
