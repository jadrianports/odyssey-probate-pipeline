"""Owns `GET /cases`, `GET /cases.csv` (API-03/API-04).

`GET /cases` reads the normalized `cases` table (joining `parties` for the
free-text name search, `work_items` for the degraded/parse-fail flag) --
never the `crm_export` MV, which only refreshes at job completion and would
hide mid-run rows (D-24). `GET /cases.csv` is the opposite: it reuses
`src.export.csv_writer.build_rows`/`HEADERS` verbatim over the MV, so the
downloaded CSV stays byte-identical to the DATA-08 golden -- no pivot is
ever re-derived here (D-24).

Every SQL statement is a static, `%(name)s`-bound string (T-04-14) -- the
ILIKE search term is bound, never interpolated. The date-filed filter
compares `to_date(c.filing_date, 'MM/DD/YYYY')`, not a lexical TEXT
comparison (`filing_date` is stored `MM/DD/YYYY` text, D-24 note); a `CASE
WHEN` guards `to_date()` from ever running against a NULL/blank/malformed
`filing_date` -- Postgres does not guarantee left-to-right short-circuit
evaluation for a plain `AND`/`OR` chain, but `CASE WHEN` is documented to
evaluate its branches in order, so the regex check is a genuine guard here,
not a bare `AND` that Postgres could reorder.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse

from src.api.deps import get_current_user, get_pool
from src.common.logging import get_logger
from src.export.csv_writer import HEADERS, build_rows

logger = get_logger(__name__)
router = APIRouter()

# `%%` doubles the literal `%` the ILIKE wildcard needs (psycopg's pyformat
# param style would otherwise try to interpret a bare `%` as a param marker).
# The `CASE WHEN ... THEN ... ELSE FALSE END` guard is what actually
# prevents `to_date()` from raising on a NULL/blank/malformed filing_date --
# an equivalent `(regex AND to_date(...))` chain is NOT a safe substitute
# (Postgres does not guarantee AND operand evaluation order). Every param is
# given an explicit `::type` cast -- when every occurrence of a given param
# is compared only to another expression (e.g. `%(date_from)s IS NULL`),
# psycopg/Postgres's server-side prepare can't infer a type for it on its
# own and raises `AmbiguousParameter`.
#
# `dec` resolves the last-in-document-order decedent party name per case,
# reusing migrations/0004_create_crm_export_mv.sql's own
# `DISTINCT ON (case_number) ... ORDER BY party_ordinal DESC` last-match
# rule (D-11) -- not a second, invented rule.
#
# The `WHERE`/`SELECT`/`FROM` portion is split from the `ORDER BY`/`LIMIT`
# portion so the sort fragment (built in Python from the `_SORT_COLUMNS`
# allowlist, D-12) can be concatenated in between via plain string
# concatenation, never `.format()`/f-string of user input -- and never
# `.format()` at all, since the `^\d{2}/\d{2}/\d{4}$` regex literals above
# contain brace pairs that `.format()` would otherwise try to interpret as
# replacement fields.
_LIST_SQL_HEAD = r"""
SELECT c.id, c.case_number, c.filing_date, c.case_type, c.case_status,
       dec.name AS decedent_name,
       COUNT(*) OVER() AS total_count
FROM cases c
LEFT JOIN (
    SELECT DISTINCT ON (case_number) case_number, name
    FROM parties
    WHERE role ILIKE '%%decedent%%' OR role ILIKE '%%deceased%%'
    ORDER BY case_number, party_ordinal DESC
) dec ON dec.case_number = c.case_number
WHERE (%(date_from)s::text IS NULL OR CASE
            WHEN c.filing_date ~ '^\d{2}/\d{2}/\d{4}$'
            THEN to_date(c.filing_date, 'MM/DD/YYYY') >= to_date(%(date_from)s::text, 'MM/DD/YYYY')
            ELSE FALSE
       END)
  AND (%(date_to)s::text IS NULL OR CASE
            WHEN c.filing_date ~ '^\d{2}/\d{2}/\d{4}$'
            THEN to_date(c.filing_date, 'MM/DD/YYYY') <= to_date(%(date_to)s::text, 'MM/DD/YYYY')
            ELSE FALSE
       END)
  AND (%(status)s::text IS NULL OR c.case_status = %(status)s::text)
  AND (%(degraded)s::boolean IS NULL OR (%(degraded)s::boolean = EXISTS (
            SELECT 1 FROM work_items wi
            WHERE wi.case_id = c.case_id AND wi.status = 'failed'
       )))
  AND (%(q)s::text IS NULL OR EXISTS (
            SELECT 1 FROM parties p
            WHERE p.case_number = c.case_number AND p.name ILIKE '%%' || %(q)s::text || '%%'
       ))
"""

_LIST_SQL_TAIL = """
LIMIT %(limit)s::int OFFSET %(offset)s::int
"""

# Static Python-side allowlist -- the injection defense for `?sort=` (D-12,
# T-05-01): `ORDER BY` cannot be a bound parameter, so the column fragment
# is chosen here from a fixed mapping and never built from an f-string or
# `.format()` of the raw query value. `filing_date` reuses the exact
# `CASE WHEN ... THEN to_date(...) END` guard the date filter above uses --
# never a lexical TEXT sort, which would order by month.
_SORT_COLUMNS = {
    "case_number": "c.case_number",
    "case_status": "c.case_status",
    "decedent_name": "dec.name",
    "filing_date": r"""CASE
            WHEN c.filing_date ~ '^\d{2}/\d{2}/\d{4}$'
            THEN to_date(c.filing_date, 'MM/DD/YYYY')
       END""",
}
_SORT_DIRECTIONS = {"asc": "ASC", "desc": "DESC"}


def _order_by_clause(sort: str | None, order: str | None) -> str:
    """Build a static `ORDER BY` fragment from the allowlists above.

    An unrecognized `sort` falls back to `c.id`; an unrecognized `order`
    falls back to `DESC`. Every `ORDER BY` ends with a `c.id DESC` stable
    tiebreak so equal-key rows have a deterministic, page-safe order
    (D-12). Neither `sort` nor `order` is ever concatenated/interpolated
    directly -- only the allowlist's own static string values are used.
    """
    column = _SORT_COLUMNS.get(sort, "c.id")
    direction = _SORT_DIRECTIONS.get((order or "").lower(), "DESC")
    return f"ORDER BY {column} {direction}, c.id DESC"


@router.get("/cases", dependencies=[Depends(get_current_user)])
def list_cases(
    date_from: str | None = None,
    date_to: str | None = None,
    status: str | None = None,
    degraded: bool | None = None,
    q: str | None = None,
    sort: str | None = None,
    order: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    pool=Depends(get_pool),
):
    """Filterable, sortable, offset/limit-paginated read over normalized
    `cases` (joining `parties`/`work_items`) -- API-03, D-11/D-12, D-25/D-26.
    Any authenticated role (admin or viewer) may read; there is no write
    here to gate."""
    sql = _LIST_SQL_HEAD + _order_by_clause(sort, order) + _LIST_SQL_TAIL
    with pool.connection() as conn:
        rows = conn.execute(
            sql,
            {
                "date_from": date_from,
                "date_to": date_to,
                "status": status,
                "degraded": degraded,
                "q": q,
                "limit": limit,
                "offset": offset,
            },
        ).fetchall()

    items = [
        {
            "id": row[0],
            "case_number": row[1],
            "filing_date": row[2],
            "case_type": row[3],
            "case_status": row[4],
            "decedent_name": row[5],
        }
        for row in rows
    ]
    total = rows[0][6] if rows else 0
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/cases.csv", dependencies=[Depends(get_current_user)])
def cases_csv(
    date_from: str | None = None,
    date_to: str | None = None,
    status: str | None = None,
    q: str | None = None,
    degraded: bool | None = None,
    pool=Depends(get_pool),
):
    """Byte-identical CRM CSV download (API-04, D-13, D-24) -- reuses
    `build_rows`/`HEADERS` verbatim over the `crm_export` MV, the exact
    representation `export_crm_csv`'s own golden-file test guards. No row
    shaping/pivoting is re-derived here. Accepts the same filter params as
    `GET /cases`; when none are set, `filters` stays `None` so this call is
    byte-identical to the unfiltered/golden path (D-13)."""
    date_pulled = datetime.now(timezone.utc).strftime("%m/%Y")
    filters: dict | None = None
    if any(v is not None for v in (date_from, date_to, status, q, degraded)):
        filters = {
            "date_from": date_from,
            "date_to": date_to,
            "status": status,
            "q": q,
            "degraded": degraded,
        }
    rows = build_rows(pool, date_pulled, filters=filters)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(HEADERS)
    writer.writerows(rows)
    buf.seek(0)

    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=cases.csv"},
    )
