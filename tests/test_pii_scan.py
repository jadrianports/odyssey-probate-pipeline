"""Two-corpus tests for src/anonymize/ci_scan.py (FIX-03), implementing RESEARCH.md
Pitfall 3 explicitly: a scan validated only against real data risks silently accepting
synthetic values that happen to share its pattern shapes. Every "real-shaped" value used
here is hand-authored and fictional -- realistic *shape*, never real *data*.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest

from src.anonymize import pools
from src.anonymize.anonymizer import anonymize_html
from src.anonymize.ci_scan import Finding, ScanDecodeError, main, scan_path, scan_text
from src.export.csv_writer import HEADERS

NAME_CELL_TEMPLATE = (
    "<table><tr>"
    '<th class="ssTableHeader" id="PIr01">Decedent</th>'
    '<th class="ssTableHeader" id="PIr11">{name}</th>'
    "<td>{gender_dod}</td><td></td>"
    "<td>{attorney}</td>"
    "</tr>"
    "<tr><td>{address}</td></tr>"
    "</table>"
)

# Corpus 1: known-real-shaped PII -- realistic but entirely invented, never captured
# from the portal, and none of its tokens appear anywhere in src/anonymize/pools.py.
REAL_SHAPED_CORPUS = NAME_CELL_TEMPLATE.format(
    name="WHITMORE-BRACKETT, TABITHA",
    gender_dod="Female DOD: 07/31/1957",
    attorney="Corwin Delacroix\n  Retained\n281-330-7719(W)",
    address="4471 Larkspur Hollow Dr, Pinehaven, TX 77384",
)


def _synthetic_corpus() -> str:
    """Corpus 2: the anonymizer's own output over Task 2-style inputs, plus a document
    built from every entry of every pool -- must never trip the scan it is meant to
    pass."""
    docs = [
        anonymize_html(
            NAME_CELL_TEMPLATE.format(
                name="SMITH, JOHN",
                gender_dod="Male DOD: 03/14/2019",
                attorney="Ted A Cox\n  Retained\n713-956-9400(W)",
                address="123 Real St, Realtown, TX 77301",
            )
        ),
        anonymize_html(
            NAME_CELL_TEMPLATE.format(
                name="SMITH, JOHN Also Known As JOHNNY SMITH",
                gender_dod="",
                attorney="",
                address="",
            )
        ),
        anonymize_html(
            NAME_CELL_TEMPLATE.format(
                name="SMITH-JONES, MARY",
                gender_dod="",
                attorney="",
                address="** Confidential Address **",
            )
        ),
        anonymize_html(
            NAME_CELL_TEMPLATE.format(
                name="MARY SMITH", gender_dod="", attorney="", address="\xa0"
            )
        ),
    ]
    pool_dump = "\n".join(
        entry
        for pool in (
            pools.SURNAMES,
            pools.GIVEN_NAMES,
            pools.MIDDLE_NAMES,
            pools.STREETS,
            pools.CITIES,
            pools.ZIPS,
            pools.PHONES,
        )
        for entry in pool
    )
    return "\n".join(docs) + "\n" + pool_dump


def test_scan_text_flags_real_shaped_corpus():
    findings = scan_text(REAL_SHAPED_CORPUS, source="real-shaped-corpus")
    assert findings, "expected the real-shaped corpus to trip at least one finding"


def test_scan_text_passes_synthetic_corpus():
    findings = scan_text(_synthetic_corpus(), source="synthetic-corpus")
    assert findings == []


def test_scan_text_flags_non_reserved_phone():
    findings = scan_text("Attorney phone: 713-956-9400", source="<t>")
    assert any(f.pattern == "phone" for f in findings)


def test_scan_text_does_not_flag_reserved_range_phone():
    findings = scan_text("Attorney phone: 555-0142", source="<t>")
    assert findings == []


def test_scan_text_does_not_flag_lowercase_case_id_eq_prose_convention():
    """12-06: the Phase 10 friction log, lifted verbatim into the committed
    evidence report, cites CaseIDs via a lowercase 'case_id=NNNNNN' prose
    convention -- distinct from the capitalized 'CaseID=' URL-query-string
    shape already covered. Widened `_is_structural_identifier_context` to
    recognize it (a real 7-digit CaseID, not a phone number)."""
    findings = scan_text(
        "settled=True severity=abort rows=42 case_id=2876734 -- "
        "blank_load_bearing_fields=['case_number']",
        source="<t>",
    )
    assert findings == []


def test_scan_text_still_flags_a_real_phone_immediately_after_unrelated_text():
    """The case_id= widening must not become a blanket exemption -- a real
    phone-shaped number NOT immediately preceded by 'case_id=' still flags."""
    findings = scan_text("Attorney phone: case_i=2876734", source="<t>")
    assert any(f.pattern == "phone" for f in findings)


def test_scan_text_does_not_flag_any_pool_entry():
    corpus = "\n".join(
        entry
        for pool in (
            pools.SURNAMES,
            pools.GIVEN_NAMES,
            pools.MIDDLE_NAMES,
            pools.STREETS,
            pools.CITIES,
            pools.ZIPS,
            pools.PHONES,
        )
        for entry in pool
    )
    assert scan_text(corpus, source="<pools>") == []


def test_finding_for_suspected_real_name_does_not_carry_the_value():
    findings = scan_text(REAL_SHAPED_CORPUS, source="<t>")
    name_findings = [f for f in findings if f.pattern == "name"]
    assert name_findings
    for finding in name_findings:
        for value in vars(finding).values():
            if isinstance(value, str):
                assert "WHITMORE" not in value
                assert "TABITHA" not in value


# --- Attorney-name scan surface (CR-01 fix) -------------------------------------------
#
# Regression coverage for the gap `scan_text_flags_real_shaped_corpus` above did not
# actually prove: REAL_SHAPED_CORPUS plants both a real-shaped decedent name AND a
# real-shaped attorney name in the same fixture, so a non-empty `findings` assertion
# passes via `_scan_names` alone, whether or not the attorney name is ever
# independently flagged. These isolate the attorney field -- a pooled (synthetic)
# decedent name alongside a real-shaped attorney name -- so only `_scan_attorney_names`
# can be the source of the finding.

REAL_SHAPED_ATTORNEY_ONLY_CORPUS = NAME_CELL_TEMPLATE.format(
    name="ASHWORTH, AUGUSTINE",  # pooled: must not itself trip _scan_names
    # In fake_date_for's own synthetic output range (1990-2029): must not itself
    # trip _scan_dates, so only the attorney field can be the finding's source.
    gender_dod="Female DOD: 07/28/2001",
    attorney="Bartholomew Q. Fitzgerald III\n  Retained\n936-555-0142(W)",
    address="906 SILVERLEAF WAY, NEW CALDER, TX 77316",  # pooled street
)


def test_scan_text_flags_real_shaped_attorney_name_in_isolation():
    """Proves the new attorney scan surface itself, not a coincidental hit from
    `_scan_names`/`_scan_addresses` on an unrelated field in the same fixture."""
    findings = scan_text(REAL_SHAPED_ATTORNEY_ONLY_CORPUS, source="<t>")
    assert any(f.pattern == "attorney-name" for f in findings), (
        "expected the isolated real-shaped attorney name to trip "
        "_scan_attorney_names -- got no attorney-name finding"
    )
    # And confirm no OTHER surface is what tripped it -- name/address are both
    # pooled in this fixture, so only attorney-name should ever fire here.
    assert [f.pattern for f in findings] == ["attorney-name"]


def test_scan_text_flags_real_shaped_attorney_name_does_not_carry_the_value():
    findings = scan_text(REAL_SHAPED_ATTORNEY_ONLY_CORPUS, source="<t>")
    attorney_findings = [f for f in findings if f.pattern == "attorney-name"]
    assert attorney_findings
    for finding in attorney_findings:
        for value in vars(finding).values():
            if isinstance(value, str):
                assert "Bartholomew" not in value
                assert "Fitzgerald" not in value


def test_scan_text_does_not_flag_attorney_phone_extension_marker_after_a_pooled_name():
    """A real, multi-node attorney cell's trailing '(W)'/'(H)' extension marker --
    left deliberately untouched by anonymizer.py::_queue_attorney once the name
    node has already been found -- must not be misread as a second, unpooled
    'name' by the scanner mirroring that same heuristic."""
    html = (
        '<table><tr>'
        '<th class="ssTableHeader" id="PIr01">Applicant</th>'
        '<th class="ssTableHeader" id="PIr11">ASHWORTH, AUGUSTINE</th>'
        '<td></td><td></td>'
        '<td><b>KIERAN FAIRFAX</b><br/>  <i>Retained</i><br/>555-0108(W)</td>'
        '</tr><tr><td>906 SILVERLEAF WAY, NEW CALDER, TX 77316</td></tr></table>'
    )
    findings = scan_text(html, source="<t>")
    assert [f for f in findings if f.pattern == "attorney-name"] == []


def test_scan_text_passes_synthetic_attorney_after_anonymization():
    out = anonymize_html(REAL_SHAPED_ATTORNEY_ONLY_CORPUS)
    findings = scan_text(out, source="<t>")
    assert [f for f in findings if f.pattern == "attorney-name"] == []


def test_scan_path_walks_html_files_and_is_deterministic(tmp_path: Path):
    (tmp_path / "a.html").write_text(REAL_SHAPED_CORPUS, encoding="utf-8")
    (tmp_path / "b.html").write_text(_synthetic_corpus(), encoding="utf-8")
    first = scan_path(tmp_path)
    second = scan_path(tmp_path)
    assert first == second
    assert any(f.file.endswith("a.html") for f in first)
    assert not any(f.file.endswith("b.html") for f in first)


def test_scan_path_over_committed_fixture_tree_yields_no_findings():
    """Every .html committed under tests/fixtures/ must survive the scan clean.

    This is the gate that keeps a public repo publishable, so it is deliberately
    tree-wide rather than scoped to one directory: a fixture added later is caught
    here without anyone remembering to extend a list.
    """
    fixtures_dir = Path(__file__).parent / "fixtures"
    findings = scan_path(fixtures_dir)
    assert findings == [], f"committed fixtures tripped the PII scan: {findings}"


# --- SCANNED_GLOBS widening (D-22, this plan) -----------------------------------------
#
# Extends scan_path's coverage from "*.html" only to html/json/md/txt, and main() from
# args[0] only to every path argument. See src/anonymize/ci_scan.py:120-131's prior
# state (module docstring / RESEARCH.md Pitfall 3) for exactly what was missing.


def test_scan_path_walks_json_and_md_files(tmp_path: Path):
    (tmp_path / "a.json").write_text(
        json.dumps({"note": REAL_SHAPED_CORPUS}), encoding="utf-8"
    )
    (tmp_path / "b.md").write_text(_synthetic_corpus(), encoding="utf-8")
    findings = scan_path(tmp_path)
    assert any(f.file.endswith("a.json") for f in findings)
    assert not any(f.file.endswith("b.md") for f in findings)


def test_scan_path_walks_txt_files(tmp_path: Path):
    (tmp_path / "c.txt").write_text(REAL_SHAPED_CORPUS, encoding="utf-8")
    findings = scan_path(tmp_path)
    assert any(f.file.endswith("c.txt") for f in findings)


def test_scan_path_is_sorted_and_deterministic_across_globs(tmp_path: Path):
    (tmp_path / "a.txt").write_text(REAL_SHAPED_CORPUS, encoding="utf-8")
    (tmp_path / "b.html").write_text(REAL_SHAPED_CORPUS, encoding="utf-8")
    (tmp_path / "c.json").write_text(
        json.dumps({"note": REAL_SHAPED_CORPUS}), encoding="utf-8"
    )
    (tmp_path / "d.md").write_text(REAL_SHAPED_CORPUS, encoding="utf-8")

    first = scan_path(tmp_path)
    second = scan_path(tmp_path)
    assert first == second
    assert first, "expected every planted file to trip at least one finding"

    files_in_order = [f.file for f in first]
    assert files_in_order == sorted(files_in_order), (
        "findings must be ordered by path across all globs, never grouped by "
        "which glob pattern matched"
    )
    # a.txt sorts first by path even though "*.txt" is the LAST pattern in
    # SCANNED_GLOBS -- if ordering were grouped by glob, b.html's findings
    # would appear first instead. This is the proof ordering is truly
    # sorted-path, not glob-order.
    assert files_in_order[0].endswith("a.txt")


def test_scan_path_scans_each_file_once(tmp_path: Path):
    """A file can only match one of the four (disjoint-by-extension) globs today,
    but the union-then-sorted-set construction in scan_path must still be proven to
    never emit a duplicate Finding for a single matched file."""
    (tmp_path / "only.json").write_text(
        json.dumps({"phone": "Attorney phone: 713-956-9400"}), encoding="utf-8"
    )
    findings = scan_path(tmp_path)
    assert len(findings) == 1


def test_scan_path_empty_inputs_return_no_findings(tmp_path: Path):
    assert scan_path(tmp_path / "does-not-exist") == []

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert scan_path(empty_dir) == []

    zero_byte_dir = tmp_path / "zero-byte"
    zero_byte_dir.mkdir()
    (zero_byte_dir / "empty.json").write_bytes(b"")
    assert scan_path(zero_byte_dir) == []


def test_scan_path_rejects_non_utf8_file_loudly(tmp_path: Path, capsys):
    (tmp_path / "bad.json").write_bytes(b"\xff\xfe not utf-8")

    with pytest.raises(ScanDecodeError):
        scan_path(tmp_path)

    exit_code = main([str(tmp_path)])
    captured = capsys.readouterr()
    assert exit_code != 0
    assert "bad.json" in captured.err


def test_main_scans_every_path_argument(tmp_path: Path):
    """Against the pre-change main (scan_path(Path(args[0])) only), this fails --
    the second directory's finding would never be seen."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (second / "leak.md").write_text(REAL_SHAPED_CORPUS, encoding="utf-8")

    assert main([str(first), str(second)]) == 1


def test_entity_encoded_address_span_locates_the_address_not_the_file_head():
    """A finding's span must point at the bytes that tripped the scan.

    `Finding` carries no matched value by design, so the span is the reviewer's
    only pointer -- and real portal HTML is dense with `&nbsp;`. `get_text()`
    resolves that to `\\xa0`, so an exact source lookup misses; the span must fall
    back to a whitespace-flexible match rather than silently blaming offset 0.
    """
    address = "4471&nbsp;Larkspur Hollow Dr, Pinehaven, TX 77384"
    html = NAME_CELL_TEMPLATE.format(
        # A pooled name so only the address trips, isolating what is asserted.
        name="ASHWORTH, AUGUSTINE",
        gender_dod="",
        attorney="",
        address=address,
    )
    findings = [f for f in scan_text(html) if f.pattern == "street-address"]
    assert len(findings) == 1
    start, end = findings[0].span
    assert start > 0, "span fell back to the file head instead of locating the address"
    assert html[start:end] == address


def test_finding_is_a_frozen_dataclass_without_a_value_field():
    finding = Finding(file="x.html", line=1, pattern="phone", span=(0, 5))
    assert finding.file == "x.html"
    assert finding.line == 1
    assert finding.pattern == "phone"
    assert finding.span == (0, 5)
    assert not hasattr(finding, "value")


# --- Search-results-page "Style/Defendant Info" regression ---------------------------
#
# Regression coverage for the blind spot this task fixed: `_scan_names` keys off
# `th.ssTableHeader[id^='PIr1']` (detail-page-only markup) and `_collect_replacements`
# keys off the matching `_ROLE_SELECTOR`, so neither ever visited a search-results
# page's "Style/Defendant Info" column -- confirmed against real captured
# `tests/fixtures/happy_path/search_*.html`, which committed real, unanonymized
# case-party names under that blind spot. Every "real" value here is hand-authored and
# fictional, matching this file's own header note.


def _search_result_row(case_id: str, case_number: str, style: str) -> str:
    return (
        '<tr><td valign="top">'
        f'<a href="CaseDetail.aspx?CaseID={case_id}">{case_number}</a>'
        "</td><td></td>"
        f'<td valign="top"><div>{style}</div></td></tr>'
    )


def _search_results_page(*rows: str) -> str:
    header = (
        "<table><tr>"
        '<th class="ssSearchResultHeader"><b>Case Number</b></th>'
        '<th class="ssSearchResultHeader"><b>Citation Number</b></th>'
        '<th class="ssSearchResultHeader"><b>Style/Defendant Info</b></th>'
        "</tr>"
    )
    return header + "".join(rows) + "</table>"


REAL_SHAPED_SEARCH_RESULTS = _search_results_page(
    _search_result_row(
        "1234567", "26-99999-P", "Estate of: WHITMORE-BRACKETT, TABITHA"
    ),
    _search_result_row(
        "1234568",
        "26-99998-C",
        "Larkspur Holdings, Ltd. vs. Corwin Delacroix, All Other Occupants",
    ),
    _search_result_row("1234569", "26-99997-G", "GUARDIANSHIP OF:  Nolan Fairbrook"),
    _search_result_row("1234570", "26-99996-C", "State of Texas vs. Delia Marchetti"),
)


def test_scan_text_flags_real_shaped_search_result_style():
    """Pre-fix, `_scan_names`'s `th.ssTableHeader[id^='PIr1']` selector matches
    nothing on this markup, so this must not be the only detector exercised --
    the search-results-specific scanner is what should trip here."""
    findings = scan_text(REAL_SHAPED_SEARCH_RESULTS, source="real-search-results")
    style_findings = [f for f in findings if f.pattern == "search-result-style"]
    assert len(style_findings) >= 4, (
        "expected every planted real search-result style cell to be flagged"
    )


def test_scan_text_flags_real_shaped_search_result_style_does_not_carry_the_value():
    findings = scan_text(REAL_SHAPED_SEARCH_RESULTS, source="<t>")
    style_findings = [f for f in findings if f.pattern == "search-result-style"]
    assert style_findings
    for finding in style_findings:
        for value in vars(finding).values():
            if isinstance(value, str):
                assert "WHITMORE" not in value
                assert "TABITHA" not in value
                assert "Delacroix" not in value


def test_anonymize_html_scrubs_search_result_style_names():
    out = anonymize_html(REAL_SHAPED_SEARCH_RESULTS)
    assert "WHITMORE" not in out
    assert "TABITHA" not in out
    assert "Larkspur Holdings" not in out
    assert "Delacroix" not in out
    assert "Fairbrook" not in out
    assert "Marchetti" not in out
    # CaseIDs and case numbers must survive byte-identical.
    assert "CaseID=1234567" in out
    assert "26-99999-P" in out
    assert "CaseID=1234570" in out
    assert "26-99996-C" in out
    # Structural labels/connectors are preserved verbatim.
    assert "Estate of:" in out
    assert " vs. " in out
    assert "GUARDIANSHIP OF:" in out
    assert "State of Texas" in out


def test_scan_text_passes_search_result_style_after_anonymization():
    """The anonymizer's own output over the real-shaped corpus above must not trip
    the scanner it is meant to satisfy -- the same "two corpora" discipline this
    file's module docstring establishes for every other PII pattern."""
    out = anonymize_html(REAL_SHAPED_SEARCH_RESULTS)
    findings = scan_text(out, source="anonymized-search-results")
    style_findings = [f for f in findings if f.pattern == "search-result-style"]
    assert style_findings == []


def test_scan_text_does_not_flag_state_of_texas_or_boilerplate_style_cells():
    """The fixed government plaintiff and known UI boilerplate must never be
    misidentified as a person's name."""
    boilerplate_page = _search_results_page(
        _search_result_row(
            "1111111", "26-11111-C", "State of Texas vs. ASHWORTH, AUGUSTINE"
        ),
        _search_result_row("1111112", "26-11112-C", "Location : All County CourtsHelp"),
        _search_result_row(
            "1111113", "26-11113-C", "FILED IN ERROR\n(EFILE TECH ERROR)"
        ),
    )
    findings = scan_text(boilerplate_page, source="<t>")
    assert [f for f in findings if f.pattern == "search-result-style"] == []


# --- *.csv scanning (D-09, this plan) -------------------------------------------------
#
# `_scan_names`/`_scan_addresses` above are HTML-anchored (a `th.ssTableHeader[...]`
# id) and return zero findings on a CSV no matter what it contains -- these tests
# cover the new column-anchored CSV check that gives the scanner a genuine failure
# mode on this artifact type, without breaking the positive-allowlist design or the
# no-matched-value Finding convention. Every "real" name/address here is
# hand-authored and fictional, matching this file's own module docstring.


def _csv_text(*data_rows: dict[str, str]) -> str:
    """Build CSV text over HEADERS via csv.writer, exactly the encoding
    `build_rows`'s own file-write path produces (so quoting of embedded commas
    matches real output), with unlisted columns defaulting to "".
    """
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(HEADERS)
    for row in data_rows:
        writer.writerow([row.get(header, "") for header in HEADERS])
    return buf.getvalue()


_REAL_SHAPED_CSV_NAME_ROW = {
    "Case Number": "26-99999-P",
    "First Name": "Tabitha",
    "Last Name": "Whitmore-Brackett",
}

_REAL_SHAPED_CSV_ADDRESS_ROW = {
    "Case Number": "26-99999-P",
    "Property Street": "4471 Larkspur Hollow Dr",
}


def test_scan_path_walks_csv_files(tmp_path: Path):
    (tmp_path / "leak.csv").write_text(
        _csv_text(_REAL_SHAPED_CSV_NAME_ROW), encoding="utf-8"
    )
    findings = scan_path(tmp_path)
    assert any(f.file.endswith("leak.csv") for f in findings)


def test_scan_text_flags_real_shaped_csv_name_column():
    findings = scan_text(_csv_text(_REAL_SHAPED_CSV_NAME_ROW), source="<csv>")
    assert len(findings) > 0


def test_scan_text_flags_real_shaped_csv_address_column():
    findings = scan_text(_csv_text(_REAL_SHAPED_CSV_ADDRESS_ROW), source="<csv>")
    assert len(findings) > 0


def test_scan_text_passes_golden_csv_fixture():
    """The committed golden fixture (byte-parity DATA-08 golden) must keep
    scanning clean under the widened glob and the new check."""
    golden_path = Path(__file__).parent / "fixtures" / "golden" / "crm_export_golden.csv"
    findings = scan_text(golden_path.read_text(encoding="utf-8"), source="<golden>")
    assert findings == []


@pytest.mark.requires_postgres
def test_scan_text_passes_real_anonymized_export_output(pg_pool, db, tmp_path):
    """The must-pass side, proven against the REAL output of
    tools/anonymized_export.py -- a seeded real-shaped row run through the actual
    CLI -- not a hand-typed synthetic CSV."""
    from src.data.refresh import refresh_crm_export
    from tools.anonymized_export import main as anonymized_export_main

    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id, filing_date) VALUES (%s,%s,%s)",
            ("26-77733-P", "7773333", "06/06/2026"),
        )
        cur.execute(
            "INSERT INTO parties (case_number, party_ordinal, role, name, address) "
            "VALUES (%s,%s,%s,%s,%s)",
            (
                "26-77733-P",
                0,
                "Decedent",
                "Jordan Realperson",
                "456 Genuine Ave, Sometown, TX 77302",
            ),
        )
    db.commit()
    assert refresh_crm_export(pg_pool) is True

    out_path = tmp_path / "real-anonymized.csv"
    exit_code = anonymized_export_main(
        [
            "--out",
            str(out_path),
            "--date-pulled",
            "07/2026",
            "--database-url",
            pg_pool.conninfo,
        ]
    )
    assert exit_code == 0

    findings = scan_text(out_path.read_text(encoding="utf-8"), source=str(out_path))
    assert findings == []


def test_scan_text_ignores_markdown_comma_separated_header_lookalike_not_on_first_line():
    """The CSV check's content-sniff reads the text's FIRST line only (RESEARCH.md
    Pitfall 2) -- a header-lookalike line further down must not trip it."""
    body = (
        "# Report\n\n"
        "Example row shape: " + ",".join(HEADERS) + "\n"
        "26-99999-P,Tabitha,Whitmore-Brackett,"
        + ",".join([""] * (len(HEADERS) - 3))
        + "\n"
    )
    findings = scan_text(body, source="<md>")
    assert [f for f in findings if f.pattern.startswith("csv-")] == []


def test_scan_text_ignores_csv_whose_first_line_does_not_match_headers():
    text = "Name,Address\nTabitha Whitmore-Brackett,4471 Larkspur Hollow Dr\n"
    findings = scan_text(text, source="<csv>")
    assert [f for f in findings if f.pattern.startswith("csv-")] == []


def test_csv_check_finding_carries_no_matched_value():
    findings = scan_text(_csv_text(_REAL_SHAPED_CSV_NAME_ROW), source="<csv>")
    csv_findings = [f for f in findings if f.pattern.startswith("csv-")]
    assert csv_findings
    for finding in csv_findings:
        for value in vars(finding).values():
            if isinstance(value, str):
                assert "Whitmore" not in value
                assert "Tabitha" not in value


def test_scan_text_csv_empty_name_and_address_cells_produce_no_finding():
    empty_row = {"Case Number": "26-99999-P"}
    findings = scan_text(_csv_text(empty_row), source="<csv>")
    assert findings == []


def test_scan_text_csv_confidential_marker_in_address_column_produces_no_finding():
    """The golden fixture carries `** Confidential Address **` under a Relation 1
    Mailing Street cell -- mirrors _scan_addresses's own confidential-marker skip."""
    from src.anonymize.anonymizer import CONFIDENTIAL_MARKER

    row = {
        "Case Number": "26-99999-P",
        "Relation 1 Mailing Street": CONFIDENTIAL_MARKER,
    }
    findings = scan_text(_csv_text(row), source="<csv>")
    assert findings == []


# A date `fake_date_for` structurally cannot emit: day 31 (its range stops at 28)
# and year 1975 (its range starts at 1990). So a finding here can only come from
# the date scanner recognising the label, never from the value coincidentally
# looking unsynthetic.
_UNSYNTHETIC_DOD = "10/31/1975"


def test_unsynthetic_date_is_outside_the_synthetic_output_space():
    """Guard the guard: if fake_date_for's range ever widens to include this
    value, every assertion below would pass vacuously."""
    from src.anonymize.ci_scan import _date_in_synthetic_output_space

    assert _date_in_synthetic_output_space(_UNSYNTHETIC_DOD) is False


@pytest.mark.parametrize(
    "label",
    [
        "DOD",
        "DOB",
        "Date of Death",
        "Date of Birth",
        "date of death",
        "Date  of   Death",
    ],
)
def test_scan_dates_catches_every_date_of_death_label_shape(label):
    """Regression: `_DATE_LABEL_RE` originally matched only the abbreviated
    `DOD:`/`DOB:` portal-HTML labels, so the spelled-out form this repo's own CSV
    exporter writes was invisible to the gate. Found 2026-08-07 by the retroactive
    Phase 10/12 security audit (T-10-42 class).
    """
    findings = scan_text(f"prose {label}: {_UNSYNTHETIC_DOD} more prose", source="<text>")
    assert [f.pattern for f in findings] == ["dod"]


def test_scan_text_csv_notes_column_date_of_death_is_scanned():
    """The live surface the label gap actually exposed.

    `src/export/csv_writer.py` fills the `Notes` column with
    `"Date of Death: MM/DD/YYYY"`. `Notes` is not in `_CSV_NAME_COLUMNS` or
    `_CSV_ADDRESS_COLUMNS`, so the column-anchored CSV scanner never inspects it --
    the text-global date scanner is the only thing standing between a real date of
    death and a committed artifact. Before the fix this produced zero findings.
    """
    row = {
        "Case Number": "26-99999-P",
        "Notes": f"Date of Death: {_UNSYNTHETIC_DOD}",
    }
    findings = scan_text(_csv_text(row), source="<csv>")
    assert [f.pattern for f in findings] == ["dod"]


def test_scan_text_csv_notes_column_synthetic_date_of_death_is_clean():
    """The other half: a date inside fake_date_for's output space must NOT trip the
    widened label, or the whole committed 212-row CSV would fail CI. (Its 144
    `Date of Death:` values are all synthetic -- verified during the audit.)
    """
    row = {
        "Case Number": "26-99999-P",
        "Notes": "Date of Death: 05/10/2021",
    }
    findings = scan_text(_csv_text(row), source="<csv>")
    assert findings == []


def test_committed_anonymized_csv_notes_dates_are_all_synthetic():
    """Fixture-level: assert the artifact actually on disk is clean, not merely
    that the scanner would catch it if it weren't. Non-vacuity guarded -- a CSV
    that stopped carrying Notes dates would fail rather than silently pass.
    """
    from src.anonymize.ci_scan import _date_in_synthetic_output_space

    csv_paths = sorted(Path("benchmarks").glob("*-anonymized.csv"))
    assert csv_paths, "no committed anonymized CSV found under benchmarks/"

    prefix = "Date of Death: "
    total = 0
    offenders = []
    for path in csv_paths:
        rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8"))))
        notes_index = rows[0].index("Notes")
        for line_no, row in enumerate(rows[1:], start=2):
            value = row[notes_index] if len(row) > notes_index else ""
            if not value.startswith(prefix):
                continue
            total += 1
            if not _date_in_synthetic_output_space(value[len(prefix) :]):
                offenders.append(f"{path}:{line_no}")

    assert total > 0, "no `Date of Death:` values found -- non-vacuity guard tripped"
    assert offenders == [], f"unsynthetic date(s) of death committed: {offenders}"
