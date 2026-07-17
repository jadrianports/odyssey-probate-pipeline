"""Network-free tests for engine dispatch and the --engine CLI flag (TRAN-09).

These are construction and dispatch assertions only -- no network, and no
browser launch (`PlaywrightOdysseySource`'s browser/context construction is
deliberately lazy, see `playwright_source.py`'s module docstring, so
`build_source("playwright", ...)` alone never touches chromium).
"""

from __future__ import annotations

import httpx
import pytest

from src.cli import build_parser
from src.sources.odyssey.errors import OdysseyError
from src.sources.odyssey.factory import ACCEPTED_ENGINES, DEFAULT_ENGINE, build_source
from src.sources.odyssey.httpx_source import HttpxOdysseySource
from src.sources.odyssey.playwright_source import PlaywrightOdysseySource
from src.sources.odyssey.protocol import OdysseySource


def test_default_engine_constant_is_httpx():
    assert DEFAULT_ENGINE == "httpx"
    assert ACCEPTED_ENGINES == ("httpx", "playwright")


def test_build_source_defaults_to_httpx():
    source = build_source()
    assert isinstance(source, HttpxOdysseySource)
    assert isinstance(source, OdysseySource)


def test_build_source_httpx_returns_httpx_source():
    source = build_source("httpx")
    assert isinstance(source, HttpxOdysseySource)
    assert isinstance(source, OdysseySource)


def test_build_source_playwright_returns_playwright_source_without_launching_browser():
    source = build_source("playwright")
    assert isinstance(source, PlaywrightOdysseySource)
    assert isinstance(source, OdysseySource)
    # Construction is deliberately lazy -- see playwright_source.py's module
    # docstring. This is the assertion that proves no browser was launched.
    assert source.context is None


def test_build_source_is_case_insensitive():
    source = build_source("HTTPX")
    assert isinstance(source, HttpxOdysseySource)


def test_build_source_unknown_engine_names_both_accepted_values():
    with pytest.raises(OdysseyError) as exc_info:
        build_source("selenium")
    message = str(exc_info.value)
    assert "httpx" in message
    assert "playwright" in message


def test_build_source_unknown_engine_never_silently_defaults():
    # A typo must raise, not fall back to DEFAULT_ENGINE with no signal.
    with pytest.raises(OdysseyError):
        build_source("httpxx")


def test_build_source_playwright_rejects_a_replay_transport():
    replay_transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text="<html></html>")
    )
    with pytest.raises(OdysseyError) as exc_info:
        build_source("playwright", transport=replay_transport)
    assert "replay" in str(exc_info.value).lower()


def test_build_source_httpx_accepts_a_replay_transport():
    replay_transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text="<html></html>")
    )
    source = build_source("httpx", transport=replay_transport)
    assert isinstance(source, HttpxOdysseySource)


# -- CLI ---------------------------------------------------------------------


def test_cli_help_documents_engine_flag_and_both_choices(capsys):
    parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--help"])
    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert "--engine" in output
    assert "httpx" in output
    assert "playwright" in output


def test_cli_rejects_unknown_engine_value():
    parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(
            ["--engine", "selenium", "--start-date", "06/01/2026", "--end-date", "06/30/2026"]
        )
    assert exc_info.value.code != 0


def test_cli_default_engine_is_httpx():
    parser = build_parser()
    args = parser.parse_args(["--start-date", "06/01/2026", "--end-date", "06/30/2026"])
    assert args.engine == DEFAULT_ENGINE


def test_cli_rejects_malformed_start_date():
    parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--start-date", "2026-06-01", "--end-date", "06/30/2026"])
    assert exc_info.value.code != 0
