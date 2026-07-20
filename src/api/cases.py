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

from fastapi import APIRouter, Depends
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
_LIST_SQL = r"""
SELECT c.id, c.case_number, c.filing_date, c.case_type, c.case_status,
       COUNT(*) OVER() AS total_count
FROM cases c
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
ORDER BY c.id DESC
LIMIT %(limit)s::int OFFSET %(offset)s::int
"""


@router.get("/cases", dependencies=[Depends(get_current_user)])
def list_cases(
    date_from: str | None = None,
    date_to: str | None = None,
    status: str | None = None,
    degraded: bool | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
    pool=Depends(get_pool),
):
    """Filterable, offset/limit-paginated read over normalized `cases`
    (joining `parties`/`work_items`) -- API-03, D-25/D-26. Any authenticated
    role (admin or viewer) may read; there is no write here to gate."""
    with pool.connection() as conn:
        rows = conn.execute(
            _LIST_SQL,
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
        }
        for row in rows
    ]
    total = rows[0][5] if rows else 0
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/cases.csv", dependencies=[Depends(get_current_user)])
def cases_csv(pool=Depends(get_pool)):
    """Byte-identical CRM CSV download (API-04, D-24) -- reuses
    `build_rows`/`HEADERS` verbatim over the `crm_export` MV, the exact
    representation `export_crm_csv`'s own golden-file test guards. No row
    shaping/pivoting is re-derived here."""
    date_pulled = datetime.now(timezone.utc).strftime("%m/%Y")
    rows = build_rows(pool, date_pulled)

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
