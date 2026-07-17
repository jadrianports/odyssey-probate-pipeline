"""Tests for parse_court_date — explicit America/Chicago MM/DD/YYYY parsing (TRAN-13)."""

from zoneinfo import ZoneInfo

import pytest

from src.common.dates import CHICAGO, parse_court_date
from src.sources.odyssey.errors import OdysseyError


def test_parse_court_date_returns_chicago_zoned_datetime():
    result = parse_court_date("06/01/2026")
    assert result.tzinfo == ZoneInfo("America/Chicago")
    assert result.tzinfo == CHICAGO
    assert (result.year, result.month, result.day) == (2026, 6, 1)


def test_parse_court_date_rejects_iso_format():
    with pytest.raises(OdysseyError):
        parse_court_date("2026-06-01")


def test_parse_court_date_empty_string_returns_none():
    assert parse_court_date("") is None


def test_parse_court_date_none_returns_none():
    assert parse_court_date(None) is None


def test_parse_court_date_whitespace_only_returns_none():
    assert parse_court_date("   ") is None


def test_parse_court_date_rejects_invalid_day():
    with pytest.raises(OdysseyError):
        parse_court_date("13/01/2026")


def test_parse_court_date_across_dst_transition_compares_correctly():
    before = parse_court_date("03/07/2026")  # before US spring-forward
    after = parse_court_date("03/09/2026")  # after US spring-forward
    assert before.tzinfo == CHICAGO
    assert after.tzinfo == CHICAGO
    assert after > before
