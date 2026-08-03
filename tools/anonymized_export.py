"""Anonymized-harvest CSV export CLI (D-08, D-10, EVID-03).

Produces the committed `benchmarks/{run_date}-anonymized.csv` artifact:
the real 212-row harvest CRM export, with every personal value substituted
at the row source, run through the exact same byte-parity-locked path the
DATA-08 golden-file test locks (`build_rows` / `_build_row` /
`split_full_name` / `split_address` / `harden_cell` / `HEADERS`). This is
NOT a parallel "anonymized row builder" -- it is a 15-field row transform
fed into `build_rows`'s `row_transform` seam, so the written bytes are
genuine output of the real exporter, not a lookalike.

Sits alongside `tools/live_preflight.py` and `tools/evidence_report.py` as
their direct structural sibling: same `sys.path` bootstrap for direct-script
invocation, same dependencies-as-parameters discipline (this module builds
the pool in `main()`, never inside a shared helper), and the same
loud-on-malformed-input discipline `tools/canary_pins.py` established.

**Operator runbook.**

1. **What this tool produces.** A CRM CSV with the real 25-column header
   and shape, but with `decedent_name`/`applicant_name` (-> `fake_name_for`),
   `decedent_dod` (-> `fake_date_for`), and `decedent_address`/
   `applicant_address` (-> `fake_address_for`) replaced by deterministic
   synthetic values, plus the eight already-split property/mailing columns
   (`prop_street`/`prop_city`/`prop_state`/`prop_zip`,
   `mailing_street`/`mailing_city`/`mailing_state`/`mailing_zip`) each
   substituted independently through their matching `src.anonymize.pools`
   pool. `case_number` and `filing_date` pass through byte-identically --
   they are structural identifiers this project deliberately retains, not
   personal detail (D-20).

2. **All rows, not a slice (D-10).** This tool exports every row
   `crm_export` currently holds -- no `--limit`, no curated variety
   selection, no head-of-file truncation. The Phase 10 harvest is 212
   cases; the committed artifact's row count is meant to cross-validate
   the evidence report's own stated case count, and a curated or truncated
   export would silently break that cross-check.

3. **Why the substitution happens before the CRM split, not after.** The
   CRM CSV's "First Name"/"Last Name" columns come from `split_full_name`
   splitting a single joined name string, and the property/mailing address
   columns come from `split_address` splitting a single joined address
   string when no MCAD-filled columns exist. Feeding an already-split
   single token (a lone "First Name" cell, say) to `fake_name_for` would
   break its surname/given/middle pool pairing -- `fake_name_for` expects
   the whole joined name so it can decompose it the same way the parser
   that produced it did. Anonymizing the RAW row tuple before `_build_row`
   ever splits it keeps that pairing intact and, just as importantly, keeps
   this artifact's synthetic values consistent with the same real value's
   synthetic value in the committed anonymized HTML fixtures -- both paths
   share the same `pools.pick`/`fake_name_for`/`fake_date_for`/
   `fake_address_for` machinery, seeded off the same real string.

4. **This tool's database read is deliberately NOT routed through
   `src.bench.evidence.run_scalar_aggregate`.** That function's whole
   contract is exactly one row and one column per call -- it exists to make
   the evidence-report generator's PII boundary a structural guarantee, not
   a convention. Reading and anonymizing 212 CRM rows is structurally
   incompatible with that contract; carving a row-projecting exception into
   it would defeat the guarantee for every other caller, not just this one.
   This tool's read is the ONE place in this phase a row-projecting read
   over `cases`/`parties` (via `crm_export`) is correct, because
   anonymizing those rows in memory before the first byte is written is its
   entire job (12-RESEARCH.md's own "Important scoping note").

5. **The pre-commit PII-scan obligation.** The written CSV lands under
   `benchmarks/`, which is committed. Before committing, run
   `python -m src.anonymize.ci_scan tests/fixtures/ benchmarks/` locally
   (D-05/D-22) and read the generated markdown by eye -- the automated scan
   is a backstop, not a substitute for the human pass.

Usage:

    python -m tools.anonymized_export --out benchmarks/20260804T000000Z-anonymized.csv
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    # Allows `python tools/anonymized_export.py ...` (a direct script
    # invocation, not `python -m`) to import the `src` package -- mirrors
    # `tools/live_preflight.py`/`tools/evidence_report.py`'s own bootstrap.
    sys.path.insert(0, str(_REPO_ROOT))

from src.anonymize import pools  # noqa: E402
from src.anonymize.anonymizer import (  # noqa: E402
    CONFIDENTIAL_MARKER,
    fake_address_for,
    fake_date_for,
    fake_name_for,
)
from src.data.pool import build_pool  # noqa: E402
from src.export.csv_writer import HEADERS, build_rows  # noqa: E402


def _fake_name_preserving_none(value: str | None) -> str | None:
    """`fake_name_for` collapses a falsy input to `""` (its own "empty
    input -> empty output" convention) -- this wrapper additionally
    preserves a genuine `None` as `None` (a decedent/applicant slot the
    `crm_export` LEFT JOIN found no matching party for), matching this
    module's own `<behavior>` contract: `None` stays `None`, `""` stays
    `""`."""
    if value is None:
        return None
    return fake_name_for(value)


def _fake_date_preserving_none(value: str | None) -> str | None:
    """See `_fake_name_preserving_none`'s docstring -- same `None`-vs-`""`
    distinction, applied to `decedent_dod`."""
    if value is None:
        return None
    return fake_date_for(value)


def _fake_address_preserving_none(value: str | None) -> str | None:
    """See `_fake_name_preserving_none`'s docstring for the `None`-vs-`""`
    distinction. Additionally leaves the confidential-address literal --
    imported by identity as `CONFIDENTIAL_MARKER`, never re-typed -- verbatim:
    a court redaction is not PII (D-16's three-valued `parties.address`
    semantics)."""
    if value is None:
        return None
    if value == CONFIDENTIAL_MARKER:
        return value
    return fake_address_for(value)


def _pick_preserving_none(pool: tuple[str, ...], value: str | None) -> str | None:
    """`pools.pick` collapses a falsy input to `""` -- this wrapper
    additionally preserves a genuine `None` as `None`, matching the other
    three wrappers above. Each of the eight already-split property/mailing
    columns is substituted independently through its own matching pool
    (never re-joined and re-split) -- see this module's docstring, runbook
    step 3."""
    if value is None:
        return None
    return pools.pick(pool, value)


def anonymize_crm_row(row: tuple) -> tuple:
    """The 15-field row transform fed into `build_rows(..., row_transform=...)`.

    Unpacks positionally using the same field names `_build_row`
    (`src/export/csv_writer.py`) uses, so the two files read the same way,
    and returns a 15-field tuple in the identical input order -- an arity
    change here breaks loudly at `_build_row`'s own unpacking rather than
    silently mis-assigning a column (T-12-15).

    `case_number`/`filing_date` pass through byte-identically (D-20:
    structural identifiers, not personal detail). `decedent_name`/
    `applicant_name` -> `fake_name_for`; `decedent_dod` -> `fake_date_for`;
    `decedent_address`/`applicant_address` -> `fake_address_for` (with the
    confidential-address literal and a genuine `None` both preserved, see
    `_fake_address_preserving_none`). The eight already-split property/
    mailing columns are each substituted independently through their own
    matching `src.anonymize.pools` pool.
    """
    (
        case_number,
        filing_date,
        decedent_name,
        decedent_address,
        decedent_dod,
        applicant_name,
        applicant_address,
        prop_street,
        prop_city,
        prop_state,
        prop_zip,
        mail_street,
        mail_city,
        mail_state,
        mail_zip,
    ) = row

    return (
        case_number,
        filing_date,
        _fake_name_preserving_none(decedent_name),
        _fake_address_preserving_none(decedent_address),
        _fake_date_preserving_none(decedent_dod),
        _fake_name_preserving_none(applicant_name),
        _fake_address_preserving_none(applicant_address),
        _pick_preserving_none(pools.STREETS, prop_street),
        _pick_preserving_none(pools.CITIES, prop_city),
        _pick_preserving_none(pools.STATES, prop_state),
        _pick_preserving_none(pools.ZIPS, prop_zip),
        _pick_preserving_none(pools.STREETS, mail_street),
        _pick_preserving_none(pools.CITIES, mail_city),
        _pick_preserving_none(pools.STATES, mail_state),
        _pick_preserving_none(pools.ZIPS, mail_zip),
    )


def build_anonymized_export_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.anonymized_export",
        description=(
            "Anonymized-harvest CSV export CLI (D-08, D-10, EVID-03): writes every "
            "current crm_export row through the real byte-parity-locked build_rows/"
            "export path, with every personal value substituted at the row source. "
            "See this module's own docstring, the 'Operator runbook.' heading."
        ),
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Output CSV path, e.g. benchmarks/{run_date}-anonymized.csv",
    )
    parser.add_argument(
        "--date-pulled",
        default=None,
        help="Date Pulled column value (default: the current UTC %%m/%%Y, same as "
        "export_crm_csv's own default)",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Postgres DSN (default: the DATABASE_URL env var, same as every other "
        "build_pool caller)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_anonymized_export_parser()
    args = parser.parse_args(argv)

    date_pulled = args.date_pulled or datetime.now(timezone.utc).strftime("%m/%Y")

    pool = build_pool(dsn=args.database_url)
    try:
        rows = build_rows(pool, date_pulled, row_transform=anonymize_crm_row)
    finally:
        pool.close()

    out_path = args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(HEADERS)
        writer.writerows(rows)

    sys.stdout.write(f"{len(rows)} rows written to {out_path}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
