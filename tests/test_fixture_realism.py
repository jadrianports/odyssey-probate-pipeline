"""Fixture-level decedent-caption realism -- closes D-14 (REPO-02) by asserting
over the fixtures actually committed on disk, not over a function's return value.

**Counting rule, stated exactly.** A caption's "name" is capture group 1 of the
repository's own `_ESTATE_CAPTION_RE` (imported from `src.anonymize.ci_scan`, not
re-implemented here, so this test and the PII scanner can never disagree about
what a caption is). Group 1 excludes the two-token `"Estate of:"` label -- token
count is plain whitespace `str.split()` over that captured text. Under this rule
the longest committed caption measures **12** tokens; the *same* caption measures
**14** tokens if the label were included. This test asserts the 12-token,
label-excluded number. That distinction is the point: a bound stated without
saying which rule it uses could not be checked against either number, only
argued about.

**Measured ground truth (re-measured 2026-08-05, re-verified during this plan's
execution against the current fixture tree):**

| Quantity | Value |
|---|---|
| Caption captures across `tests/fixtures/**/*.html` | 300 |
| Name-token histogram (label excluded) | 2:23, 3:221, 4:19, 6:1, 9:24, 10:3, 11:7, 12:2 |
| Longest caption, name tokens (label excluded) | 12 |
| Same caption, tokens with the label included | 14 |
| Longest caption text | `VAN DER BERG, LORELEI Also Known As VAN DER BERG, LORELEI DASHIELL`, in `tests/fixtures/happy_path/search_bcf4f7431282.html` |
| Captions carrying an alias join | 37 of 300 |
| Alias halves per joined caption | exactly 2 -- no caption carries more than one join |
| Per-half token histogram | 1:2, 2:25, 3:275, 4:25, 5:10 |
| Longest single half | 5 tokens (`VAN DER BERG, KIERAN ALDER`) |

**Threshold derivation, as integers, so a future bump has to argue against a
recorded number rather than an unstated intuition.** Whole-name bound is
`MAX_CAPTION_NAME_TOKENS = 16`, not the 20 RESEARCH.md's Assumption A4 left as
adjustable. Twenty is too loose in exactly the way that matters: the regression
this guards against was described as producing "20-or-more token" names, and a
`<= 20` bound would let a 20-token name pass -- the exact failure it exists to
catch, off by one. Sixteen sits four tokens above the measured maximum of 12,
absorbing one extra surname word on each side of an alias join (a four-word
surname on both halves computes to 15 and still passes), while still failing a
20-token regression with four tokens to spare under either counting rule.

Per-half bound is `MAX_ALIAS_HALF_TOKENS = 8`, three tokens above the measured
maximum of 5. The per-half bound, not the whole-name bound, is what actually
targets the degenerate shape this todo described: an unbounded AKA chain
inflates ONE half, not the join as a whole. A whole-name cap alone could be
satisfied by two moderately long halves while one half was genuinely
degenerate; bounding each half independently closes that gap.

**Neither bound may ever be set to, or bumped to, whatever the current fixtures
happen to measure.** A bound equal to the observed maximum is a tautology --
it can never fail, and it would look like a gate while only recording a
measurement.

This module pins D-14 at the fixture level, complementing the function-level
D-16 regression tests already at `tests/test_anonymizer.py:314-335` (Phase 5,
`src/anonymize/anonymizer.py::_fake_given_and_middle_tokens`). See also
`.planning/todos/resolved/anonymizer-realism-long-aka-chains.md` for the
retirement note this plan writes alongside this test.
"""

from __future__ import annotations

import re
from pathlib import Path

from src.anonymize.ci_scan import _ESTATE_CAPTION_RE

# Resolved relative to this module's own path (tests/test_ci_pii_scan_coverage.py's
# convention), not the process cwd, so this test is correct regardless of where
# pytest is invoked from.
FIXTURES_ROOT = Path(__file__).parent / "fixtures"

# See module docstring's "Threshold derivation" for why these are 16/8 and not
# the measured maxima of 12/5, and why not the research-suggested 20.
MAX_CAPTION_NAME_TOKENS = 16
MAX_ALIAS_HALF_TOKENS = 8

# Same alias-join phrase the anonymizer's own AKA handling keys off of --
# case-insensitive and whitespace-tolerant so incidental formatting differences
# across captured fixtures never cause a false non-split.
_ALIAS_JOIN_RE = re.compile(r"\s+[Aa]lso\s+[Kk]nown\s+[Aa]s\b")


def _iter_captions() -> list[tuple[Path, str]]:
    """Yield `(path, caption_name)` pairs for every decedent caption found across
    the committed fixture tree, in a stable order.

    `sorted(...)` over `rglob` means the ordering edge (two runs producing
    byte-identical output) is satisfied by construction, not by luck of
    filesystem iteration order. Each file is read with an explicit UTF-8
    decode and `errors="replace"` -- the fixtures are captured HTML and are
    not all guaranteed to be clean UTF-8 -- and captions are yielded in
    within-file match order.
    """
    captions: list[tuple[Path, str]] = []
    for path in sorted(FIXTURES_ROOT.rglob("*.html")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in _ESTATE_CAPTION_RE.finditer(text):
            captions.append((path, match.group(1).strip()))
    return captions


def _token_count(text: str) -> int:
    """Whitespace token count. An empty or whitespace-only `text` yields 0 with
    no special-casing -- `"".split()` and `"   ".split()` are both `[]`."""
    return len(text.split())


def test_scan_finds_the_expected_committed_caption_population():
    """A scan yielding zero captures must FAIL naming the root it searched,
    never pass vacuously on an empty set (T-13-22). Asserts a lower bound
    rather than the exact measured 300: pinning the exact count would turn
    every legitimate future fixture addition into a failure of THIS test,
    which is not what this test is for -- the population-size gate belongs to
    the acceptance criteria checked once at plan-execution time, not to a
    test that must keep passing as the fixture corpus legitimately grows."""
    captions = _iter_captions()
    assert len(captions) > 0, (
        f"fixture-realism scan found zero decedent captions under {FIXTURES_ROOT} -- "
        "a moved fixtures directory, a renamed regex, or changed caption markup "
        "would produce exactly this silent, vacuous pass"
    )


def test_no_committed_caption_exceeds_the_name_token_bound():
    """Every caption name found across the committed fixture tree is at most
    MAX_CAPTION_NAME_TOKENS whitespace tokens. Collects ALL offenders before
    asserting -- one run then tells you the full extent of a regression
    instead of only the first instance."""
    offenders = [
        (path, name, _token_count(name))
        for path, name in _iter_captions()
        if _token_count(name) > MAX_CAPTION_NAME_TOKENS
    ]
    assert not offenders, "caption name(s) exceed {} tokens:\n{}".format(
        MAX_CAPTION_NAME_TOKENS,
        "\n".join(f"  {path} ({count} tokens): {name!r}" for path, name, count in offenders),
    )


def test_no_alias_half_exceeds_its_own_token_bound():
    """Every alias half -- a caption name split on the AKA-join phrase -- is at
    most MAX_ALIAS_HALF_TOKENS tokens. Independent of the whole-name bound
    because an unbounded chain inflates one half, not the join as a whole
    (see module docstring)."""
    offenders = []
    for path, name in _iter_captions():
        halves = _ALIAS_JOIN_RE.split(name)
        for half in halves:
            count = _token_count(half)
            if count > MAX_ALIAS_HALF_TOKENS:
                offenders.append((path, half.strip(), count))
    assert not offenders, "alias half(es) exceed {} tokens:\n{}".format(
        MAX_ALIAS_HALF_TOKENS,
        "\n".join(f"  {path} ({count} tokens): {half!r}" for path, half, count in offenders),
    )


def test_threshold_passes_at_the_bound_and_fails_one_token_past_it():
    """Synthetic captions built programmatically from a repeated token (never
    hand-written -- a hand-miscounted literal would silently test the wrong
    boundary) exercise both sides of both bounds.

    Deliberately uses the literal 16/17 and 8/9 token counts rather than
    deriving them from `MAX_CAPTION_NAME_TOKENS`/`MAX_ALIAS_HALF_TOKENS`. A
    derived boundary (e.g. `MAX_CAPTION_NAME_TOKENS + 1`) would self-adjust if
    the constant were ever loosened, so it could never fail -- exactly the
    tautology the module docstring's prohibition warns against, just moved
    from the constant into the test. Pinning literal counts is what makes the
    break-and-revert RED proof (raise the constant, watch this test fail,
    restore it) actually mean something."""
    at_name_bound = " ".join(["TOKEN"] * 16)
    past_name_bound = " ".join(["TOKEN"] * 17)
    assert _token_count(at_name_bound) == 16
    assert _token_count(at_name_bound) <= MAX_CAPTION_NAME_TOKENS
    assert _token_count(past_name_bound) == 17
    assert _token_count(past_name_bound) > MAX_CAPTION_NAME_TOKENS

    at_half_bound = " ".join(["TOKEN"] * 8)
    past_half_bound = " ".join(["TOKEN"] * 9)
    assert _token_count(at_half_bound) == 8
    assert _token_count(at_half_bound) <= MAX_ALIAS_HALF_TOKENS
    assert _token_count(past_half_bound) == 9
    assert _token_count(past_half_bound) > MAX_ALIAS_HALF_TOKENS


def test_empty_caption_name_counts_as_zero_tokens():
    """A caption whose name part is empty or whitespace-only after stripping
    counts as zero tokens and raises nothing -- no special-casing needed
    because `"".split()` is already `[]`."""
    assert _token_count("") == 0
    assert _token_count("   ") == 0
    assert _token_count("\t\n  ") == 0


def test_offender_ordering_is_deterministic():
    """Running the offender collection twice over the same tree yields
    identical ordering -- guaranteed by `_iter_captions`' own `sorted(...)`
    over `rglob`, checked here directly rather than assumed."""
    first_pass = _iter_captions()
    second_pass = _iter_captions()
    assert first_pass == second_pass
    assert [path for path, _ in first_pass] == sorted(path for path, _ in first_pass)
