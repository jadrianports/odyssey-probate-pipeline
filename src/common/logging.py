"""ASCII-safe structured logging for typed Odyssey failures.

The Windows console is cp1252 (PROJECT.md/STATE.md): any non-ASCII character
written to stdout under that codepage raises `UnicodeEncodeError` and can
crash a run mid-scrape. Rather than depend on `PYTHONIOENCODING` being set
correctly in every environment this code runs in, `_AsciiSafeFormatter`
guarantees every formatted record is representable in ASCII before it ever
reaches a stream handler, by escaping non-ASCII characters
(`str.encode("ascii", errors="backslashreplace")`) at format time.

Per RESEARCH.md's Security Domain and threat T-01-01 (high / mitigate), log
records for typed failures carry ONLY `case_id`, `error_code`, and — when the
caller supplies it via `**extra` — a failing selector/field name for
correlation. Callers of `log_failure` MUST NOT pass party names, addresses,
phone numbers, or DOD values as `extra`. The Odyssey session cookie and the
MCAD JWT are logged as presence/expiry only, never by value — this module has
no code path that accepts or logs a raw credential value.
"""

from __future__ import annotations

import logging

from src.sources.odyssey.errors import OdysseyError


class _AsciiSafeFormatter(logging.Formatter):
    """Formats a record, then escapes any character stdout's cp1252 codepage can't hold."""

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        return formatted.encode("ascii", errors="backslashreplace").decode("ascii")


_CONFIGURED_LOGGERS: set[str] = set()


def get_logger(name: str) -> logging.Logger:
    """Return a stdlib logger configured for ASCII-safe output.

    Idempotent per logger name — calling this repeatedly for the same `name`
    does not stack duplicate handlers.
    """
    logger = logging.getLogger(name)
    if name not in _CONFIGURED_LOGGERS:
        handler = logging.StreamHandler()
        handler.setFormatter(
            _AsciiSafeFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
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
