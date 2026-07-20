"""Maps the Phase 1 `OdysseyError` taxonomy onto HTTP statuses (D-28).

Reuses FastAPI's own default error envelope (`{"detail": ...}` via
`JSONResponse`) rather than inventing a parallel `{error:{code,message}}`
framework -- see 04-CONTEXT.md D-28. `AuthExpiredError`/`BlockedError` are
upstream/portal failures -> `502 Bad Gateway`; `ParserDriftError`/
`IncompleteCaseError` are structural page failures -> `500 Internal Server
Error`. Every caught error is logged once via `log_failure` (no PII, no raw
credential values) before the response is built.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.common.logging import get_logger, log_failure
from src.sources.odyssey.errors import (
    AuthExpiredError,
    BlockedError,
    IncompleteCaseError,
    OdysseyError,
    ParserDriftError,
)

logger = get_logger(__name__)

# Order matters only for readability -- isinstance() below checks each
# entry, first match wins; the four taxonomy classes here are disjoint
# (each is its own OdysseyError subclass, never multiply-inherited).
_STATUS_MAP: tuple[tuple[type[OdysseyError], int], ...] = (
    (AuthExpiredError, 502),
    (BlockedError, 502),
    (ParserDriftError, 500),
    (IncompleteCaseError, 500),
)


def _status_for(exc: OdysseyError) -> int:
    for error_type, status_code in _STATUS_MAP:
        if isinstance(exc, error_type):
            return status_code
    return 500  # residual OdysseyError subclasses (e.g. UnmatchedFixtureError)


def install_exception_handlers(app: FastAPI) -> None:
    """Register one handler for the whole `OdysseyError` hierarchy."""

    async def _handle_odyssey_error(request: Request, exc: OdysseyError) -> JSONResponse:
        log_failure(logger, exc)
        return JSONResponse(status_code=_status_for(exc), content={"detail": str(exc)})

    app.add_exception_handler(OdysseyError, _handle_odyssey_error)
