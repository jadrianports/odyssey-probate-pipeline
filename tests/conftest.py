"""Shared pytest fixtures and path helpers.

Extended by Plan 07 with two loaders over the fixture set Plan 07's `capture.py`
produced -- kept deliberately distinct per D-12: the stateless happy-path set and
the scripted scenario set must never be mixed by a shared loader, or the
scenario set's whole reason for existing (a stateless semantic key cannot return
two different responses for the same request) is defeated by accident.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

FIXTURES_DIR = Path(__file__).parent / "fixtures"
HAPPY_PATH_DIR = FIXTURES_DIR / "happy_path"
SCENARIOS_DIR = FIXTURES_DIR / "scenarios"


def fixture_path(*parts: str) -> Path:
    """Return the absolute path to a fixture file under tests/fixtures/."""
    return FIXTURES_DIR.joinpath(*parts)


def load_fixture(*parts: str) -> str:
    """Read a fixture file under tests/fixtures/ as UTF-8 text."""
    return fixture_path(*parts).read_text(encoding="utf-8")


def load_happy_path_fixtures() -> dict[tuple, httpx.Response]:
    """Load every happy-path fixture into the `{semantic_key: httpx.Response}`
    mapping Plan 08's `FixtureReplayTransport` consumes (D-08).

    Reconstructs each fixture's semantic key from its `.json` sidecar -- the
    same key `src/replay/capture.py` derived the fixture's filename from -- so
    capture and replay agree by construction, not by convention (this plan's
    own stated goal). The key tuple shape matches
    `src.replay.keys.semantic_key`'s return type exactly:
    `(method, url_without_query_noise, sorted whitelisted field pairs)`.
    """
    mapping: dict[tuple, httpx.Response] = {}
    for sidecar_path in sorted(HAPPY_PATH_DIR.glob("*.json")):
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        html_path = sidecar_path.with_suffix(".html")
        html = html_path.read_text(encoding="utf-8")
        key_info = sidecar["semantic_key"]
        key = (
            key_info["method"],
            key_info["url"],
            tuple(sorted(key_info["fields"].items())),
        )
        request = httpx.Request(key_info["method"], sidecar["request_url"])
        mapping[key] = httpx.Response(200, request=request, text=html)
    return mapping


def load_scenario(name: str) -> dict:
    """Load a named scripted scenario sequence declaration (D-12) from
    `tests/fixtures/scenarios/manifest.json`.

    Returns the manifest entry with every `fixture` path resolved to loaded HTML
    text (relative to `tests/fixtures/scenarios/`, or `../happy_path/...` for an
    entry that intentionally reuses a real happy-path detail fixture rather than
    duplicating it -- see the `session-expiry-then-success` entry). A `blocked`
    entry has `kind: "transport-directive"` and no `sequence`/`fixture` key at
    all -- it is a directive to raise a transport exception, not an HTML body.

    Kept as a distinct function from `load_happy_path_fixtures` -- see this
    module's docstring for why the two must never be merged into one loader.
    """
    manifest = json.loads((SCENARIOS_DIR / "manifest.json").read_text(encoding="utf-8"))
    entry = dict(manifest["scenarios"][name])
    if entry.get("kind") == "sequence":
        resolved_sequence = []
        for step in entry["sequence"]:
            resolved_step = dict(step)
            resolved_step["html"] = (SCENARIOS_DIR / step["fixture"]).resolve().read_text(
                encoding="utf-8"
            )
            resolved_sequence.append(resolved_step)
        entry["sequence"] = resolved_sequence
    elif entry.get("kind") == "single":
        entry["html"] = (SCENARIOS_DIR / entry["fixture"]).read_text(encoding="utf-8")
    return entry
