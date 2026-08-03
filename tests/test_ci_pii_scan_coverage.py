"""Structural pin over `.github/workflows/ci.yml`'s `pii-scan` step argument list
(D-05) -- mirrors `tests/test_env_example_matches_compose.py`'s `yaml.safe_load` +
plain-assert style, already a project dependency, already used this way.

Why this test exists: widening the `pii-scan` invocation alone does not stop the
gap recurring. `benchmarks/` sat completely unscanned across Phase 10 and Phase 11
even though `*.md`/`*.json` were in `SCANNED_GLOBS` the whole time -- the argument
list, not the glob, is what actually determines CI's enforcement scope, and an
unpinned list is a convention, not a gate. This test is what stops the same gap
reappearing the next time an artifact directory is added: the gap recurring is
exactly how `benchmarks/` came to be unscanned in the first place.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

CI_PATH = Path(__file__).parent.parent / ".github" / "workflows" / "ci.yml"

# Every directory the pii-scan step's argument list must cover. A future
# artifact directory is added here, in one obvious place, alongside its own
# argument in ci.yml -- not discovered later by an unscanned commit.
REQUIRED_SCAN_DIRS = {"tests/fixtures/", "benchmarks/"}


def _find_scan_step(steps: list[dict]) -> dict:
    """Locate the step that invokes `src.anonymize.ci_scan`. Raises (never
    silently returns `None`/skips) if no such step exists, so a rename or
    deletion of the scan step is caught loudly rather than the pinning test
    vacuously passing on a workflow that no longer scans anything."""
    for step in steps:
        run = step.get("run", "")
        if "src.anonymize.ci_scan" in run:
            return step
    raise AssertionError(
        "no step invokes src.anonymize.ci_scan -- the pii-scan step appears to "
        "have been renamed or removed"
    )


def _scan_step_args(run: str) -> set[str]:
    """Return every whitespace-separated token that follows the
    `src.anonymize.ci_scan` module invocation in a step's `run` string."""
    tokens = run.split()
    invocation_index = next(
        i for i, tok in enumerate(tokens) if "src.anonymize.ci_scan" in tok
    )
    return set(tokens[invocation_index + 1 :])


def test_pii_scan_step_covers_every_committed_artifact_directory():
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    # Direct (non-.get) access to jobs["pii-scan"]: a renamed or removed
    # pii-scan job raises KeyError here rather than silently passing.
    steps = workflow["jobs"]["pii-scan"]["steps"]
    scan_step = _find_scan_step(steps)
    covered = _scan_step_args(scan_step["run"])
    missing = REQUIRED_SCAN_DIRS - covered
    assert not missing, f"pii-scan step does not cover: {missing}"


def test_missing_directory_in_argument_list_fails_naming_it():
    """A synthetic, pre-widening-shaped workflow (only tests/fixtures/) must be
    caught by the same diff the real-file test above runs -- and the failure
    must name exactly the uncovered directory, not fail silently."""
    steps = [{"run": "python -m src.anonymize.ci_scan tests/fixtures/"}]
    scan_step = _find_scan_step(steps)
    covered = _scan_step_args(scan_step["run"])
    missing = REQUIRED_SCAN_DIRS - covered
    assert missing == {"benchmarks/"}


def test_locator_fails_loudly_when_no_scan_step_exists():
    """Renaming the pii-scan job's step or deleting it entirely must fail the
    locator loudly -- not pass vacuously on a workflow that scans nothing."""
    steps_without_scan_step = [
        {"uses": "actions/checkout@v6"},
        {"run": "pip install -e ."},
    ]
    with pytest.raises(AssertionError, match="src.anonymize.ci_scan"):
        _find_scan_step(steps_without_scan_step)


def test_pii_scan_job_exists_and_is_named_pii_scan():
    """Renaming the job itself (not just its step) must fail loudly too --
    direct dict access, not .get(), so a missing 'pii-scan' key raises."""
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    assert "pii-scan" in workflow["jobs"]
