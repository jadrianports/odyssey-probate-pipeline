"""Guarded, idempotent case+party upsert -- the phase's #1 named risk mitigation (DATA-04, DATA-05).

`INSERT ... ON CONFLICT DO UPDATE` replaces legacy's `INSERT OR IGNORE`
(`montgomery_probate_odyssey_mctx_org.py:508-528`), which was only
*accidentally* protective: it silently dropped every re-run of an existing
case rather than genuinely tracking changes. A naive `ON CONFLICT DO UPDATE`
port would be strictly worse -- it would happily overwrite a good stored row
with a blank one the moment a bad parse reached it (ROADMAP § Risk Notes,
STATE.md's named #1 cross-cutting risk).

Three structural layers close that risk, per D-13 plus quick task 260807-vfx:

1. **Type layer** -- `upsert_case`/`upsert_parties` accept only `ValidatedCase`
   (`src/validation/completeness.py`); there is no code path from a raw
   parse result to these functions that skips `validate()`.
2. **SQL layer** -- the case-level statement's `COALESCE(NULLIF(EXCLUDED.col,
   ''), cases.col)` belt refuses to let an empty/NULL incoming value
   overwrite a populated stored one, even if the belt is exercised directly
   (bypassing the type entirely -- `_run_case_upsert` is the doorway
   `tests/test_upsert_completeness_guard.py` uses to prove this).
3. **Provenance layer** (260807-vfx) -- a THIRD, orthogonal risk: the
   anonymized replay fixtures carry real `case_number`/`case_id` values
   (`src/data/ingest.py`'s module docstring), and `REPLAY: ${REPLAY:-true}`
   is the docker-compose default for both worker and consumer, so every
   fixture-replay job's `ON CONFLICT DO UPDATE` collides on the exact keys a
   live harvest uses -- and did overwrite two real rows on 2026-08-02
   (`26-50281-P`, `26-50289-P`), corrupting `case_type` in the process.
   `migrations/0010_alter_cases_provenance.sql`'s two SQL functions
   (`provenance_write_allowed`/`case_provenance_write_allowed`) guard all
   four write statements below (`_CASE_UPSERT_SQL`'s `ON CONFLICT ... DO
   UPDATE`, `_PARTY_UPSERT_SQL`'s `ON CONFLICT ... DO UPDATE`,
   `_PARTY_ORPHAN_DELETE_SQL`'s `DELETE`, and `src/queue/worker.py`'s
   `_MCAD_UPDATE_SQL`) so a replay-provenance write can never overwrite a
   row whose stored provenance is `live` or unknown (`NULL`) -- while a
   live-provenance write always applies and restamps the row `live`, so the
   guard never freezes real harvesting. `parties` carries no provenance
   column of its own; `case_provenance_write_allowed` resolves the parent
   `cases` row instead, since a case and its parties always arrive from the
   same sighting.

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

ChangeStatus = Literal["inserted", "updated", "unchanged", "refused"]

# The two values migration 0010's CHECK constraint permits on `cases.provenance`.
LIVE_PROVENANCE = "live"
REPLAY_PROVENANCE = "replay"

# Local mirror of `src.sources.odyssey.factory.ACCEPTED_ENGINES`, deliberately
# re-typed rather than imported: importing the factory would pull `httpx`,
# `OdysseyConfig`, and the throttle interface into the data layer, which has
# no business depending on transport construction. The sync between the two
# tuples is pinned by a test (`tests/test_upsert_provenance_guard.py`'s
# `test_live_engine_labels_matches_accepted_engines`), not by an import.
LIVE_ENGINE_LABELS = ("httpx", "playwright")


def provenance_for_engine(engine: str | None) -> str:
    """Map the exact value a caller records on `job_runs.engine` --
    `worker.py`'s `recorded_engine`, `consumer.py`'s `engine`,
    `ingest.py`'s `--engine` -- to the provenance value the SQL guard
    functions understand. This is the ONLY place that mapping happens, so
    provenance has exactly one source of truth: whatever `job_runs.engine`
    says a run is, is what decides whether that run's writes may overwrite a
    live row.

    Evaluated in this exact order: normalize (`(engine or "").strip().lower()`);
    a `"replay"` substring anywhere in the normalized label wins first (so
    `"httpx-replay"` and `"replay"` both resolve to replay-provenance); then
    an exact match against `LIVE_ENGINE_LABELS`; anything else -- including
    an empty/`None` label -- falls to replay-provenance, logging exactly one
    warning naming the unrecognized label. That fallback direction is
    deliberate: preserving real data is a better failure than admitting an
    unverified writer, mirroring `migrations/0010_alter_cases_provenance.sql`'s
    own fail-closed `COALESCE(incoming, 'replay')` convention.
    """
    normalized = (engine or "").strip().lower()
    if "replay" in normalized:
        return REPLAY_PROVENANCE
    if normalized in LIVE_ENGINE_LABELS:
        return LIVE_PROVENANCE
    logger.warning(
        "unrecognized engine label -- treated as replay-provenance so it "
        "cannot overwrite a live row",
        extra={"engine": engine},
    )
    return REPLAY_PROVENANCE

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
                    provenance, first_seen_at, last_seen_at, updated_at)
VALUES (%(case_number)s, %(case_id)s, %(filing_date)s, %(case_type)s, %(case_status)s,
        %(provenance)s, %(ts)s, %(ts)s, %(ts)s)
ON CONFLICT (case_number) DO UPDATE SET
    case_id      = COALESCE(NULLIF(EXCLUDED.case_id, ''), cases.case_id),
    filing_date  = COALESCE(NULLIF(EXCLUDED.filing_date, ''), cases.filing_date),
    case_type    = COALESCE(NULLIF(EXCLUDED.case_type, ''), cases.case_type),
    case_status  = COALESCE(NULLIF(EXCLUDED.case_status, ''), cases.case_status),
    provenance   = %(provenance)s,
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
-- 260807-vfx: `provenance` is deliberately NOT part of the IS DISTINCT FROM
-- tuple above -- it is metadata about the writer, not case content, so
-- stamping it on a live write must not fabricate a content change. This
-- WHERE contains ONLY the provenance predicate, which is what makes
-- `cur.rowcount == 0` an unambiguous "refused" signal below, rather than an
-- ambiguous ordinary no-op (an ordinary no-op still writes a row and hits
-- the ELSE branch above).
WHERE provenance_write_allowed(cases.provenance, %(provenance)s)
RETURNING (xmax = 0) AS inserted, updated_at
"""

# 260807-vfx: used only on the refusal path in `_run_case_upsert`, to report
# the stored (unchanged) `updated_at` for a write the guard above refused.
_SELECT_CASE_UPDATED_AT_SQL = "SELECT updated_at FROM cases WHERE case_number = %(case_number)s"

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
      AND case_provenance_write_allowed(parties.case_number, %(provenance)s)
RETURNING (xmax = 0) AS inserted
"""

# 260807-vfx: the provenance guard here is NOT optional cleanup. Without it,
# a replay fixture carrying fewer parties than the real case would still
# DELETE the real trailing party rows even though every upsert above was
# correctly refused -- the same class of destruction as the guarded upserts,
# in the opposite direction (loss via deletion rather than via overwrite).
_PARTY_ORPHAN_DELETE_SQL = """
DELETE FROM parties WHERE case_number = %(case_number)s AND party_ordinal > %(max_ordinal)s
    AND case_provenance_write_allowed(parties.case_number, %(provenance)s)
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


def _log_refused(case_id: str, incoming_provenance: str) -> None:
    """Log a provenance-refused case write per threat T-VFX-07: `case_id`,
    `table`, and the incoming provenance only -- never a party name, address,
    DOD, or attorney phone. This is the ONE operator-visible signal a
    refusal produces anywhere in this module: `upsert_parties`' own
    refusals are indistinguishable from an ordinary no-op at the
    `cur.rowcount` level (see its docstring) and rely entirely on this
    case-level warning, since `case_provenance_write_allowed` means a
    party's refusal and its parent case's refusal are always the same
    decision.
    """
    logger.warning(
        "write refused by provenance guard",
        extra={"case_id": case_id, "table": "cases", "incoming_provenance": incoming_provenance},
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

    260807-vfx: `params` is copied, never mutated -- a missing `provenance`
    key defaults to `LIVE_PROVENANCE` here (not in the caller), which is
    exactly what keeps the raw-params doorway
    `tests/test_upsert_completeness_guard.py` drives working with zero edits
    to that file. `cur.rowcount == 0` is checked BEFORE fetching: because
    `_CASE_UPSERT_SQL`'s `WHERE` contains only the provenance predicate (see
    its own comment), a zero rowcount here can only mean the write was
    refused -- never an ordinary content no-op, which still writes a row.
    """
    params = dict(params)
    params.setdefault("provenance", LIVE_PROVENANCE)
    case_id = str(params.get("case_id", ""))

    with conn.cursor() as cur:
        try:
            cur.execute(_CASE_UPSERT_SQL, params)
        except psycopg.Error as exc:
            _log_db_failure("cases", case_id, exc)
            raise

        if cur.rowcount == 0:
            try:
                cur.execute(
                    _SELECT_CASE_UPDATED_AT_SQL, {"case_number": params["case_number"]}
                )
            except psycopg.Error as exc:
                _log_db_failure("cases", case_id, exc)
                raise
            row = cur.fetchone()
            if row is None:
                # An ON CONFLICT that neither inserted nor matched a
                # conflicting row is an impossible state -- fail loudly
                # rather than paper over it with a fabricated result.
                raise RuntimeError(
                    f"case_id={case_id!r} case_number={params['case_number']!r}: "
                    "_CASE_UPSERT_SQL neither inserted nor found a row after a "
                    "provenance refusal"
                )
            (stored_updated_at,) = row
            _log_refused(case_id, params["provenance"])
            status: ChangeStatus = "refused"
            updated_at = stored_updated_at
        else:
            inserted, updated_at = cur.fetchone()
            ts = params["ts"]
            if inserted:
                status = "inserted"
            elif updated_at == ts:
                status = "updated"
            else:
                status = "unchanged"

    conn.commit()
    return CaseUpsertResult(status=status, updated_at=updated_at)


def upsert_case(
    conn: Connection, case: ValidatedCase, *, provenance: str = LIVE_PROVENANCE
) -> CaseUpsertResult:
    """Guarded case-level upsert (DATA-04 idempotency + DATA-05 completeness belt).

    Accepts only `ValidatedCase` -- the type layer half of D-13's two-layer
    guard. See module docstring for the full mechanism.

    `provenance` (260807-vfx) defaults to `LIVE_PROVENANCE` -- reproducing
    the pre-guard behaviour exactly, which is why every pre-existing test
    passes unmodified. That default is NOT the real protection against a
    forgetful call site: the static AST gate over `src/`
    (`tests/test_upsert_provenance_guard.py`) is, since a default can be
    silently relied on by a new call site that should have named its engine
    explicitly.
    """
    ts = datetime.now(timezone.utc)
    params = {
        "case_number": case.case_number,
        "case_id": case.case_id,
        "filing_date": case.filing_date,
        "case_type": case.case_type,
        "case_status": case.case_status,
        "provenance": provenance,
        "ts": ts,
    }
    return _run_case_upsert(conn, params)


def upsert_parties(
    conn: Connection, case: ValidatedCase, *, provenance: str = LIVE_PROVENANCE
) -> PartyUpsertTally:
    """Guarded per-party upsert on `(case_number, party_ordinal)` with
    orphan-delete on shrink (D-11), one `execute()` per party -- never
    `executemany` (RESEARCH.md Anti-Patterns) -- so insert/update/no-op is
    distinguishable per row.

    `provenance` (260807-vfx) defaults to `LIVE_PROVENANCE`, same rationale
    as `upsert_case`. Honestly documented limitation: a provenance-refused
    party write is indistinguishable from an identical-content no-op at the
    `cur.rowcount` level -- both read `rowcount == 0` -- so it is counted as
    `unchanged` here rather than a fifth `PartyUpsertTally` bucket. The
    operator-visible signal for a refusal is the single case-level WARNING
    `_run_case_upsert` emits where the actual provenance decision is made;
    parties inherit that decision by construction
    (`case_provenance_write_allowed` reads the parent `cases` row), so no
    separate party-level signal is needed or possible.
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
                "provenance": provenance,
                "ts": ts,
            }
            try:
                cur.execute(_PARTY_UPSERT_SQL, params)
            except psycopg.Error as exc:
                _log_db_failure("parties", case.case_id, exc)
                raise

            if cur.rowcount == 0:
                # ON CONFLICT DO UPDATE's WHERE was unsatisfied -- either the
                # incoming row is identical to what's stored (RESEARCH.md
                # Pattern 4) or the provenance guard refused it (see this
                # function's docstring): nothing written, no RETURNING row
                # to fetch, and the two cases are indistinguishable here.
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
                {
                    "case_number": case.case_number,
                    "max_ordinal": max_ordinal,
                    "provenance": provenance,
                },
            )
        except psycopg.Error as exc:
            _log_db_failure("parties", case.case_id, exc)
            raise
        deleted = cur.rowcount

    conn.commit()
    return PartyUpsertTally(inserted=inserted, updated=updated, unchanged=unchanged, deleted=deleted)
