"""Guarded, idempotent case+party upsert -- the phase's #1 named risk mitigation (DATA-04, DATA-05).

`INSERT ... ON CONFLICT DO UPDATE` replaces legacy's `INSERT OR IGNORE`
(`montgomery_probate_odyssey_mctx_org.py:508-528`), which was only
*accidentally* protective: it silently dropped every re-run of an existing
case rather than genuinely tracking changes. A naive `ON CONFLICT DO UPDATE`
port would be strictly worse -- it would happily overwrite a good stored row
with a blank one the moment a bad parse reached it (ROADMAP § Risk Notes,
STATE.md's named #1 cross-cutting risk).

Two structural layers close that risk, per D-13:

1. **Type layer** -- `upsert_case`/`upsert_parties` accept only `ValidatedCase`
   (`src/validation/completeness.py`); there is no code path from a raw
   parse result to these functions that skips `validate()`.
2. **SQL layer** -- the case-level statement's `COALESCE(NULLIF(EXCLUDED.col,
   ''), cases.col)` belt refuses to let an empty/NULL incoming value
   overwrite a populated stored one, even if the belt is exercised directly
   (bypassing the type entirely -- `_run_case_upsert` is the doorway
   `tests/test_upsert_completeness_guard.py` uses to prove this).

Timestamp semantics (D-12): `last_seen_at` advances on every sighting,
unconditionally -- a cheap "confirmed present this run" stamp. `updated_at`
advances only when the *effective* (post-COALESCE) content genuinely
differs from what's stored, via `IS DISTINCT FROM`. `first_seen_at` is set
once, at insert, and never touched again.

Per-party upsert (D-11) is keyed on the stable `(case_number, party_ordinal)`
pair -- Phase 1 emits parties in document order (D-19), so the ordinal is
stable across re-runs of the same page. Each party statement is executed
individually (never `executemany`) so `RETURNING` + `cur.rowcount` can
distinguish insert / update / no-op per row -- information Plan 06's
`job_runs` tally needs. A shrunk party count (case had 3 parties, now has 2)
deletes the orphaned trailing ordinal(s) after the loop.

All values are bound via psycopg parameters (`%(name)s`) -- no f-string or
`.format()`-built SQL anywhere in this module (threat T-02-01). Every
table/column identifier is static.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

import psycopg
from psycopg import Connection

from src.common.logging import get_logger
from src.validation.completeness import ValidatedCase

logger = get_logger(__name__)

ChangeStatus = Literal["inserted", "updated", "unchanged"]

# A single Python-computed timestamp stands in for every `now()` in a given
# upsert call. Passing it as a bound parameter (rather than calling
# Postgres's `now()` separately for each column) is what makes the
# inserted/updated/unchanged classification below possible without a
# select-before-write round trip (RESEARCH.md Don't Hand-Roll -- no
# fetch-then-diff-in-Python no-op detection): the returned `updated_at` is
# compared against the exact timestamp this call passed in. If they match,
# this call is what set it (inserted or updated); if not, the row's prior
# `updated_at` survived untouched (unchanged).
_CASE_UPSERT_SQL = """
INSERT INTO cases (case_number, case_id, filing_date, case_type, case_status,
                    first_seen_at, last_seen_at, updated_at)
VALUES (%(case_number)s, %(case_id)s, %(filing_date)s, %(case_type)s, %(case_status)s,
        %(ts)s, %(ts)s, %(ts)s)
ON CONFLICT (case_number) DO UPDATE SET
    case_id      = COALESCE(NULLIF(EXCLUDED.case_id, ''), cases.case_id),
    filing_date  = COALESCE(NULLIF(EXCLUDED.filing_date, ''), cases.filing_date),
    case_type    = COALESCE(NULLIF(EXCLUDED.case_type, ''), cases.case_type),
    case_status  = COALESCE(NULLIF(EXCLUDED.case_status, ''), cases.case_status),
    last_seen_at = %(ts)s,
    updated_at   = CASE
        WHEN (COALESCE(NULLIF(EXCLUDED.case_type, ''), cases.case_type),
              COALESCE(NULLIF(EXCLUDED.case_status, ''), cases.case_status),
              COALESCE(NULLIF(EXCLUDED.filing_date, ''), cases.filing_date))
             IS DISTINCT FROM
             (cases.case_type, cases.case_status, cases.filing_date)
        THEN %(ts)s
        ELSE cases.updated_at
    END
RETURNING (xmax = 0) AS inserted, updated_at
"""

_PARTY_UPSERT_SQL = """
INSERT INTO parties
    (case_number, party_ordinal, role, name, address, is_confidential, gender, dod, attorney, attorney_phone, updated_at)
VALUES
    (%(case_number)s, %(party_ordinal)s, %(role)s, %(name)s, %(address)s, %(is_confidential)s,
     %(gender)s, %(dod)s, %(attorney)s, %(attorney_phone)s, %(ts)s)
ON CONFLICT (case_number, party_ordinal) DO UPDATE SET
    role = EXCLUDED.role, name = EXCLUDED.name, address = EXCLUDED.address,
    is_confidential = EXCLUDED.is_confidential, gender = EXCLUDED.gender, dod = EXCLUDED.dod,
    attorney = EXCLUDED.attorney, attorney_phone = EXCLUDED.attorney_phone, updated_at = %(ts)s
WHERE (parties.role, parties.name, parties.address, parties.is_confidential,
       parties.gender, parties.dod, parties.attorney, parties.attorney_phone)
      IS DISTINCT FROM
      (EXCLUDED.role, EXCLUDED.name, EXCLUDED.address, EXCLUDED.is_confidential,
       EXCLUDED.gender, EXCLUDED.dod, EXCLUDED.attorney, EXCLUDED.attorney_phone)
RETURNING (xmax = 0) AS inserted
"""

_PARTY_ORPHAN_DELETE_SQL = """
DELETE FROM parties WHERE case_number = %(case_number)s AND party_ordinal > %(max_ordinal)s
"""


@dataclass(frozen=True)
class CaseUpsertResult:
    """The outcome of one `upsert_case` call: which of the three states
    fired, and the row's resulting `updated_at`.
    """

    status: ChangeStatus
    updated_at: datetime


@dataclass(frozen=True)
class PartyUpsertTally:
    """Per-party change counts for one case's party list, plus any orphaned
    trailing ordinals pruned this call (a shrunk party count, D-11).
    """

    inserted: int
    updated: int
    unchanged: int
    deleted: int


def _log_db_failure(table: str, case_id: str, exc: Exception) -> None:
    """Log a DB/upsert failure per threat T-02-03: `case_id` + error code +
    table name only -- never a party name, address, DOD, or attorney phone.
    """
    logger.warning(
        "upsert failed",
        extra={"case_id": case_id, "error_code": type(exc).__name__, "table": table},
    )


def _run_case_upsert(conn: Connection, params: dict) -> CaseUpsertResult:
    """Execute `_CASE_UPSERT_SQL` against a raw params dict and interpret
    the result.

    This is the doorway the completeness-guard SQL belt (D-13) is proven
    through: `upsert_case` builds `params` from a `ValidatedCase` and
    delegates here, but a caller (test_upsert_completeness_guard.py) may
    also call this directly with a hand-crafted blank payload, bypassing
    `ValidatedCase` entirely, to prove the belt is structural -- not merely
    a property of the type layer.
    """
    with conn.cursor() as cur:
        try:
            cur.execute(_CASE_UPSERT_SQL, params)
        except psycopg.Error as exc:
            _log_db_failure("cases", str(params.get("case_id", "")), exc)
            raise
        inserted, updated_at = cur.fetchone()
    conn.commit()

    ts = params["ts"]
    if inserted:
        status: ChangeStatus = "inserted"
    elif updated_at == ts:
        status = "updated"
    else:
        status = "unchanged"
    return CaseUpsertResult(status=status, updated_at=updated_at)


def upsert_case(conn: Connection, case: ValidatedCase) -> CaseUpsertResult:
    """Guarded case-level upsert (DATA-04 idempotency + DATA-05 completeness belt).

    Accepts only `ValidatedCase` -- the type layer half of D-13's two-layer
    guard. See module docstring for the full mechanism.
    """
    ts = datetime.now(timezone.utc)
    params = {
        "case_number": case.case_number,
        "case_id": case.case_id,
        "filing_date": case.filing_date,
        "case_type": case.case_type,
        "case_status": case.case_status,
        "ts": ts,
    }
    return _run_case_upsert(conn, params)


def upsert_parties(conn: Connection, case: ValidatedCase) -> PartyUpsertTally:
    """Guarded per-party upsert on `(case_number, party_ordinal)` with
    orphan-delete on shrink (D-11), one `execute()` per party -- never
    `executemany` (RESEARCH.md Anti-Patterns) -- so insert/update/no-op is
    distinguishable per row.
    """
    ts = datetime.now(timezone.utc)
    inserted = updated = unchanged = 0
    max_ordinal = -1

    with conn.cursor() as cur:
        for ordinal, party in enumerate(case.parties):
            max_ordinal = ordinal
            params = {
                "case_number": case.case_number,
                "party_ordinal": ordinal,
                "role": party.role,
                "name": party.name,
                "address": party.address,
                "is_confidential": party.is_confidential,
                "gender": party.gender,
                "dod": party.dod,
                "attorney": party.attorney,
                "attorney_phone": party.attorney_phone,
                "ts": ts,
            }
            try:
                cur.execute(_PARTY_UPSERT_SQL, params)
            except psycopg.Error as exc:
                _log_db_failure("parties", case.case_id, exc)
                raise

            if cur.rowcount == 0:
                # ON CONFLICT DO UPDATE's WHERE was unsatisfied -- the
                # incoming row is identical to what's stored (RESEARCH.md
                # Pattern 4): nothing written, no RETURNING row to fetch.
                unchanged += 1
            else:
                (party_inserted,) = cur.fetchone()
                if party_inserted:
                    inserted += 1
                else:
                    updated += 1

        try:
            cur.execute(
                _PARTY_ORPHAN_DELETE_SQL,
                {"case_number": case.case_number, "max_ordinal": max_ordinal},
            )
        except psycopg.Error as exc:
            _log_db_failure("parties", case.case_id, exc)
            raise
        deleted = cur.rowcount

    conn.commit()
    return PartyUpsertTally(inserted=inserted, updated=updated, unchanged=unchanged, deleted=deleted)
