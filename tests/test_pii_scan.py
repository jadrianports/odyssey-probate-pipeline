"""Two-corpus tests for src/anonymize/ci_scan.py (FIX-03), implementing RESEARCH.md
Pitfall 3 explicitly: a scan validated only against real data risks silently accepting
synthetic values that happen to share its pattern shapes. Every "real-shaped" value used
here is hand-authored and fictional -- realistic *shape*, never real *data*.
"""

from __future__ import annotations

from pathlib import Path

from src.anonymize import pools
from src.anonymize.anonymizer import anonymize_html
from src.anonymize.ci_scan import Finding, scan_path, scan_text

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


def test_scan_path_walks_html_files_and_is_deterministic(tmp_path: Path):
    (tmp_path / "a.html").write_text(REAL_SHAPED_CORPUS, encoding="utf-8")
    (tmp_path / "b.html").write_text(_synthetic_corpus(), encoding="utf-8")
    first = scan_path(tmp_path)
    second = scan_path(tmp_path)
    assert first == second
    assert any(f.file.endswith("a.html") for f in first)
    assert not any(f.file.endswith("b.html") for f in first)


def test_scan_path_empty_fixture_tree_yields_no_findings():
    fixtures_dir = Path(__file__).parent / "fixtures"
    findings = scan_path(fixtures_dir)
    assert findings == []


def test_finding_is_a_frozen_dataclass_without_a_value_field():
    finding = Finding(file="x.html", line=1, pattern="phone", span=(0, 5))
    assert finding.file == "x.html"
    assert finding.line == 1
    assert finding.pattern == "phone"
    assert finding.span == (0, 5)
    assert not hasattr(finding, "value")
