"""Real-fixture parity: the shared parser over captured portal HTML (ROADMAP Phase 1
Success Criteria 3 & 4).

Plan 04's synthetic fixtures (`tests/fixtures/synthetic/`) are hand-authored from
documented structure -- they make the parser buildable and testable offline, before
any live capture exists, but real portal HTML is the only thing that proves the
selectors match what the portal actually sends. `spike_detail.py` did this with
`print()` on 5/5 pages ("selectors intact on 5/5 pages"); this module does it with
assertions, permanently, over the whole pinned real-fixture set
(`tests/fixtures/happy_path/detail_*.html`). Both this module and `test_parser.py`
assert the same invariants against different corpora -- a divergence between them
would itself be informative (the synthetic fixtures would be lying about what the
real portal does).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.sources.odyssey import metrics
from src.sources.odyssey.errors import ParserDriftError
from src.sources.odyssey.parser import parse_case_detail
from src.validation.completeness import ValidatedCase
from tests.conftest import HAPPY_PATH_DIR, load_scenario

DETAIL_FIXTURES = sorted(HAPPY_PATH_DIR.glob("detail_*.html"))


def _case_id_from_filename(path: Path) -> str:
    return path.stem.split("_", 1)[-1]


@pytest.fixture(scope="module")
def parsed_corpus() -> list[tuple[Path, ValidatedCase]]:
    """Parse every real captured detail fixture exactly once, resetting the shared
    `metrics` registry first so `fallback_hits`/`parse_failures` reflect only this
    corpus, not whatever ran before it in the same test session.
    """
    metrics.reset()
    results = []
    for path in DETAIL_FIXTURES:
        html = path.read_text(encoding="utf-8")
        case_info = {"case_id": _case_id_from_filename(path)}
        case = parse_case_detail(html, case_info)
        results.append((path, case))
    return results


def test_at_least_one_real_fixture_exists():
    """A guard against a silently-empty parametrization: if the fixture set is ever
    accidentally emptied, every `any(...)` assertion below would vacuously pass.
    """
    assert DETAIL_FIXTURES, "no real detail fixtures found under tests/fixtures/happy_path/"


@pytest.mark.parametrize("path", DETAIL_FIXTURES, ids=lambda p: p.name)
def test_every_captured_fixture_parses_without_raising(path: Path):
    html = path.read_text(encoding="utf-8")
    case_info = {"case_id": _case_id_from_filename(path)}
    case = parse_case_detail(html, case_info)
    assert isinstance(case, ValidatedCase)


@pytest.mark.parametrize("path", DETAIL_FIXTURES, ids=lambda p: p.name)
def test_every_captured_fixture_has_the_spike_proven_selectors(path: Path):
    """The spike's own selector check (`spike_detail.py:79-92`, "selectors intact
    on 5/5 pages"), now a permanent assertion over the whole pinned set.
    """
    from bs4 import BeautifulSoup

    html = path.read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "lxml")
    assert soup.select("th.ssTableHeader[id^='PIr0']"), f"{path.name}: no PIr0 role header"
    assert soup.select("th.ssTableHeaderLabel"), f"{path.name}: no ssTableHeaderLabel"


def test_any_captured_fixture_yields_three_or_more_parties(parsed_corpus):
    assert any(len(case.parties) >= 3 for _, case in parsed_corpus), (
        "no captured fixture has 3+ parties -- ROADMAP Success Criterion 3 needs "
        "real-data coverage for this shape"
    )
    for _, case in parsed_corpus:
        for party in case.parties:
            assert party.role, f"case {case.case_id}: party with empty role string"


def test_any_captured_fixture_yields_a_confidential_party(parsed_corpus):
    assert any(
        party.is_confidential and party.address == "** Confidential Address **"
        for _, case in parsed_corpus
        for party in case.parties
    ), "no captured fixture has a confidential-address party"


def test_any_captured_fixture_yields_a_genuinely_absent_address(parsed_corpus):
    assert any(
        party.address is None and not party.is_confidential
        for _, case in parsed_corpus
        for party in case.parties
    ), "no captured fixture has a genuinely-absent (not confidential) address"


def test_any_captured_fixture_yields_a_parsed_dod(parsed_corpus):
    assert any(
        party.dod for _, case in parsed_corpus for party in case.parties
    ), "no captured fixture has a parsed DOD"


def test_zero_fallback_hits_across_the_pinned_corpus(parsed_corpus):
    """D-18 keeps the loud fallback because it recovers real cases the primary
    parser genuinely cannot -- but a fallback hit on the *pinned, known-good*
    fixture set means the primary parser is already drifting against real pages.
    That is a failure to catch here, not a tolerance: this pinned set is exactly
    what should never need the fallback.
    """
    del parsed_corpus  # corpus already parsed by the fixture; assert the counters
    assert metrics.snapshot()["fallback_hits"] == 0
    assert metrics.snapshot()["parse_failures"] == 0


def test_captured_parser_drift_scenario_raises_parser_drift_error():
    """The real-data drift case (derived from a real captured, anonymized detail
    fixture -- `tests/fixtures/scenarios/parser_drift_detail.html`) must raise the
    same error the synthetic drift fixture does (`test_parser.py`'s
    `test_drifted_page_raises_parser_drift_error`) -- proof the two agree.
    """
    scenario = load_scenario("parser-drift")
    case_info = {"case_id": "0000000"}
    with pytest.raises(ParserDriftError):
        parse_case_detail(scenario["html"], case_info)


def test_parsing_every_fixture_twice_yields_identical_party_ordering():
    for path in DETAIL_FIXTURES:
        html = path.read_text(encoding="utf-8")
        case_info = {"case_id": _case_id_from_filename(path)}
        first = parse_case_detail(html, case_info)
        second = parse_case_detail(html, case_info)
        assert [p.role for p in first.parties] == [p.role for p in second.parties], path.name
        assert [p.name for p in first.parties] == [p.name for p in second.parties], path.name
