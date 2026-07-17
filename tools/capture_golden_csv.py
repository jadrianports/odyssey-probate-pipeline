"""One-time harness that captures the DATA-08 golden CSV fixture.

This script is an INDEPENDENT WITNESS (D-02, 02-RESEARCH.md Open Question 1):
it drives the real, UNMODIFIED legacy extraction and formatting code --
`OdysseyProbatePipeline._extract_case_detail`, `OdysseyProbateApp._split_address`,
`OdysseyProbateApp._proper_case`, and a verbatim transcription of
`OdysseyProbateApp._export_csv`'s row-building -- against the anonymized
happy-path fixtures, and writes the result to
tests/fixtures/golden/crm_export_golden.csv.

Deliberately NOT imported by anything under src/ -- if the golden were derived
from the same code Plan 07's exporter is meant to be tested against, that
byte-parity test would be circular and worthless. This script only ever
imports the legacy single-file module and stdlib/Playwright.

Runs entirely offline: every `page.goto()` call loads a local `file://`
fixture, no network I/O of any kind.

Usage:
    python tools/capture_golden_csv.py

Re-running reproduces the committed golden byte-for-byte, because the
"Date Pulled" column below is pinned to a fixed constant rather than
`datetime.now()` (02-RESEARCH.md Pitfall 5). Plan 07's golden test must pin
the SAME `DATE_PULLED` value.

Plan 07 correction: `case_info["case_number"]` used to be left as `""` for
every fixture (legacy's `_extract_case_detail` just echoes back whatever
`case_info` was handed -- montgomery_probate_odyssey_mctx_org.py:511 --  it
never derives a case number from the page itself), so column 0 of the golden
came out blank in every row. That was a harness gap, not a faithful legacy
output: `_export_csv` writes `case_number` verbatim as CSV column 0
(`:1255-1256`), and legacy's real flat schema always had a populated
`case_number` by the time a case reached export. `src/data/ingest.py`
(Plan 06) hit the same gap for the *real* ingest path and fixed it by
extracting the case number straight from the CaseDetail page's own
"Case No. <span>...</span>" header. This harness now does the SAME
extraction, byte-for-byte identical regex, so the golden's Case Number
column agrees with what the shipped exporter (reading `case_number` off the
`crm_export` MV, itself populated by that same `src/data/ingest.py`
extraction) will produce. This is the ONLY change to legacy's row-building --
`_export_csv`'s own logic is still driven completely unmodified.
"""

from __future__ import annotations

import csv
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from montgomery_probate_odyssey_mctx_org import (  # noqa: E402 (path insert must run first)
    OdysseyProbateApp,
    OdysseyProbatePipeline,
)

# Identical to src/data/ingest.py's `_CASE_NUMBER_RE` -- the CaseDetail page's
# own case-number header. Kept as a literal duplicate (not an import) so this
# harness's only src/ dependency stays zero, per the module docstring above.
_CASE_NUMBER_RE = re.compile(r"Case No\.\s*<span[^>]*>([^<]+)</span>")


def _extract_case_number(html: str) -> str:
    """Pull the `26-NNNNN-P`-shaped case number from the CaseDetail page header.

    Mirrors `src/data/ingest.py::_extract_case_number` exactly -- same regex,
    same "" fallback -- so the golden and the shipped ingest path agree on
    every case number byte-for-byte.
    """
    match = _CASE_NUMBER_RE.search(html)
    return match.group(1).strip() if match else ""

HAPPY_PATH_DIR = REPO_ROOT / "tests" / "fixtures" / "happy_path"
GOLDEN_PATH = REPO_ROOT / "tests" / "fixtures" / "golden" / "crm_export_golden.csv"

# Frozen "Date Pulled" value -- legacy computes this as
# `datetime.now().strftime("%m/%Y")` (montgomery_probate_odyssey_mctx_org.py:1200).
# A live capture would make the golden drift every calendar month (Pitfall 5).
# Plan 07's golden test must pin this exact string.
DATE_PULLED = "07/2026"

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


def _extract_raw_cases() -> list[dict]:
    """Drive the real, unmodified `OdysseyProbatePipeline._extract_case_detail`
    against every happy-path detail fixture, offline, via a local file:// page.

    `case_number`/`filing_date`/`case_type`/`case_status` are left as the empty
    strings legacy tolerates -- this harness only exercises the detail-page
    extraction + formatting path, not the search-results phase that would
    normally supply those fields (matching what the shipped Phase 2 ingest
    path will carry at this point per 02-02-PLAN.md Task 1).
    """
    pipeline = OdysseyProbatePipeline(
        db=None, start_date="", end_date="", log_callback=lambda *a, **k: None,
    )

    raw_cases: list[dict] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            for html_path in sorted(HAPPY_PATH_DIR.glob("detail_*.html")):
                sidecar = json.loads(html_path.with_suffix(".json").read_text(encoding="utf-8"))
                case_id = sidecar["semantic_key"]["fields"]["CaseID"]
                html_text = html_path.read_text(encoding="utf-8")
                page.goto(html_path.resolve().as_uri())
                case_info = {
                    "case_number": _extract_case_number(html_text),
                    "case_id": case_id,
                    "url": sidecar["request_url"],
                    "filing_date": "",
                    "case_type": "",
                    "case_status": "",
                }
                raw = pipeline._extract_case_detail(page, case_info)
                raw_cases.append(raw)
        finally:
            browser.close()
    return raw_cases


def _build_row(raw: dict) -> list[str]:
    """Transcribe `OdysseyProbateApp._export_csv`'s row-building VERBATIM
    (montgomery_probate_odyssey_mctx_org.py:1230-1281), calling the legacy
    `_split_address`/`_proper_case` static methods directly rather than
    reimplementing them.

    Phase 2's MCAD property/mailing columns are not populated by this harness
    (D-08 defers live MCAD orchestration to Phase 3) -- `prop_street` and
    `mail_street` are always empty here, so the property-else-split and
    mailing-else-property fallbacks always take the "split the decedent
    address" branch, exactly as legacy does for any case it never MCAD-matched.
    """
    dec_first = raw["decedent_first_name"]
    dec_last = raw["decedent_last_name"]
    dec_address = raw["decedent_address"]
    dod = raw["decedent_dod"]
    app_first = raw["applicant_first_name"]
    app_last = raw["applicant_last_name"]
    app_address = raw["applicant_address"]
    filing_date = raw["filing_date"]
    case_number = raw["case_number"]

    prop_street = prop_city = prop_state = prop_zip = ""
    mail_street = mail_city = mail_state = mail_zip = ""

    # Use MCAD-filled columns when available; fall back to splitting decedent_address.
    if prop_street:
        p_street, p_city, p_state, p_zip = prop_street, prop_city, prop_state, prop_zip
    else:
        p_street, p_city, p_state, p_zip = OdysseyProbateApp._split_address(dec_address)

    # Mailing fallback: use property address if mailing is empty.
    if not mail_street and p_street:
        mail_street = p_street
        mail_city = mail_city or p_city
        mail_state = mail_state or p_state
        mail_zip = mail_zip or p_zip

    app_street, app_city, app_state, app_zip = OdysseyProbateApp._split_address(app_address)
    notes = f"Date of Death: {dod}" if dod else ""

    return [
        case_number,
        OdysseyProbateApp._proper_case(dec_first, "first_name"),
        OdysseyProbateApp._proper_case(dec_last, "last_name"),
        OdysseyProbateApp._proper_case(p_street, "property_street"),
        OdysseyProbateApp._proper_case(p_city, "property_city"),
        p_state,
        p_zip,
        OdysseyProbateApp._proper_case(mail_street, "mailing_street"),
        OdysseyProbateApp._proper_case(mail_city, "mailing_city"),
        mail_state,
        mail_zip,
        "",  # Phone
        OdysseyProbateApp._proper_case(app_first, "first_name"),
        OdysseyProbateApp._proper_case(app_last, "last_name"),
        OdysseyProbateApp._proper_case(app_street, "mailing_street"),
        OdysseyProbateApp._proper_case(app_city, "mailing_city"),
        app_state,
        app_zip,
        "",  # Relation 1 Phone
        notes,
        filing_date,
        DATE_PULLED,
        "Probate",
        "Montgomery",
        "Montgomery Probate",
    ]


def main() -> None:
    raw_cases = _extract_raw_cases()

    # Legacy reads `ORDER BY id DESC` (montgomery_probate_odyssey_mctx_org.py:1190)
    # -- id is SQLite's insertion-order autoincrement, so DESC means
    # "most-recently-inserted first". This harness "inserts" fixtures in
    # sorted-filename order (`_extract_raw_cases`'s `sorted(...)` glob), so the
    # deterministic equivalent of ORDER BY id DESC is simply that list reversed.
    raw_cases.reverse()

    GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(GOLDEN_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(HEADERS)
        for raw in raw_cases:
            writer.writerow(_build_row(raw))

    print(f"Wrote {len(raw_cases)} rows to {GOLDEN_PATH}")


if __name__ == "__main__":
    main()
