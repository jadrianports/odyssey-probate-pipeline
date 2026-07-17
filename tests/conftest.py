"""Shared pytest fixtures and path helpers.

Later plans extend this file (fixture-replay transport wiring, anonymized-HTML
loaders for scripted scenarios, etc). At this stage it provides only the path
helpers every later test file needs.
"""

from pathlib import Path

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def fixture_path(*parts: str) -> Path:
    """Return the absolute path to a fixture file under tests/fixtures/."""
    return FIXTURES_DIR.joinpath(*parts)


def load_fixture(*parts: str) -> str:
    """Read a fixture file under tests/fixtures/ as UTF-8 text."""
    return fixture_path(*parts).read_text(encoding="utf-8")
