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
# case first.
_SELECT_SQL = """
    SELECT
        case_number, filing_date,
        decedent_name, decedent_address, decedent_dod,
        applicant_name, applicant_address,
        prop_street, prop_city, prop_state, prop_zip,
        mailing_street, mailing_city, mailing_state, mailing_zip
    FROM crm_export
    ORDER BY id DESC
"""


def _fetch_rows(pool: ConnectionPool) -> list[tuple]:
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_SELECT_SQL)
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


def build_rows(pool: ConnectionPool, date_pulled: str) -> list[list[str]]:
    """Return every CSV row (no header) for the current `crm_export` contents.

    Split out from `export_crm_csv` so tests can assert on rows directly
    without round-tripping through a temp file.
    """
    return [_build_row(row, date_pulled) for row in _fetch_rows(pool)]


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

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(HEADERS)
        writer.writerows(rows)
    return len(rows)
