"""Adversarial-input proof for `harden_cell` (DATA-09, criterion #5,
02-07-PLAN.md Task 1/Task 3).

Unit-level only -- no Postgres required. Proves the single leading-apostrophe
policy neutralizes both named threats (T-02-02 formula injection, T-02-09
Excel leading-zero-ZIP mangling) while staying surgical: real Montgomery-
shaped data (a plain name, a 77xxx ZIP) must never trip it, which is exactly
what keeps DATA-08's golden byte-identical (D-04).

The adversarial formula sample lives ONLY in this file (never in
`src/export/` bodies or comments) so a negative-grep gate over `src/export/`
can never be tripped by echoed sample text.
"""

from __future__ import annotations

import pytest

from src.export.hardening import harden_cell

_ADVERSARIAL_FORMULA_NAME = "=cmd|'/c calc'!A1"


@pytest.mark.parametrize("leading_char", ["=", "+", "-", "@"])
def test_formula_trigger_chars_get_a_leading_apostrophe(leading_char):
    value = f"{leading_char}SUM(A1:A9)"
    assert harden_cell(value) == "'" + value


def test_adversarial_formula_name_gets_a_leading_apostrophe():
    """A spreadsheet reading `'=cmd|'/c calc'!A1` as the cell's first
    character sees `'` (text-forcing quote), never `=` (formula trigger) --
    the payload is neutralized, not evaluated."""
    hardened = harden_cell(_ADVERSARIAL_FORMULA_NAME)
    assert hardened == "'" + _ADVERSARIAL_FORMULA_NAME
    assert hardened[0] == "'"


def test_leading_zero_zip_is_prefixed_and_retains_its_zero():
    hardened = harden_cell("00501", is_zip_field=True)
    assert hardened == "'00501"
    assert hardened.endswith("00501")  # the zero survives, not truncated to 501


def test_leading_zero_non_zip_field_is_left_unchanged():
    """The leading-zero check only fires when the caller marks the column as
    ZIP-shaped -- it is not a blanket "any leading-zero digit string" rule."""
    assert harden_cell("00501", is_zip_field=False) == "00501"


def test_normal_montgomery_zip_is_unchanged():
    assert harden_cell("77301", is_zip_field=True) == "77301"


def test_ordinary_name_is_unchanged():
    assert harden_cell("Delphine Iversen") == "Delphine Iversen"


def test_empty_value_passes_through_unchanged():
    assert harden_cell("") == ""
    assert harden_cell("", is_zip_field=True) == ""


def test_non_leading_formula_char_is_unchanged():
    """The predicate checks only the FIRST character -- a formula-trigger
    character elsewhere in the value is not dangerous (it can't make a
    spreadsheet parse the cell as a formula) and must not be escaped."""
    assert harden_cell("Smith-Jones") == "Smith-Jones"
    assert harden_cell("123 Main St") == "123 Main St"
