"""CNRY-04's selector-contract lock (D-17...D-20).

Deliberately network-free and service-free -- nothing here needs Postgres,
Redis, or odyssey.mctx.org, so this file runs deterministically on
GitHub-hosted runners inside the existing `backend-tests` job with no marker
and no new CI job (D-20).

This file deliberately does NOT repeat `tests/test_real_fixture_parity.py`'s
per-fixture parity assertions -- most of CNRY-04's literal wording is
already green there (D-17). What is genuinely uncovered, and what this file
adds:

- that `src/validation/completeness.py` and `src/sources/odyssey/parser.py`
  resolve their load-bearing anchors from `src/sources/odyssey/contract.py`
  by object identity / live behavior, not a re-typed literal (D-18);
- the search-form field contract (D-05), which nothing else exercises;
- that `parser_drift_detail.html` still fails the same rule the live canary
  will apply (D-19); and
- that the anonymize modules' independent selector copies stay independent
  (D-18's exclusion, kept honest as a standing gate).

**Fixture-corpus note (discovered while writing this file, not assumed from
the plan wording):** `tests/fixtures/happy_path/nodeselect_*.html` is the
search FORM page (the response to the NodeID POST, carrying `SearchBy`,
`SortBy`, etc.) -- `tests/fixtures/happy_path/search_*.html` is the search
RESULTS page (the response to the search POST itself) and carries none of
the search-form field names at all, by inspection of every committed
`search_*.html` fixture and its `.json` sidecar's `semantic_key`. The
search-form field assertion below (`test_search_form_fields_present_and_right_kind_in_every_search_fixture`)
is therefore scoped to `nodeselect_*.html` only, which is the only fixture
that is actually a search form. Asserting the same rule against
`search_*.html` would fail against real, correctly-captured data -- it is
not the load-bearing gap CNRY-02/D-05 describes.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

import src.validation.completeness as completeness
from src.sources.odyssey import contract, parser
from src.sources.odyssey.errors import ParserDriftError
from tests.conftest import HAPPY_PATH_DIR, SCENARIOS_DIR

DETAIL_FIXTURES = sorted(HAPPY_PATH_DIR.glob("detail_*.html"))
NODESELECT_FIXTURES = sorted(HAPPY_PATH_DIR.glob("nodeselect_*.html"))

_DRIFT_FIXTURE_HTML = (SCENARIOS_DIR / "parser_drift_detail.html").read_text(encoding="utf-8")
_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_parsing_path_resolves_contract_selectors_by_identity(monkeypatch):
    """`completeness.py` and `parser.py` are the contract's only two runtime
    consumers (D-18). `completeness.py` is checked by object identity;
    `parser.py` is checked by behavior, since it stores no module-level
    selector constant of its own to compare against.
    """
    assert completeness._ROLE_ANCHOR_SELECTOR is contract.ROLE_ANCHOR_SELECTOR
    assert completeness._LABEL_ANCHOR_SELECTOR is contract.LABEL_ANCHOR_SELECTOR

    assert DETAIL_FIXTURES, "no real detail fixtures found under tests/fixtures/happy_path/"
    html = DETAIL_FIXTURES[0].read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "lxml")
    parties_before = parser._extract_parties(soup)
    assert parties_before, "expected at least one party via the primary (contract-driven) pass"

    # Monkeypatch the parser module's own imported name for the contract
    # module's attribute -- restored automatically at test end, leaking
    # nothing into other tests.
    monkeypatch.setattr(parser.contract, "ROLE_ANCHOR_SELECTOR", "th.this-selector-matches-nothing")
    parties_after = parser._extract_parties(soup)
    assert parties_after == [], "primary pass should yield no parties once the contract anchor is broken"


def test_every_happy_path_detail_fixture_matches_both_anchors():
    assert DETAIL_FIXTURES, "no real detail fixtures found under tests/fixtures/happy_path/"
    for path in DETAIL_FIXTURES:
        html = path.read_text(encoding="utf-8")
        soup = BeautifulSoup(html, "lxml")
        assert soup.select(contract.ROLE_ANCHOR_SELECTOR), f"{path.name}: no role anchor match"
        assert soup.select(contract.LABEL_ANCHOR_SELECTOR), f"{path.name}: no label anchor match"


def test_drift_fixture_fails_role_anchor():
    soup = BeautifulSoup(_DRIFT_FIXTURE_HTML, "lxml")
    assert soup.select(contract.ROLE_ANCHOR_SELECTOR) == [], (
        "parser_drift_detail.html should no longer match the role anchor"
    )
    with pytest.raises(ParserDriftError):
        completeness.validate(_DRIFT_FIXTURE_HTML, {"case_id": "0000000"})


def test_search_form_fields_present_and_right_kind_in_every_search_fixture():
    """D-05's offline assertion, scoped to `nodeselect_*.html` -- see this
    module's docstring for why `search_*.html` is deliberately excluded.
    """
    assert NODESELECT_FIXTURES, "no nodeselect fixtures found under tests/fixtures/happy_path/"
    for path in NODESELECT_FIXTURES:
        html = path.read_text(encoding="utf-8")
        soup = BeautifulSoup(html, "lxml")
        statuses = contract.check_search_form_fields(soup)
        for name, status in statuses.items():
            assert status == "ok", f"{path.name}: field {name!r} reported {status!r}"


def test_sort_by_must_be_a_select_not_an_input():
    assert NODESELECT_FIXTURES, "no nodeselect fixtures found under tests/fixtures/happy_path/"
    html = NODESELECT_FIXTURES[0].read_text(encoding="utf-8")
    mutated_html, count = re.subn(
        r'<select name="SortBy".*?</select>',
        '<input type="text" name="SortBy" value="fileddate">',
        html,
        count=1,
        flags=re.DOTALL,
    )
    assert count == 1, "expected to find exactly one SortBy <select> to mutate"

    soup = BeautifulSoup(mutated_html, "lxml")
    statuses = contract.check_search_form_fields(soup)
    assert statuses["SortBy"] == "wrong-kind"
    for name, status in statuses.items():
        if name != "SortBy":
            assert status == "ok", f"unexpected status for {name!r}: {status!r}"


def test_absent_required_field_is_reported_absent():
    assert NODESELECT_FIXTURES, "no nodeselect fixtures found under tests/fixtures/happy_path/"
    html = NODESELECT_FIXTURES[0].read_text(encoding="utf-8")
    mutated_html, count = re.subn(
        r'<input[^>]*name="__EVENTVALIDATION"[^>]*/?>',
        "",
        html,
        count=1,
    )
    assert count == 1, "expected to find exactly one __EVENTVALIDATION input to remove"

    soup = BeautifulSoup(mutated_html, "lxml")
    statuses = contract.check_search_form_fields(soup)
    assert statuses["__EVENTVALIDATION"] == "absent"
    for name, status in statuses.items():
        if name != "__EVENTVALIDATION":
            assert status == "ok", f"unexpected status for {name!r}: {status!r}"


def test_anonymize_modules_do_not_import_the_contract():
    """D-18's exclusion, kept honest as a standing gate rather than a
    comment: assert on the import statement text, not on selector strings,
    so a future unrelated edit to either file cannot trip this by accident.
    """
    for relative_path in ("src/anonymize/anonymizer.py", "src/anonymize/ci_scan.py"):
        text = (_REPO_ROOT / relative_path).read_text(encoding="utf-8")
        assert "sources.odyssey.contract" not in text and "sources.odyssey import contract" not in text, (
            f"{relative_path} must not import the selector contract module (D-18)"
        )
