"""Tests for src/anonymize/pools.py and src/anonymize/anonymizer.py (FIX-01, FIX-02).

Two corpora, deliberately kept obviously-fake throughout: every "real" value used here
(names, addresses, phones, dates) is hand-authored and fictional -- no captured fixture
and no real person's data appears in this file, per this task's own instruction not to
put real PII in a test file.
"""

from __future__ import annotations

import difflib
import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.anonymize import pools
from src.anonymize.anonymizer import anonymize_html, fake_name_for

REPO_ROOT = Path(__file__).resolve().parents[1]

# A single party row, name cell id="PIr11" paired with role id="PIr01" (the
# spike-verified PIr0X role / PIr1X name convention), followed by the address row.
NAME_CELL_TEMPLATE = (
    "<table><tr>"
    '<th class="ssTableHeader" id="PIr01">Decedent</th>'
    '<th class="ssTableHeader" id="PIr11">{name}</th>'
    "<td></td><td></td><td></td>"
    "</tr>"
    "<tr><td>{address}</td></tr>"
    "</table>"
)

# --- Task 1: pools.py --------------------------------------------------------------


def test_pick_is_deterministic_across_calls():
    a = pools.pick(pools.SURNAMES, "SMITH")
    b = pools.pick(pools.SURNAMES, "SMITH")
    assert a == b


def test_pick_normalizes_case_before_hashing():
    assert pools.pick(pools.SURNAMES, "SMITH") == pools.pick(pools.SURNAMES, "smith")


def test_pick_matches_pinned_expected_literal():
    # Pins the exact SALT + hash construction: a future change to either fails this
    # loudly rather than silently re-mapping every already-committed fixture.
    assert pools.pick(pools.SURNAMES, "SMITH") == "JENNINGS"
    assert pools.pick(pools.SURNAMES, "smith") == "JENNINGS"
    assert pools.pick(pools.SURNAMES, "JONES") == "IVERSEN"


def test_pick_no_trivial_collision_on_common_surnames():
    assert pools.pick(pools.SURNAMES, "SMITH") != pools.pick(pools.SURNAMES, "JONES")


def test_pick_empty_or_whitespace_value_returns_empty_string():
    assert pools.pick(pools.SURNAMES, "") == ""
    assert pools.pick(pools.SURNAMES, "   ") == ""


def test_surnames_pool_has_hyphenated_and_multiword_entries():
    assert any("-" in s for s in pools.SURNAMES)
    assert any(" " in s for s in pools.SURNAMES)


def test_zips_pool_has_no_leading_zero_entries():
    """DATA-08 D-04: the pool must stay Montgomery-shaped (77xxx) or otherwise
    non-leading-zero. A leading-zero ZIP here would make `harden_cell`'s
    (correct, DATA-09) apostrophe-escaping diverge from the DATA-08 golden's
    unescaped legacy output on whichever fixture picks it -- see
    src/anonymize/pools.py::ZIPS docstring. Leading-zero-ZIP hardening
    itself is proven independently by test_csv_hardening.py's own literal.
    """
    assert not any(z.startswith("0") for z in pools.ZIPS)


def test_phones_pool_all_in_reserved_fictional_range():
    for phone in pools.PHONES:
        assert re.fullmatch(r"555-01\d{2}", phone), phone


def test_pools_module_does_not_use_builtin_hash():
    import inspect

    source = inspect.getsource(pools)
    assert not re.search(r"\bhash\(", source)


def test_faker_is_not_installed():
    with pytest.raises(ImportError):
        import faker  # noqa: F401


# --- Task 2: anonymizer.py ----------------------------------------------------------


def _name_cell(out: str) -> str:
    m = re.search(r'id="PIr11">([^<]*)</th>', out)
    assert m is not None, out
    return m.group(1)


def test_anonymize_html_reverses_last_first_shape_and_removes_real_values():
    html = NAME_CELL_TEMPLATE.format(name="SMITH, JOHN", address="")
    out = anonymize_html(html)
    assert "SMITH" not in out
    assert "JOHN" not in out
    cell = _name_cell(out)
    assert cell.count(",") == 1


def test_anonymize_html_preserves_also_known_as_suffix_and_replaces_both_names():
    html = NAME_CELL_TEMPLATE.format(name="SMITH, JOHN Also Known As JOHNNY SMITH", address="")
    out = anonymize_html(html)
    assert "Also Known As" in out
    assert "SMITH" not in out
    assert "JOHNNY" not in out
    cell = _name_cell(out)
    assert cell.count(",") == 1


def test_anonymize_html_preserves_hyphenated_surname_shape():
    html = NAME_CELL_TEMPLATE.format(name="SMITH-JONES, MARY", address="")
    out = anonymize_html(html)
    surname = _name_cell(out).split(",")[0].strip()
    assert "-" in surname


def test_anonymize_html_preserves_no_comma_shape():
    html = NAME_CELL_TEMPLATE.format(name="MARY SMITH", address="")
    out = anonymize_html(html)
    cell = _name_cell(out)
    assert "," not in cell
    assert len(cell.split()) == 2


def test_anonymize_html_maps_repeated_name_to_same_synthetic_value_in_one_document():
    html = NAME_CELL_TEMPLATE.format(name="SMITH, JOHN", address="") + NAME_CELL_TEMPLATE.format(
        name="SMITH, JOHN", address=""
    ).replace('id="PIr01"', 'id="PIr02"').replace('id="PIr11"', 'id="PIr12"')
    out = anonymize_html(html)
    cells = re.findall(r'id="PIr1[12]">([^<]*)</th>', out)
    assert len(cells) == 2
    assert cells[0] == cells[1]


def test_anonymize_html_does_not_corrupt_a_replacement_that_contains_a_shorter_pending_finds_pool_word():
    """WR-02 regression: a synthetic replacement can itself contain a
    substring identical to a DIFFERENT, unrelated, shorter real value's
    `find` string queued elsewhere on the same page. Repeated whole-string
    `.replace()` re-scans its own already-mutated output on every call and
    cannot tell "the real occurrence I meant to redact" apart from "an
    occurrence my own earlier replacement just inserted" -- corrupting the
    longer replacement's own text. A single pass over the ORIGINAL text
    must not exhibit this: the longer party's fully-formed synthetic name
    must appear byte-identical to `fake_name_for`'s own output, and the
    shorter party's real value must still be independently redacted.

    Constructed deterministically: "MIDNAME6" is the one real middle-name
    seed (of this test's own choosing) whose `pools.pick(MIDDLE_NAMES, ...)`
    resolves to "ALDER" -- so party A's synthetic name ends in the literal
    text " ALDER". Party B's REAL name is the literal text "ALDER" (a
    single-token given-name-shaped value, per `_fake_primary_name`'s
    len(tokens)==1 branch) -- a different, unrelated real value that
    happens to share that exact substring with what party A's own
    replacement will insert.
    """
    name_a = "SMITH, JOHN MIDNAME6"
    name_b = "ALDER"
    expected_fake_a = fake_name_for(name_a)
    expected_fake_b = fake_name_for(name_b)
    assert expected_fake_a.endswith(" ALDER"), (
        "test setup assumption broken: MIDNAME6 must map to the MIDDLE_NAMES "
        "pool entry ALDER for this regression to exercise the bug"
    )
    assert expected_fake_b != "ALDER"

    html = NAME_CELL_TEMPLATE.format(name=name_a, address="") + NAME_CELL_TEMPLATE.format(
        name=name_b, address=""
    ).replace('id="PIr01"', 'id="PIr02"').replace('id="PIr11"', 'id="PIr12"')

    out = anonymize_html(html)
    cells = re.findall(r'id="PIr1[12]">([^<]*)</th>', out)
    assert len(cells) == 2

    # Party A's synthetic name must be exactly fake_name_for(name_a) --
    # NOT that string with its own trailing " ALDER" further mangled into
    # party B's synthetic replacement by a self-matching later pass.
    assert cells[0] == expected_fake_a
    # Party B's real value must still be independently redacted to its own
    # synthetic value, not left as a leftover fragment of party A's text.
    assert cells[1] == expected_fake_b
    assert "SMITH" not in out
    assert "MIDNAME6" not in out


def test_anonymize_html_deterministic_across_two_calls():
    html = NAME_CELL_TEMPLATE.format(name="SMITH, JOHN", address="")
    assert anonymize_html(html) == anonymize_html(html)


def test_anonymize_html_deterministic_across_processes():
    html = NAME_CELL_TEMPLATE.format(name="SMITH, JOHN", address="")
    out_here = anonymize_html(html)
    code = (
        "from src.anonymize.anonymizer import anonymize_html\n"
        f"print(anonymize_html({html!r}), end='')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=True,
    )
    assert result.stdout == out_here


def test_anonymize_html_leaves_whitespace_only_address_cell_byte_identical():
    html = NAME_CELL_TEMPLATE.format(name="SMITH, JOHN", address="\xa0")
    out = anonymize_html(html)
    assert "<td>\xa0</td>" in out


def test_anonymize_html_leaves_confidential_marker_byte_identical():
    html = NAME_CELL_TEMPLATE.format(name="SMITH, JOHN", address="** Confidential Address **")
    out = anonymize_html(html)
    assert "<td>** Confidential Address **</td>" in out


def test_anonymize_html_preserves_xa0_adjacent_to_replaced_name():
    html = NAME_CELL_TEMPLATE.format(name="\xa0SMITH, JOHN\xa0", address="")
    out = anonymize_html(html)
    assert "\xa0" in out
    assert "SMITH" not in out


def test_anonymize_html_changes_only_the_substituted_span():
    html = NAME_CELL_TEMPLATE.format(name="SMITH, JOHN", address="")
    out = anonymize_html(html)
    prefix, _, suffix = html.partition('id="PIr11">')
    out_prefix, _, out_suffix_and_rest = out.partition('id="PIr11">')
    assert prefix == out_prefix
    # Everything after the name cell's closing </th> is byte-identical too.
    real_after = suffix.split("</th>", 1)[1]
    out_after = out_suffix_and_rest.split("</th>", 1)[1]
    assert real_after == out_after
    diff = list(difflib.ndiff(html, out))
    assert any(not d.startswith("  ") for d in diff)


def test_anonymize_html_preserves_case_number_caseid_filing_date_type_status():
    html = (
        '<span id="CaseNumber">123456-P</span>'
        '<span id="CaseID">98765</span>'
        '<span id="FilingDate">01/02/2020</span>'
        '<span id="CaseType">Probate</span>'
        '<span id="CaseStatus">Open</span>'
    ) + NAME_CELL_TEMPLATE.format(name="SMITH, JOHN", address="")
    out = anonymize_html(html)
    assert "123456-P" in out
    assert "98765" in out
    assert "01/02/2020" in out
    assert "Probate" in out
    assert "Open" in out


def test_anonymize_html_replaces_dod_preserving_label_and_mmddyyyy_shape():
    html = (
        "<table><tr>"
        '<th class="ssTableHeader" id="PIr01">Decedent</th>'
        '<th class="ssTableHeader" id="PIr11">SMITH, JOHN</th>'
        "<td>Male DOD: 03/14/2019</td><td></td><td></td>"
        "</tr>"
        "<tr><td></td></tr>"
        "</table>"
    )
    out = anonymize_html(html)
    assert "DOD: " in out
    assert "03/14/2019" not in out
    m = re.search(r"DOD: (\d{2}/\d{2}/\d{4})", out)
    assert m is not None


def test_anonymize_html_never_reserializes_preserves_odd_attribute_formatting():
    # Single-quoted attributes and irregular inter-attribute spacing: bs4's str(soup)/
    # .decode() would normalize both. Their survival proves substitution happened on
    # the original string, not a re-serialized copy (D-22).
    html = (
        "<table><tr>"
        "<th class='ssTableHeader'   id='PIr01'>Decedent</th>"
        "<th class='ssTableHeader' id='PIr11'>SMITH, JOHN</th>"
        "</tr></table>"
    )
    out = anonymize_html(html)
    assert "class='ssTableHeader'   id='PIr01'" in out
    assert "SMITH" not in out


def test_fake_name_for_empty_returns_empty_string():
    assert fake_name_for("") == ""
    assert fake_name_for("   ") == ""


def test_fake_name_for_deterministic():
    assert fake_name_for("SMITH, JOHN") == fake_name_for("SMITH, JOHN")


def test_fake_name_for_bounds_many_middle_tokens_no_comma_form():
    """D-16: a many-middle-token real name (the shape an "Also Known As" chain
    with several aliases produces) yields surname + given + at most one middle,
    de-duped -- never a 20-token chain."""
    real = "KIERAN ALDER JUNIPER DASHIELL BEAUMONT BEAUMONT CASPIAN FAIRFAX SMITH"
    fake = fake_name_for(real)
    tokens = fake.split()
    assert len(tokens) <= 3
    assert len(tokens) == len(set(tokens))


def test_fake_name_for_bounds_many_middle_tokens_comma_form():
    real = "SMITH, KIERAN ALDER JUNIPER DASHIELL BEAUMONT BEAUMONT CASPIAN FAIRFAX"
    fake = fake_name_for(real)
    surname_part, _, given_part = fake.partition(",")
    given_tokens = given_part.split()
    assert len(given_tokens) <= 2
    assert len(given_tokens) == len(set(given_tokens))
    assert surname_part.strip()


def test_fake_name_for_bounded_output_still_deterministic():
    real = "SMITH, KIERAN ALDER JUNIPER DASHIELL BEAUMONT BEAUMONT CASPIAN FAIRFAX"
    assert fake_name_for(real) == fake_name_for(real)


def test_shape_preservation():
    """Pinned by RESEARCH.md's validation map for FIX-01/02: LAST,FIRST reversal,
    Also Known As suffixes, and hyphenated surnames all survive anonymization."""
    reversed_html = anonymize_html(NAME_CELL_TEMPLATE.format(name="SMITH, JOHN", address=""))
    assert _name_cell(reversed_html).count(",") == 1

    aka_html = anonymize_html(
        NAME_CELL_TEMPLATE.format(name="SMITH, JOHN Also Known As JOHNNY SMITH", address="")
    )
    assert "Also Known As" in aka_html
    assert "SMITH" not in aka_html
    assert "JOHNNY" not in aka_html

    hyphen_html = anonymize_html(NAME_CELL_TEMPLATE.format(name="SMITH-JONES, MARY", address=""))
    surname = _name_cell(hyphen_html).split(",")[0].strip()
    assert "-" in surname

    no_comma_html = anonymize_html(NAME_CELL_TEMPLATE.format(name="MARY SMITH", address=""))
    assert "," not in _name_cell(no_comma_html)


# --- WR-03: address-row structural assumption, positively verified -----------------


def test_address_row_structural_assumption_holds_across_every_committed_fixture():
    """WR-03 (12-REVIEW.md): `_queue_address` (this module) and
    `ci_scan.py::_scan_addresses` both assume a party's address lives
    entirely in the FIRST non-empty `<td>` of the single `<tr>` immediately
    following its `PIr0` role-header row. The review flagged this as an
    unverified structural assumption shared by both layers -- if it is ever
    wrong for some page shape, both layers fail together silently rather
    than the scanner catching what the anonymizer missed.

    This positively verifies the assumption against every currently
    committed HTML fixture (real captures under tests/fixtures/happy_path/,
    plus every synthetic/scenario fixture) rather than relying on the
    implicit "the scan just happens to pass" coverage of
    `test_scan_path_over_committed_fixture_tree_yields_no_findings` -- this
    test proves the STRUCTURAL assumption explicitly, so a newly captured
    page shape that breaks it fails HERE with a clear message, not as an
    unrelated PII-scan false-negative days or months later.

    If this test ever fails: do not weaken it. Per WR-03's own Fix
    guidance, extend both `_queue_address` and
    `ci_scan.py::_scan_addresses` to walk every sibling row until a
    non-address-shaped row is reached, and every cell in each such row,
    rather than stopping at the first hit.
    """
    from bs4 import BeautifulSoup

    fixtures = sorted((REPO_ROOT / "tests" / "fixtures").rglob("*.html"))
    assert fixtures, "expected at least one committed HTML fixture to check"

    violations = []
    for fixture_path in fixtures:
        soup = BeautifulSoup(fixture_path.read_text(encoding="utf-8"), "lxml")
        for role_header in soup.select("th.ssTableHeader[id^='PIr0']"):
            parent_row = role_header.find_parent("tr")
            if parent_row is None:
                continue
            next_row = parent_row.find_next_sibling("tr")
            if next_row is None:
                continue
            non_empty_cells = [
                cell for cell in next_row.find_all("td") if cell.get_text().strip()
            ]
            if len(non_empty_cells) > 1:
                violations.append(
                    f"{fixture_path.relative_to(REPO_ROOT)}#{role_header.get('id')}: "
                    f"{len(non_empty_cells)} non-empty cells in the address row"
                )

    assert violations == [], (
        "the single-row/first-non-empty-cell address assumption no longer holds "
        "for: " + "; ".join(violations)
    )
