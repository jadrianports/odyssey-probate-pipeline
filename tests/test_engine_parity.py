"""Engine parity -- the one-parser seam enforced by an import-graph assertion (TRAN-09).

Asserting `parse(html) == parse(html)` would be a tautology dressed as a
test: of course the same parser applied to the same string produces the same
result -- that tells you nothing about whether the *engines* could ever
diverge. The meaningful assertion, per D-24, is that `parser.py`'s import
graph makes divergence structurally impossible: neither
`HttpxOdysseySource` nor `PlaywrightOdysseySource` is ever imported by the
shared parser, and neither engine imports the parser either. If that graph
ever gets an edge, two parsers become reachable and they can drift -- and a
parser difference would then silently masquerade as an engine difference in
the benchmark table, which is exactly what D-24 exists to prevent.

**Layer 1 (below) is structural, offline, and always runs** -- an
`ast`-based import-graph check plus an `inspect.signature` comparison of the
two engines' public surface, proven itself by a test that injects a
violation and confirms the checker fires.

**Layer 2 is live**, marked `@pytest.mark.live`: fetch the same pinned
CaseID with both engines against the real portal, feed both HTML strings to
the shared parser, and assert the resulting `ValidatedCase` objects agree on
party count, roles, names, addresses, and DOD. This is the test that would
actually catch a real divergence -- e.g. Playwright's `page.content()`
returning post-JavaScript DOM that differs from the server's raw response.
PROJECT.md's reverse-engineering found the portal is fully server-rendered
and its JS only populates hidden form fields before submit, so the two
should agree; asserting it is how you find out you were right.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from src.sources.odyssey.httpx_source import HttpxOdysseySource
from src.sources.odyssey.playwright_source import PlaywrightOdysseySource
from src.sources.odyssey.protocol import OdysseySource

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PARSER_PATH = _REPO_ROOT / "src" / "sources" / "odyssey" / "parser.py"
_HTTPX_ENGINE_PATH = _REPO_ROOT / "src" / "sources" / "odyssey" / "httpx_source.py"
_PLAYWRIGHT_ENGINE_PATH = _REPO_ROOT / "src" / "sources" / "odyssey" / "playwright_source.py"


def _imported_module_names(path: Path) -> set[str]:
    """Return every module name reachable from `path`'s `import`/`from ... import` statements."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.add(node.module.split(".")[-1])
            # Catches `from src.sources.odyssey import parser` -- here "parser"
            # is one of the imported *names*, not `node.module` itself.
            names.update(alias.name for alias in node.names)
    return names


# -- Layer 1: structural, offline, always runs -------------------------------


def test_parser_imports_neither_engine_module():
    imported = _imported_module_names(_PARSER_PATH)
    forbidden = {"httpx_source", "playwright_source", "httpx", "playwright"}
    offending = forbidden & imported
    assert offending == set(), (
        f"parser.py imports engine module(s) {offending} -- this breaks D-24's "
        "one-parser seam; parsing must stay unreachable from either engine's own import."
    )


@pytest.mark.parametrize("engine_path", [_HTTPX_ENGINE_PATH, _PLAYWRIGHT_ENGINE_PATH])
def test_engine_imports_neither_parser_nor_completeness(engine_path):
    imported = _imported_module_names(engine_path)
    forbidden = {"parser", "completeness"}
    offending = forbidden & imported
    assert offending == set(), (
        f"{engine_path.name} imports {offending} -- an engine must return raw HTML "
        "only (D-24); if this ever passes, the benchmark stops measuring transport."
    )


def test_import_graph_checker_detects_an_injected_violation(tmp_path):
    """Prove the checker above has teeth by injecting a fake `import parser` line.

    This is the assertion that matters more than a green run of the two
    tests above: it proves `_imported_module_names` would actually catch the
    violation it exists to prevent, rather than merely never having been
    exercised against a bad file.
    """
    poisoned = tmp_path / "poisoned_engine.py"
    poisoned.write_text(
        "from src.sources.odyssey import parser\n\n\nclass PoisonedSource:\n    pass\n",
        encoding="utf-8",
    )
    imported = _imported_module_names(poisoned)
    assert "parser" in imported


def test_both_engines_satisfy_odyssey_source_protocol():
    # __new__ (not the real constructor) so this stays network-free and
    # browser-free -- Protocol conformance is structural (method names), not
    # dependent on instance state.
    httpx_instance = HttpxOdysseySource.__new__(HttpxOdysseySource)
    playwright_instance = PlaywrightOdysseySource.__new__(PlaywrightOdysseySource)
    assert isinstance(httpx_instance, OdysseySource)
    assert isinstance(playwright_instance, OdysseySource)


@pytest.mark.parametrize("method_name", ["fetch_search", "fetch_next_page", "fetch_detail"])
def test_engine_fetch_signatures_match(method_name):
    httpx_params = list(inspect.signature(getattr(HttpxOdysseySource, method_name)).parameters)
    playwright_params = list(
        inspect.signature(getattr(PlaywrightOdysseySource, method_name)).parameters
    )
    assert httpx_params == playwright_params, (
        f"{method_name}'s parameter names diverge between engines -- both must "
        "expose the identical OdysseySource surface (D-24)."
    )


# -- Layer 2: live, both engines against the real portal ----------------------


@pytest.mark.live
def test_both_engines_parse_the_same_caseid_to_equal_validated_cases():
    """Fetch one pinned CaseID with both engines; their parsed output must agree.

    Uses `tests/fixtures/benchmark_caseids.json` (Plan 06/07) so this test and
    the benchmark exercise the same page (D-04). Requires VPN + chromium.
    """
    from src.bench.caseids import load_benchmark_caseids
    from src.sources.odyssey.factory import build_source
    from src.sources.odyssey.parser import parse_case_detail

    case_id = load_benchmark_caseids()[0]

    httpx_source = build_source("httpx")
    playwright_source = build_source("playwright")
    try:
        httpx_html = httpx_source.fetch_detail(case_id)
        playwright_html = playwright_source.fetch_detail(case_id)
    finally:
        playwright_source.close()

    httpx_case = parse_case_detail(httpx_html, {"case_id": case_id})
    playwright_case = parse_case_detail(playwright_html, {"case_id": case_id})

    diffs: list[str] = []
    if len(httpx_case.parties) != len(playwright_case.parties):
        diffs.append(
            f"party count: httpx={len(httpx_case.parties)} "
            f"playwright={len(playwright_case.parties)}"
        )

    def _field(parties, attr):
        return [getattr(party, attr) for party in parties]

    for attr in ("role", "name", "address", "dod"):
        httpx_values = _field(httpx_case.parties, attr)
        playwright_values = _field(playwright_case.parties, attr)
        if httpx_values != playwright_values:
            diffs.append(f"{attr}: httpx={httpx_values} playwright={playwright_values}")

    assert diffs == [], "engine divergence on field(s): " + "; ".join(diffs)
