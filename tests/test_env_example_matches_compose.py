"""Structural drift gate between `.env.example` and `docker-compose.yml` (Pitfall 6).

`docker-compose.yml`'s `${VAR:-default}` literals are the single source of
truth for what a reviewer gets with zero setup (D-11, OPS-01/OPS-03). If
`.env.example` ever documents a different default than the compose file
actually falls back to, a reviewer who never copies the example file to
`.env` silently gets a value that contradicts the documentation.

Infra-free static gate (`yaml.safe_load` + a regex over the parsed
document's string values) -- no `requires_postgres`/`requires_redis`
marker, mirrors `tests/test_n8n_workflow_json.py`'s plain-assert style.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

COMPOSE_PATH = Path(__file__).parent.parent / "docker-compose.yml"
ENV_EXAMPLE_PATH = Path(__file__).parent.parent / ".env.example"

# `${NAME:-default}` -- Compose Spec's own env-indirection-with-default
# syntax. `default` may be empty (e.g. `${WEBHOOK_URL:-}`).
_VAR_DEFAULT_RE = re.compile(r"\$\{(\w+):-(.*?)\}")

# Variables legitimately present in only one of the two files. Empty by
# design (per the plan's own instruction) -- a future exception must be
# added here explicitly, not papered over by weakening the assertions below.
ALLOWLIST_COMPOSE_ONLY: set[str] = set()
ALLOWLIST_ENV_EXAMPLE_ONLY: set[str] = set()


def _walk_strings(node) -> list[str]:
    """Collect every string value anywhere in a parsed YAML document."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        out: list[str] = []
        for value in node.values():
            out.extend(_walk_strings(value))
        return out
    if isinstance(node, list):
        out = []
        for item in node:
            out.extend(_walk_strings(item))
        return out
    return []


def _compose_var_defaults() -> dict[str, str]:
    """Every `${NAME:-default}` occurrence in `docker-compose.yml`, as a
    `{NAME: default}` mapping. If the same variable appears more than once
    (it does -- e.g. `POSTGRES_USER` in every service's `DATABASE_URL`),
    every occurrence must agree; a mismatch here would itself be a bug this
    test should catch before it ever reaches `.env.example`.
    """
    doc = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    defaults: dict[str, str] = {}
    conflicts: list[str] = []
    for text in _walk_strings(doc):
        for name, default in _VAR_DEFAULT_RE.findall(text):
            if name in defaults and defaults[name] != default:
                conflicts.append(
                    f"{name}: {defaults[name]!r} vs {default!r} (inconsistent within docker-compose.yml itself)"
                )
            defaults[name] = default
    assert not conflicts, "docker-compose.yml disagrees with itself: " + "; ".join(conflicts)
    return defaults


def _env_example_values() -> dict[str, str]:
    """Parse `.env.example` into a `{NAME: value}` mapping, ignoring
    comments and blank lines. Deliberately does not use `dotenv` (not a
    project dependency) -- a `NAME=value` line-splitter is sufficient for
    this file's simple, non-quoted shape."""
    values: dict[str, str] = {}
    for raw_line in ENV_EXAMPLE_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, value = line.partition("=")
        values[name.strip()] = value.strip()
    return values


def test_env_example_declares_every_compose_interpolated_variable_with_matching_default():
    compose_defaults = _compose_var_defaults()
    env_example_values = _env_example_values()

    missing = []
    mismatched = []
    for name, default in compose_defaults.items():
        if name in ALLOWLIST_COMPOSE_ONLY:
            continue
        if name not in env_example_values:
            missing.append(name)
        elif env_example_values[name] != default:
            mismatched.append(f"{name}: .env.example={env_example_values[name]!r} vs docker-compose.yml default={default!r}")

    assert not missing, (
        "docker-compose.yml interpolates variable(s) not documented in .env.example: "
        + ", ".join(sorted(missing))
    )
    assert not mismatched, "Value drift between .env.example and docker-compose.yml: " + "; ".join(
        mismatched
    )


def test_env_example_has_no_undocumented_variable():
    """Documentation guard: every variable declared in `.env.example` is
    actually interpolated somewhere in `docker-compose.yml`, so the example
    file cannot accumulate variables nothing reads."""
    compose_defaults = _compose_var_defaults()
    env_example_values = _env_example_values()

    orphaned = [
        name
        for name in env_example_values
        if name not in compose_defaults and name not in ALLOWLIST_ENV_EXAMPLE_ONLY
    ]
    assert not orphaned, (
        ".env.example declares variable(s) docker-compose.yml never interpolates: "
        + ", ".join(sorted(orphaned))
    )


def test_env_example_contains_no_freshly_generated_secret():
    """T-06-11 / ASVS L1 V14: every value in `.env.example` is either a
    known-fake demo credential already present inline in docker-compose.yml
    or an empty default -- never a freshly-generated-looking secret."""
    known_fake_values = {
        "odyssey",
        "admin",
        "viewer",
        "dev-only-demo-secret-change-me",
        "dev-only-webhook-secret-change-me",
        "true",
        "8",
        "60",
        "5433",
        "6380",
        "8080",
    }
    env_example_values = _env_example_values()
    for name, value in env_example_values.items():
        assert value == "" or value in known_fake_values, (
            f".env.example's {name}={value!r} is not a known-fake demo credential or an empty "
            "default -- looks like it could be a real secret"
        )
