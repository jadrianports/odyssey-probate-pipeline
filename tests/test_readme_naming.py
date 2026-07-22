"""Naming and first-screen-ordering gate for the repository-root README
(OPS-10, D-03/D-07/D-34).

Two independent, mechanically-checkable criteria pinned here:

1. **Naming (D-07).** The working-directory name this repository is
   currently developed under must appear nowhere in the README -- the user
   explicitly rejected it mid-discussion ("pls dont name the repo
   repo-scrape-assessment"). The intended project name must appear at least
   once. Read both literals from module-level constants so the assertion is
   unambiguous, not inferred from prose.
2. **First-screen ordering (D-34).** Badge, then the benchmark table, then
   the quickstart -- asserted by comparing string positions, not exact
   wording, so the test constrains order without freezing prose.

Also asserts D-03's "one README, no docs/ directory" structural rule,
scoped to the repository root only.

Infra-free static gate (plain `Path.read_text` + `assert`), no
`requires_postgres` / `requires_redis` marker -- mirrors
`tests/test_n8n_workflow_json.py`'s module-level-constants, plain-assert
style.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
README_PATH = REPO_ROOT / "README.md"

# The working-directory name this repository is currently developed under.
# Must never appear in the README (D-07's checkable criterion).
FORBIDDEN_WORKING_DIR_NAME = "redis-scrape-assessment"

# The intended, presented project name.
INTENDED_PROJECT_NAME = "odyssey-probate-pipeline"

# Stable substrings marking each first-screen element, chosen to constrain
# ordering without pinning exact prose (D-34's own instruction).
_BADGE_MARKER = "badge.svg"
_BENCHMARK_HEADER_MARKER = "| Peak RSS |"
_QUICKSTART_HEADING_MARKER = "## Quickstart"


def _readme_text() -> str:
    assert README_PATH.exists(), f"{README_PATH} does not exist"
    return README_PATH.read_text(encoding="utf-8")


def test_readme_never_names_the_working_directory():
    text = _readme_text()
    assert FORBIDDEN_WORKING_DIR_NAME not in text, (
        f"README.md must not contain the working-directory name "
        f"{FORBIDDEN_WORKING_DIR_NAME!r} (D-07)"
    )


def test_readme_names_the_intended_project():
    text = _readme_text()
    assert INTENDED_PROJECT_NAME in text, (
        f"README.md must present the project as {INTENDED_PROJECT_NAME!r}"
    )


def test_readme_first_screen_orders_badge_before_benchmark_before_quickstart():
    text = _readme_text()

    badge_index = text.find(_BADGE_MARKER)
    benchmark_index = text.find(_BENCHMARK_HEADER_MARKER)
    quickstart_index = text.find(_QUICKSTART_HEADING_MARKER)

    assert badge_index != -1, "README.md is missing the CI badge markup"
    assert benchmark_index != -1, "README.md is missing the benchmark table header row"
    assert quickstart_index != -1, "README.md is missing the Quickstart heading"

    assert badge_index < benchmark_index, (
        "The CI badge must appear before the benchmark table (D-34)"
    )
    assert benchmark_index < quickstart_index, (
        "The benchmark table must appear before the Quickstart section (D-34)"
    )


def test_readme_first_screen_elements_fall_within_the_first_60_lines():
    lines = _readme_text().splitlines()[:60]
    first_screen = "\n".join(lines)

    assert _BADGE_MARKER in first_screen
    assert _BENCHMARK_HEADER_MARKER in first_screen
    assert _QUICKSTART_HEADING_MARKER in first_screen


def test_repository_root_has_exactly_one_markdown_file_and_no_docs_directory():
    root_markdown_files = sorted(p.name for p in REPO_ROOT.glob("*.md"))
    assert root_markdown_files == ["README.md"], (
        f"Expected exactly one markdown file at the repository root, found: {root_markdown_files}"
    )
    assert not (REPO_ROOT / "docs").exists(), "No docs/ directory is permitted at the repository root (D-03)"
