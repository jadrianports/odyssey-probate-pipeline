"""D-23's `.gitignore` coverage gate for the CRM leads CSV export path.

D-23 requires the CRM CSV output path to be confirmed gitignored BEFORE the
live run, not after. A one-time eyeball is exactly what gets skipped under
time pressure with a VPN window open, so it is a permanent test instead --
every commit re-confirms the guarantee rather than relying on a memory of
having once checked it.

Infra-free static gate over `.gitignore` and the working tree: no
subprocess, no pytest marker, no network -- mirrors
`tests/test_env_example_matches_compose.py`'s plain-assert style over a
non-Python file.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
GITIGNORE_PATH = REPO_ROOT / ".gitignore"

# Directories a repo legitimately carries .csv files under (committed golden
# fixtures) or that are never part of the tracked tree in the first place.
# A tracked .csv found anywhere else is exactly the leak this gate exists to
# catch -- most importantly the CRM CSV a live run's `GET /cases.csv`
# produces (src/api/cases.py:176-213, default filename "cases.csv").
#
# `benchmarks/` is deliberately NOT a bare prefix here (D-11): only a .csv
# under it whose own filename declares it anonymized is allowed -- see
# `_is_allowed_tracked_csv` below, the single suffix-aware predicate both
# the working-tree walk and this file's own negation-tightening tests
# consult, so a raw export accidentally committed under `benchmarks/` is
# still flagged as a possible leak.
_ALLOWED_CSV_PREFIXES = ("tests/fixtures/", "node_modules/", ".venv/", ".git/")
_BENCHMARKS_PREFIX = "benchmarks/"
_ANONYMIZED_CSV_SUFFIX = "-anonymized.csv"

# The one form of a `benchmarks/`-scoped CSV negation line D-11 sanctions.
# A bare `!benchmarks/*.csv` (directory-wide) is explicitly rejected --
# it would make ANY CSV committable by default, the opposite of why the
# blanket `*.csv` ignore exists.
_SUFFIX_SCOPED_BENCHMARKS_NEGATION = "!benchmarks/*-anonymized.csv"


def _is_allowed_tracked_csv(rel_path: str) -> bool:
    """The single suffix-aware predicate `test_repo_tree_contains_no_tracked_csv_outside_fixtures`
    consults for every tracked `.csv` found in the working tree.

    A `.csv` under one of the unconditional prefixes is always allowed
    (committed golden fixtures, vendored/tooling directories never part of
    the tracked tree). A `.csv` under `benchmarks/` is allowed ONLY when
    its own filename ends with `-anonymized.csv` -- anything else there
    (a raw, non-anonymized export dropped in under time pressure) is
    still reported as a possible leak. This puts D-11's fail-safe default
    inside the test itself, not only in `.gitignore`'s pattern.
    """
    if any(rel_path.startswith(prefix) for prefix in _ALLOWED_CSV_PREFIXES):
        return True
    if rel_path.startswith(_BENCHMARKS_PREFIX):
        return rel_path.endswith(_ANONYMIZED_CSV_SUFFIX)
    return False


def _is_permitted_csv_negation_line(line: str) -> bool:
    """The predicate `test_only_fixture_csvs_are_unignored` walks every
    `.gitignore` CSV-negation line through. Factored out so a hypothetical
    negation string (e.g. a directory-wide `!benchmarks/*.csv`) can be
    tested directly against the predicate without ever editing the real
    `.gitignore` file to try it.
    """
    return line.startswith("!tests/fixtures/") or line == _SUFFIX_SCOPED_BENCHMARKS_NEGATION


def _gitignore_lines() -> list[str]:
    """Parse `.gitignore` into non-empty, non-comment lines, preserving order."""
    lines: list[str] = []
    for raw_line in GITIGNORE_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(line)
    return lines


def test_gitignore_covers_csv_outputs():
    """The literal *.csv ignore rule must exist -- this is the rule that
    covers a live `GET /cases.csv` download landing anywhere in the tree."""
    lines = _gitignore_lines()
    assert "*.csv" in lines, ".gitignore must contain a literal '*.csv' ignore rule"


def test_gitignore_covers_exports_directory():
    """The exports/ directory rule must exist -- a plausible landing spot for
    a CLI-driven export that a reviewer might create by convention."""
    lines = _gitignore_lines()
    assert "exports/" in lines, ".gitignore must contain an 'exports/' ignore rule"


def test_only_fixture_csvs_are_unignored():
    """Every negation line that un-ignores a .csv (not .gitignore's unrelated
    negations, e.g. !.env.example for secrets) must either be scoped under
    tests/fixtures/, OR be exactly the one suffix-scoped benchmarks/
    exception D-11 sanctions (!benchmarks/*-anonymized.csv) -- so no rule
    un-ignores a CSV anywhere a live export could plausibly be written
    under any name. A CSV negation rule broader than either of these two
    permitted forms (e.g. a bare '!benchmarks/*.csv') would silently
    reopen exactly the hole *.csv/exports/ exist to close, and D-11
    explicitly rejects that directory-wide form."""
    lines = _gitignore_lines()
    csv_negation_lines = [
        line for line in lines if line.startswith("!") and "csv" in line.lower()
    ]
    assert csv_negation_lines, (
        "expected at least one CSV negation rule (the tests/fixtures/**/*.csv "
        "carve-out for committed golden fixtures)"
    )
    for line in csv_negation_lines:
        assert _is_permitted_csv_negation_line(line), (
            f"negation rule {line!r} is not scoped under tests/fixtures/ and is not "
            f"the exact suffix-scoped benchmarks exception {_SUFFIX_SCOPED_BENCHMARKS_NEGATION!r} "
            "-- it could un-ignore a live CRM CSV export (or a raw, non-anonymized "
            "export under benchmarks/) sitting anywhere else in the tree"
        )


def test_hypothetical_directory_wide_benchmarks_negation_is_rejected():
    """D-11 explicitly rejects a directory-wide '!benchmarks/*.csv' rule --
    proven directly against the predicate `test_only_fixture_csvs_are_unignored`
    consults, never by editing the real .gitignore to try the bad pattern
    (which would itself be the mistake this gate exists to prevent)."""
    assert not _is_permitted_csv_negation_line("!benchmarks/*.csv")
    # The one form D-11 actually sanctions still passes the same predicate.
    assert _is_permitted_csv_negation_line(_SUFFIX_SCOPED_BENCHMARKS_NEGATION)


def test_repo_tree_contains_no_tracked_csv_outside_fixtures():
    """The assertion that would actually catch a leaked live export sitting
    in the working tree, not just a gap in the ignore rules: walk the
    repository for every .csv file and confirm none exists outside the
    allowed, suffix-aware locations (committed golden fixtures,
    vendored/tooling directories that are never part of the tracked tree,
    and a benchmarks/*-anonymized.csv artifact -- but NOT any other CSV
    under benchmarks/, per D-11's fail-safe default)."""
    leaked: list[str] = []
    for path in REPO_ROOT.rglob("*.csv"):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if _is_allowed_tracked_csv(rel):
            continue
        leaked.append(rel)
    assert leaked == [], (
        f"found .csv file(s) outside the allowed locations -- possible leaked live "
        f"export: {leaked}"
    )


def test_non_anonymized_csv_under_benchmarks_directory_still_flagged(tmp_path):
    """Proves the suffix-aware tightening actually holds: a non-anonymized
    .csv written into a directory standing in for benchmarks/ is rejected
    by the predicate the working-tree walk consults, while the one
    permitted shape (a *-anonymized.csv filename) is accepted. Written
    into `tmp_path`, never into the real benchmarks/ directory -- this
    test proves the predicate, not the working tree."""
    raw_export_rel = "benchmarks/20260804T000000Z-raw.csv"
    anonymized_rel = "benchmarks/20260804T000000Z-anonymized.csv"
    assert not _is_allowed_tracked_csv(raw_export_rel), (
        "a non-anonymized CSV under benchmarks/ must still be flagged as a "
        "possible leaked live export -- D-11's fail-safe default"
    )
    assert _is_allowed_tracked_csv(anonymized_rel), (
        "a *-anonymized.csv filename under benchmarks/ is the one shape D-11 sanctions"
    )
    # tmp_path is unused for the assertion itself (the predicate is pure and
    # path-string-only) but exercised here to prove no filesystem write is
    # required to observe the rejection -- a raw file dropped in benchmarks/
    # would be caught by test_repo_tree_contains_no_tracked_csv_outside_fixtures
    # the moment it is actually written there.
    scratch_csv = tmp_path / "20260804T000000Z-raw.csv"
    scratch_csv.write_text("Case Number\n", encoding="utf-8")
    assert scratch_csv.exists()
