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
_ALLOWED_CSV_PREFIXES = ("tests/fixtures/", "node_modules/", ".venv/", ".git/")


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
    negations, e.g. !.env.example for secrets) must be scoped under
    tests/fixtures/, so no rule un-ignores a CSV anywhere a live export could
    plausibly be written. A CSV negation rule anywhere broader would silently
    reopen exactly the hole *.csv/exports/ exist to close."""
    lines = _gitignore_lines()
    csv_negation_lines = [
        line for line in lines if line.startswith("!") and "csv" in line.lower()
    ]
    assert csv_negation_lines, (
        "expected at least one CSV negation rule (the tests/fixtures/**/*.csv "
        "carve-out for committed golden fixtures)"
    )
    for line in csv_negation_lines:
        assert line.startswith("!tests/fixtures/"), (
            f"negation rule {line!r} is not scoped under tests/fixtures/ -- it "
            "could un-ignore a live CRM CSV export sitting anywhere else in the tree"
        )


def test_repo_tree_contains_no_tracked_csv_outside_fixtures():
    """The assertion that would actually catch a leaked live export sitting
    in the working tree, not just a gap in the ignore rules: walk the
    repository for every .csv file and confirm none exists outside the
    allowed prefixes (committed golden fixtures, vendored/tooling
    directories that are never part of the tracked tree)."""
    leaked: list[str] = []
    for path in REPO_ROOT.rglob("*.csv"):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if any(rel.startswith(prefix) for prefix in _ALLOWED_CSV_PREFIXES):
            continue
        leaked.append(rel)
    assert leaked == [], (
        f"found .csv file(s) outside tests/fixtures/ -- possible leaked live "
        f"export: {leaked}"
    )
