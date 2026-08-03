"""Reads the `crm_export` materialized view, applies the verbatim-ported
fallback/split/case chain, and writes the 25-column CRM CSV (DATA-08).

Transcribes `_export_csv`'s row-building
(montgomery_probate_odyssey_mctx_org.py:1215-1281) verbatim: the exact
header order and fixed values, the property-else-split-decedent-address
fallback, the mailing-else-property fallback, `split_address` on the
applicant address, `proper_case` per column, `Notes = "Date of Death:
{dod}"`, empty `Phone`/`Relation 1 Phone`. The MV exposes only RAW selected
fields (D-06/D-07 boundary) -- every byte-parity-critical transform lives
here, in Python, never pushed into SQL.

`harden_cell` (DATA-09) wraps the free-text name/relation cells (formula
check) and the ZIP-shaped columns (leading-zero check) at row-construction
time -- surgical, never a blanket transform (D-04). The `crm_export`
read is a static query bound through psycopg parameters; no value is ever
interpolated into SQL text (T-02-01).
"""

from __future__ import annotations

import csv
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from psycopg_pool import ConnectionPool

from src.export.formatting import proper_case, split_address, split_full_name
from src.export.hardening import harden_cell

# Exact 25-column header from _export_csv (montgomery_probate_odyssey_mctx_org.py:1215-1225).
HEADERS = [
    "Case Number",
    "First Name", "Last Name",
    "Property Street", "Property City", "Property State", "Property Zip",
    "Mailing Street", "Mailing City", "Mailing State", "Mailing Zip", "Phone",
    "Relation 1 First Name", "Relation 1 Last Name",
    "Relation 1 Mailing Street", "Relation 1 Mailing City",
    "Relation 1 Mailing State", "Relation 1 Mailing Zip", "Relation 1 Phone",
    "Notes", "Date Filed", "Date Pulled",
    "List", "County", "Tag(s)",
]

# Static query -- no user value is ever interpolated into this SQL text
# (T-02-01). `ORDER BY id DESC` matches legacy's own ordering intent
# (montgomery_probate_odyssey_mctx_org.py:1190) -- most-recently-inserted
# case first. Split from the (optional) `WHERE` clause `_build_filter_clause`
# builds, so the unfiltered path stays exactly the query it always was --
# `_build_filter_clause(None)` returns an empty string, and this base text
# is untouched (D-13, byte-parity is about row format, not row count).
_SELECT_SQL_BASE = """
    SELECT
        case_number, filing_date,
        decedent_name, decedent_address, decedent_dod,
        applicant_name, applicant_address,
        prop_street, prop_city, prop_state, prop_zip,
        mailing_street, mailing_city, mailing_state, mailing_zip
    FROM crm_export
"""

_SELECT_SQL_ORDER = "ORDER BY id DESC"


def _build_filter_clause(filters: dict | None) -> tuple[str, dict]:
    """Return `(where_sql, params)` for the optional `crm_export` filter.

    `filters is None` (the default/unfiltered path) returns an empty string
    and empty params -- the exact query `_SELECT_SQL_BASE` + `ORDER BY`
    always was, so the DATA-08 golden's call path is untouched.

    Mirrors `src.api.cases`'s `_LIST_SQL_HEAD` filter clauses over the MV's
    own columns (case_number, case_id, filing_date, case_status,
    decedent_name) -- same `CASE WHEN` MM/DD/YYYY date guard (never a bare
    `AND`-chained regex, since Postgres does not guarantee `AND` operand
    evaluation order), same `%(name)s`-bound params throughout (D-13,
    T-05-01b). The `q` free-text filter matches any `parties` row for the case,
    exactly as `GET /cases` does -- the MV itself only carries `decedent_name`,
    so filtering on that column alone silently exported a different (smaller)
    row set than the table the operator was looking at when they hit Download
    CSV (UAT G-05-5). `degraded` joins live `work_items` by `case_id` at query
    time, matching `GET /cases`'s own degraded semantics.
    """
    if filters is None:
        return "", {}

    where_sql = """
    WHERE (%(date_from)s::text IS NULL OR CASE
                WHEN filing_date ~ '^\\d{2}/\\d{2}/\\d{4}$'
                THEN to_date(filing_date, 'MM/DD/YYYY') >= to_date(%(date_from)s::text, 'MM/DD/YYYY')
                ELSE FALSE
           END)
      AND (%(date_to)s::text IS NULL OR CASE
                WHEN filing_date ~ '^\\d{2}/\\d{2}/\\d{4}$'
                THEN to_date(filing_date, 'MM/DD/YYYY') <= to_date(%(date_to)s::text, 'MM/DD/YYYY')
                ELSE FALSE
           END)
      AND (%(status)s::text IS NULL OR case_status = %(status)s::text)
      AND (%(q)s::text IS NULL OR EXISTS (
                SELECT 1 FROM parties p
                WHERE p.case_number = crm_export.case_number
                  AND p.name ILIKE '%%' || %(q)s::text || '%%'
           ))
      AND (%(degraded)s::boolean IS NULL OR (%(degraded)s::boolean = EXISTS (
                SELECT 1 FROM work_items wi
                WHERE wi.case_id = crm_export.case_id AND wi.status = 'failed'
           )))
    """
    params = {
        "date_from": filters.get("date_from"),
        "date_to": filters.get("date_to"),
        "status": filters.get("status"),
        "q": filters.get("q"),
        "degraded": filters.get("degraded"),
    }
    return where_sql, params


def _fetch_rows(pool: ConnectionPool, filters: dict | None = None) -> list[tuple]:
    where_sql, params = _build_filter_clause(filters)
    sql = _SELECT_SQL_BASE + where_sql + _SELECT_SQL_ORDER
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def _build_row(row: tuple, date_pulled: str) -> list[str]:
    (
        case_number, filing_date,
        decedent_name, decedent_address, decedent_dod,
        applicant_name, applicant_address,
        prop_street, prop_city, prop_state, prop_zip,
        mail_street, mail_city, mail_state, mail_zip,
    ) = row

    dec_first, dec_last = split_full_name(decedent_name)
    app_first, app_last = split_full_name(applicant_name)

    # Use MCAD-filled columns when available; fall back to splitting
    # decedent_address (montgomery_probate_odyssey_mctx_org.py:1239-1243).
    if prop_street:
        p_street, p_city, p_state, p_zip = prop_street, prop_city, prop_state, prop_zip
    else:
        p_street, p_city, p_state, p_zip = split_address(decedent_address)

    # Mailing fallback: use property address if mailing is empty (:1245-1250).
    if not mail_street and p_street:
        mail_street = p_street
        mail_city = mail_city or p_city
        mail_state = mail_state or p_state
        mail_zip = mail_zip or p_zip

    app_street, app_city, app_state, app_zip = split_address(applicant_address)
    notes = f"Date of Death: {decedent_dod}" if decedent_dod else ""

    return [
        case_number,
        harden_cell(proper_case(dec_first, "first_name") or ""),
        harden_cell(proper_case(dec_last, "last_name") or ""),
        proper_case(p_street, "property_street") or "",
        proper_case(p_city, "property_city") or "",
        p_state or "",
        harden_cell(p_zip or "", is_zip_field=True),
        proper_case(mail_street, "mailing_street") or "",
        proper_case(mail_city, "mailing_city") or "",
        mail_state or "",
        harden_cell(mail_zip or "", is_zip_field=True),
        "",  # Phone
        harden_cell(proper_case(app_first, "first_name") or ""),
        harden_cell(proper_case(app_last, "last_name") or ""),
        proper_case(app_street, "mailing_street") or "",
        proper_case(app_city, "mailing_city") or "",
        app_state or "",
        harden_cell(app_zip or "", is_zip_field=True),
        "",  # Relation 1 Phone
        notes,
        filing_date or "",
        date_pulled,
        "Probate",
        "Montgomery",
        "Montgomery Probate",
    ]


def build_rows(
    pool: ConnectionPool,
    date_pulled: str,
    filters: dict | None = None,
    row_transform: Callable[[tuple], tuple] | None = None,
) -> list[list[str]]:
    """Return every CSV row (no header) for the current `crm_export` contents.

    Split out from `export_crm_csv` so tests can assert on rows directly
    without round-tripping through a temp file.

    `filters` is optional and defaults to `None` -- every existing call site
    (including the DATA-08 golden test's call path) is unaffected, and
    `_build_row`'s per-row formatting is never touched by a filter (D-13).

    `row_transform` is likewise optional and defaults to `None` (identity):
    when given, it is applied to each raw 15-field tuple `_fetch_rows`
    returns, immediately after the fetch and before `_build_row` unpacks it.
    This is the single seam an anonymized export runs through (D-08) so that
    artifact is genuine output of this exact byte-parity-locked path rather
    than a parallel reimplementation -- `build_rows(pool, date_pulled)` with
    no `row_transform` remains byte-identical to before this parameter
    existed, exactly mirroring `filters`' own zero-impact-on-the-golden-path
    guarantee above.
    """
    rows = _fetch_rows(pool, filters)
    if row_transform is not None:
        rows = [row_transform(row) for row in rows]
    return [_build_row(row, date_pulled) for row in rows]


def _write_csv(out_path: str | Path, rows: list[list[str]]) -> None:
    """The one write sequence every CSV-producing caller in this project
    shares (WR-01 fix): `mkdir` + `open(..., newline="")` + `csv.writer` +
    header row + data rows. Extracted so `export_crm_csv` below and
    `tools/anonymized_export.py`'s `main()` -- which needs `build_rows`'s
    `row_transform` seam `export_crm_csv` does not expose -- write through
    the SAME code path rather than two independently-maintained copies of
    it that could silently drift (e.g. a changed line terminator, a BOM, an
    added post-write log line)."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(HEADERS)
        writer.writerows(rows)


def export_crm_csv(
    pool: ConnectionPool,
    out_path: str | Path,
    date_pulled: str | None = None,
) -> int:
    """Write the 25-column CRM CSV to `out_path`. Returns the row count.

    `date_pulled` defaults to the real current `%m/%Y` (matching legacy's
    `datetime.now().strftime("%m/%Y")`); tests pin it to a fixed string so
    the golden-file comparison never breaks on a calendar-month rollover
    (RESEARCH.md Pitfall 5).
    """
    resolved_date_pulled = date_pulled or datetime.now(timezone.utc).strftime("%m/%Y")
    rows = build_rows(pool, resolved_date_pulled)
    _write_csv(out_path, rows)
    return len(rows)
