"""Structural pin over `.github/workflows/ci.yml`'s stale default-branch
reference gate (D-12) and the cleaned trigger lists (D-16) -- mirrors
`tests/test_ci_pii_scan_coverage.py`'s `yaml.safe_load` + plain-assert style,
direct (non-`.get`) dict access, and loud locator-helper pattern.

Why this test exists: REPO-01's "zero stale references" claim was true on
one day and nothing kept it true. This module pins three things at once: the
CI triggers name only the current default branch; a CI step fails the build
if the legacy branch name ever reappears anywhere in tracked content; and
that step's own search pattern is what it claims to be, not a typo that
would report a clean tree forever.

Self-match constraint: this file faces the exact same trap the gate itself
is built to survive. The legacy branch name is therefore never written here
as a contiguous literal -- `LEGACY_BRANCH_NAME` is assembled at module scope
from two adjacent string literals, and `test_reference_gate_source_never_
contains_the_contiguous_literal` below reads this very file from disk to
prove that assembly never regresses into a plain copy-paste.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

CI_PATH = Path(__file__).parent.parent / ".github" / "workflows" / "ci.yml"

# Assembled from two adjacent literals, never written as one contiguous
# token -- see module docstring. This is the same split the CI step itself
# uses (mas + ter), not a different obfuscation, so the reassembly test
# below is a genuine cross-check rather than two independent guesses.
_LEGACY_BRANCH_PREFIX = "mas"
_LEGACY_BRANCH_SUFFIX = "ter"
LEGACY_BRANCH_NAME = _LEGACY_BRANCH_PREFIX + _LEGACY_BRANCH_SUFFIX

_PATTERN_ASSIGNMENT_RE = re.compile(r'PATTERN="([^"]*)""([^"]*)"')


def _find_reference_gate_step(steps: list[dict]) -> dict:
    """Locate the step that invokes `git grep`. Raises (never silently
    returns `None`/skips) if no such step exists, so a rename or deletion of
    the gate step is caught loudly rather than the pinning test vacuously
    passing on a workflow that no longer checks anything."""
    for step in steps:
        run = step.get("run", "")
        if "git grep" in run:
            return step
    raise AssertionError(
        "no step invokes git grep -- the stale default-branch reference "
        "gate appears to have been renamed or removed"
    )


def _reassemble_pattern(run: str) -> str:
    """Extract the two adjacent quoted tokens from the step's shell body and
    join them, returning exactly what the shell would produce at runtime."""
    match = _PATTERN_ASSIGNMENT_RE.search(run)
    if match is None:
        raise AssertionError(
            'could not find a PATTERN="..."\"..." adjacent-token assignment '
            "in the gate step's shell body -- the split may have been "
            "rewritten to a form this test does not recognize"
        )
    return match.group(1) + match.group(2)


def test_ci_triggers_target_only_the_current_default_branch():
    """D-16: both trigger lists are single-element. `.get("on", {})` is
    forbidden here -- PyYAML's `safe_load` (YAML 1.1) coerces the bare `on:`
    key to the boolean `True`, so a tolerant `.get` would silently return an
    empty mapping and this assertion would pass against nothing."""
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    triggers = workflow[True]
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["pull_request"]["branches"] == ["main"]


def test_reference_gate_step_exists_inside_the_lint_job():
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    # Direct (non-.get) access to jobs["lint"]: a renamed or removed lint
    # job raises KeyError here rather than silently passing.
    steps = workflow["jobs"]["lint"]["steps"]
    _find_reference_gate_step(steps)


def test_reference_gate_pattern_reassembles_to_the_legacy_name():
    """Stops a typo'd or silently-narrowed pattern from reporting a clean
    tree forever while checking nothing."""
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["lint"]["steps"]
    gate_step = _find_reference_gate_step(steps)
    assert _reassemble_pattern(gate_step["run"]) == LEGACY_BRANCH_NAME


def test_reference_gate_source_never_contains_the_contiguous_literal():
    """A test that polices its own source is the only version of this check
    that stays true as the file grows. Reads both files from disk rather
    than trusting the author."""
    ci_text = CI_PATH.read_text(encoding="utf-8").lower()
    this_file_text = Path(__file__).read_text(encoding="utf-8").lower()
    legacy_lower = LEGACY_BRANCH_NAME.lower()
    assert legacy_lower not in ci_text
    assert legacy_lower not in this_file_text


def test_whole_word_matching_ignores_compound_words():
    """`-w` is the flag that lets the gate ignore a compound word merely
    CONTAINING the legacy name as a substring, while still catching the
    bare word -- verified against real word-boundary matching semantics
    (via the standalone `grep` binary, which shares `-w`'s regex behavior
    with `git grep`), not assumed from the flag's reputation. Both synthetic
    inputs are built by concatenation, same as `LEGACY_BRANCH_NAME` above."""
    compound_word = "web" + LEGACY_BRANCH_NAME
    bare_word = LEGACY_BRANCH_NAME

    compound_result = subprocess.run(
        ["grep", "-n", "-i", "-w", LEGACY_BRANCH_NAME],
        input=compound_word,
        capture_output=True,
        text=True,
    )
    bare_result = subprocess.run(
        ["grep", "-n", "-i", "-w", LEGACY_BRANCH_NAME],
        input=bare_word,
        capture_output=True,
        text=True,
    )
    # grep exits 1 (no match) for the compound word, 0 (match) for the bare
    # word -- the inverse-exit-code semantics the gate step branches on.
    assert compound_result.returncode == 1, compound_result.stdout
    assert bare_result.returncode == 0, bare_result.stdout


def test_synthetic_pre_cleanup_trigger_list_is_caught():
    """A synthetic two-element branch list of the pre-Task-1 shape is caught
    by the same comparison the real-file test above runs, and the failure
    names the offending entry -- mirrors the existing pii-scan pin's
    synthetic pre-widening test."""
    pre_cleanup_branches = ["main", LEGACY_BRANCH_NAME]
    extra = set(pre_cleanup_branches) - {"main"}
    assert pre_cleanup_branches != ["main"]
    assert extra == {LEGACY_BRANCH_NAME}


def test_locator_fails_loudly_when_no_gate_step_exists():
    """Renaming the gate step or deleting it entirely must fail the locator
    loudly -- not pass vacuously on a workflow that checks nothing."""
    steps_without_gate_step = [
        {"uses": "actions/checkout@v6"},
        {"name": "Lint with ruff", "run": "ruff check ."},
    ]
    with pytest.raises(AssertionError, match="git grep"):
        _find_reference_gate_step(steps_without_gate_step)
