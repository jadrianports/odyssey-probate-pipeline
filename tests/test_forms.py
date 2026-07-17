"""Tests for the browser-grade WebForms serializer (TRAN-03).

Every case here is a small inline HTML string literal — these form shapes
carry no PII, so no captured fixture is needed and none may be captured.
"""

from __future__ import annotations

from bs4 import BeautifulSoup

from src.sources.odyssey.forms import serialize_form


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def test_hidden_input_echoed_verbatim():
    html = '<form><input type="hidden" name="__VIEWSTATE" value="ABC/+="></form>'
    assert serialize_form(_soup(html)) == {"__VIEWSTATE": "ABC/+="}


def test_viewstate_special_characters_round_trip_byte_identical():
    value = "abc123/+=XYZ//++=="
    html = f'<form><input type="hidden" name="__VIEWSTATE" value="{value}"></form>'
    result = serialize_form(_soup(html))
    assert result["__VIEWSTATE"] == value


def test_unchecked_radio_absent():
    html = '<form><input type="radio" name="R" value="1"></form>'
    assert serialize_form(_soup(html)) == {}


def test_checked_radio_present():
    html = '<form><input type="radio" name="R" value="1" checked></form>'
    assert serialize_form(_soup(html)) == {"R": "1"}


def test_checked_checkbox_no_value_defaults_to_on():
    html = '<form><input type="checkbox" name="C" checked></form>'
    assert serialize_form(_soup(html)) == {"C": "on"}


def test_unchecked_checkbox_absent():
    html = '<form><input type="checkbox" name="C"></form>'
    assert serialize_form(_soup(html)) == {}


def test_submit_input_absent():
    html = '<form><input type="submit" name="S" value="Go"></form>'
    assert serialize_form(_soup(html)) == {}


def test_no_type_attribute_treated_as_text():
    html = '<form><input name="T"></form>'
    assert serialize_form(_soup(html)) == {"T": ""}


def test_select_with_selected_option_wins():
    html = (
        "<form><select name=\"SortBy\">"
        '<option value="a">A</option>'
        '<option value="b" selected>B</option>'
        "</select></form>"
    )
    assert serialize_form(_soup(html)) == {"SortBy": "b"}


def test_select_with_no_selected_option_uses_first():
    html = '<form><select name="SortBy"><option value="a">A</option></select></form>'
    assert serialize_form(_soup(html)) == {"SortBy": "a"}


def test_empty_form_yields_empty_dict_not_raise():
    html = "<form></form>"
    assert serialize_form(_soup(html)) == {}


def test_full_form_combines_all_field_kinds():
    html = """
    <form>
        <input type="hidden" name="__VIEWSTATE" value="STATE/+=">
        <input type="hidden" name="__EVENTVALIDATION" value="EVAL==">
        <input type="hidden" name="__VIEWSTATEGENERATOR" value="GEN123">
        <input type="radio" name="SearchBy" value="6" checked>
        <input type="radio" name="SearchBy" value="1">
        <input type="checkbox" name="AllStatusTypes" checked>
        <input type="submit" name="SearchSubmit" value="Search">
        <select name="SortBy">
            <option value="fileddate" selected>Date Filed</option>
            <option value="casenumber">Case Number</option>
        </select>
    </form>
    """
    result = serialize_form(_soup(html))
    assert result == {
        "__VIEWSTATE": "STATE/+=",
        "__EVENTVALIDATION": "EVAL==",
        "__VIEWSTATEGENERATOR": "GEN123",
        "SearchBy": "6",
        "AllStatusTypes": "on",
        "SortBy": "fileddate",
    }
