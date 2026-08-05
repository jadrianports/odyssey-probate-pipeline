"""Structural pin over `.github/workflows/ci.yml`'s `lint` job (D-11) --
mirrors `tests/test_ci_pii_scan_coverage.py`'s `yaml.safe_load` + plain-assert
style, direct (non-`.get`) dict access, and loud locator-helper pattern.

Why this test exists: an unpinned CI job is a convention, not a gate -- the
same reasoning `test_ci_pii_scan_coverage.py`'s own docstring makes about the
pii-scan step's argument list. Before this job existed, `.github/workflows/`
contained zero lint references anywhere, which is precisely how the E731
lambda-assignment on `src/queue/worker.py::main` landed undetected. A rename
or removal of the `lint` job -- or of the step that actually invokes ruff --
must fail this suite loudly, not pass vacuously on a workflow that lints
nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

CI_PATH = Path(__file__).parent.parent / ".github" / "workflows" / "ci.yml"


def _find_ruff_step(steps: list[dict]) -> dict:
    """Locate the step that invokes ruff's check subcommand. Raises (never
    silently returns `None`/skips) if no such step exists, so a rename or
    deletion of the ruff step is caught loudly rather than the pinning test
    vacuously passing on a workflow that no longer lints anything.

    Locates by what the step RUNS, never by index and never by asserting the
    job's total step count -- 13-04 adds a fifth step (the stale
    default-branch grep gate, D-12) to this same job, and this locator must
    keep working unchanged once that step lands.
    """
    for step in steps:
        run = step.get("run", "")
        if "ruff check" in run:
            return step
    raise AssertionError(
        "no step invokes `ruff check` -- the lint job's ruff step appears to "
        "have been renamed or removed"
    )


def test_lint_job_exists_and_runs_ruff_over_the_repository():
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    # Direct (non-.get) access to jobs["lint"]: a renamed or removed lint job
    # raises KeyError here rather than silently passing.
    steps = workflow["jobs"]["lint"]["steps"]
    ruff_step = _find_ruff_step(steps)
    assert ruff_step["run"].strip() == "ruff check ."


def test_lint_job_is_chained_behind_the_pii_scan_gate():
    """D-08: `lint` sits at the same dependency depth as `backend-tests`/
    `frontend-tests` -- chained behind `pii-scan`, never ahead of it and
    never parallel to it."""
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    needs = workflow["jobs"]["lint"]["needs"]
    # Tolerate both the scalar ("pii-scan") and list (["pii-scan"]) YAML forms.
    needs_list = [needs] if isinstance(needs, str) else list(needs)
    assert "pii-scan" in needs_list


def test_lint_job_installs_the_dev_extra():
    """A bare `pip install -e .` would not provide ruff -- that failure would
    only surface on a real runner, so pin the dev-extra install here instead."""
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["lint"]["steps"]
    assert any(
        ".[dev]" in step.get("run", "") for step in steps
    ), "no step in the lint job installs the editable package with the dev extra"


def test_locator_fails_loudly_when_no_ruff_step_exists():
    """Renaming the lint job's ruff step or deleting it entirely must fail
    the locator loudly -- not pass vacuously on a workflow that lints
    nothing."""
    steps_without_ruff_step = [
        {"uses": "actions/checkout@v6"},
        {"run": "pip install -e \".[dev]\""},
    ]
    with pytest.raises(AssertionError, match="ruff check"):
        _find_ruff_step(steps_without_ruff_step)


def test_lint_job_key_exists():
    """Renaming the job itself (not just its step) must fail loudly too --
    direct dict access, not .get(), so a missing 'lint' key raises."""
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    assert "lint" in workflow["jobs"]
