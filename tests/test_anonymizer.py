"""Tests for src/anonymize/pools.py and src/anonymize/anonymizer.py (FIX-01, FIX-02).

Two corpora, deliberately kept obviously-fake throughout: every "real" value used here
(names, addresses, phones, dates) is hand-authored and fictional -- no captured fixture
and no real person's data appears in this file, per this task's own instruction not to
put real PII in a test file.
"""

from __future__ import annotations

import re

import pytest

from src.anonymize import pools

# --- Task 1: pools.py --------------------------------------------------------------


def test_pick_is_deterministic_across_calls():
    a = pools.pick(pools.SURNAMES, "SMITH")
    b = pools.pick(pools.SURNAMES, "SMITH")
    assert a == b


def test_pick_normalizes_case_before_hashing():
    assert pools.pick(pools.SURNAMES, "SMITH") == pools.pick(pools.SURNAMES, "smith")


def test_pick_matches_pinned_expected_literal():
    # Pins the exact SALT + hash construction: a future change to either fails this
    # loudly rather than silently re-mapping every already-committed fixture.
    assert pools.pick(pools.SURNAMES, "SMITH") == "JENNINGS"
    assert pools.pick(pools.SURNAMES, "smith") == "JENNINGS"
    assert pools.pick(pools.SURNAMES, "JONES") == "IVERSEN"


def test_pick_no_trivial_collision_on_common_surnames():
    assert pools.pick(pools.SURNAMES, "SMITH") != pools.pick(pools.SURNAMES, "JONES")


def test_pick_empty_or_whitespace_value_returns_empty_string():
    assert pools.pick(pools.SURNAMES, "") == ""
    assert pools.pick(pools.SURNAMES, "   ") == ""


def test_surnames_pool_has_hyphenated_and_multiword_entries():
    assert any("-" in s for s in pools.SURNAMES)
    assert any(" " in s for s in pools.SURNAMES)


def test_zips_pool_has_leading_zero_entry():
    assert any(z.startswith("0") for z in pools.ZIPS)


def test_phones_pool_all_in_reserved_fictional_range():
    for phone in pools.PHONES:
        assert re.fullmatch(r"555-01\d{2}", phone), phone


def test_pools_module_does_not_use_builtin_hash():
    import inspect

    source = inspect.getsource(pools)
    assert not re.search(r"\bhash\(", source)


def test_faker_is_not_installed():
    with pytest.raises(ImportError):
        import faker  # noqa: F401
