"""Structural gate for OPS-06 / D-29's compose profile-gating guarantee.

Infra-free: `yaml.safe_load` over `docker-compose.yml`'s own text, no Docker
daemon required (mirrors `tests/test_env_example_matches_compose.py`'s
static style). This module's whole job is to fail the moment either half of
OPS-06's guarantee erodes: (1) the Playwright-bearing service loses its
`profiles: [playwright]` tag, (2) a default (non-profiled) service grows a
build/depends_on edge back to it, or (3) the lean root Dockerfile acquires
the dev extra or a browser install.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).parent.parent
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"
ROOT_DOCKERFILE_PATH = REPO_ROOT / "Dockerfile"
PLAYWRIGHT_DOCKERFILE_NAME = "Dockerfile.playwright"


def _load_compose() -> dict:
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def _service_dockerfile(service: dict) -> str | None:
    """The `dockerfile:` a service's own `build:` resolves to.

    A bare `build: .` (or any string form) resolves to the default
    `Dockerfile` in that build context, never `Dockerfile.playwright` -- so
    only the dict form (`build: {context: ..., dockerfile: ...}`) can ever
    reference the playwright build, and this returns `None` for anything
    else (including services with no `build:` key at all, e.g. postgres/
    redis's public images).
    """
    build = service.get("build")
    if isinstance(build, dict):
        return build.get("dockerfile")
    return None


def _find_playwright_service(services: dict) -> tuple[str, dict]:
    for name, service in services.items():
        if _service_dockerfile(service) == PLAYWRIGHT_DOCKERFILE_NAME:
            return name, service
    raise AssertionError(
        f"no service in docker-compose.yml builds from {PLAYWRIGHT_DOCKERFILE_NAME!r} -- "
        "expected exactly one (the browser-driven benchmark control group, D-29)"
    )


def test_playwright_service_is_profile_gated():
    services = _load_compose()["services"]
    name, service = _find_playwright_service(services)

    profiles = service.get("profiles")
    assert profiles, (
        f"{name!r} (built from {PLAYWRIGHT_DOCKERFILE_NAME}) declares no `profiles` key -- "
        "a bare `docker compose up` would build/start it (OPS-06)"
    )
    assert "playwright" in profiles, (
        f"{name!r}'s profiles {profiles!r} do not include 'playwright'"
    )


def test_no_default_service_builds_from_or_depends_on_the_playwright_service():
    services = _load_compose()["services"]
    playwright_name, _ = _find_playwright_service(services)

    default_services = {
        name: service for name, service in services.items() if not service.get("profiles")
    }
    assert default_services, "expected at least one non-profiled (default) service"
    assert playwright_name not in default_services, (
        f"{playwright_name!r} has no `profiles` key -- a bare `docker compose up` would "
        "build/start the browser-bearing image (OPS-06)"
    )

    for name, service in default_services.items():
        dockerfile = _service_dockerfile(service)
        assert dockerfile != PLAYWRIGHT_DOCKERFILE_NAME, (
            f"default service {name!r} builds from {PLAYWRIGHT_DOCKERFILE_NAME} -- this "
            "would drag the browser-bearing image into a bare `docker compose up`"
        )
        image = service.get("image", "")
        assert PLAYWRIGHT_DOCKERFILE_NAME not in str(image), (
            f"default service {name!r}'s image references {PLAYWRIGHT_DOCKERFILE_NAME!r}"
        )

        depends_on = service.get("depends_on") or {}
        depends_on_names = depends_on.keys() if isinstance(depends_on, dict) else depends_on
        assert playwright_name not in depends_on_names, (
            f"default service {name!r} depends_on {playwright_name!r} -- a dependency edge "
            "would drag the profile-gated service back into the default project (D-29)"
        )


def test_playwright_service_declares_no_restart_policy():
    services = _load_compose()["services"]
    name, service = _find_playwright_service(services)
    assert "restart" not in service, (
        f"{name!r} declares a restart policy -- it is an on-demand one-shot benchmark "
        "invocation, not a long-lived service (D-32)"
    )


def test_root_dockerfile_never_installs_the_dev_extra_or_a_browser():
    """Region-scoped to the root Dockerfile only -- `Dockerfile.playwright`
    legitimately does both, and must (that is what makes it measurable)."""
    text = ROOT_DOCKERFILE_PATH.read_text(encoding="utf-8")
    assert ".[dev]" not in text, (
        "root Dockerfile installs the dev extra -- Playwright would ship in the lean "
        "image a reviewer runs by default (OPS-06)"
    )
    assert "playwright install" not in text, (
        "root Dockerfile invokes a browser install -- OPS-06's lean-image guarantee is broken"
    )
