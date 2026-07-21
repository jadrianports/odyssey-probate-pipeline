"""Wave-0 smoke test (04-01-PLAN.md): the FastAPI skeleton boots under
`TestClient` and serves its own auto-docs (D-30).

Extended by 04-03-PLAN.md with the `/healthz` (API-09) and `/metrics`
(API-10) coverage: the replay-aware, db-AND-redis-keyed health check
(D-15/D-16/D-17) and the job_runs-derived Prometheus counters (D-13/D-14).
"""

from __future__ import annotations

import pytest
from prometheus_client.parser import text_string_to_metric_families

from src.api import health

pytestmark = [pytest.mark.requires_postgres, pytest.mark.requires_redis]


def test_app_boots_and_serves_docs(api_client):
    docs_response = api_client.get("/docs")
    assert docs_response.status_code == 200

    openapi_response = api_client.get("/openapi.json")
    assert openapi_response.status_code == 200
    assert openapi_response.json()["info"]["title"] == "Odyssey Probate API"


def test_healthz_replay_mode_never_blocks_on_portal(api_client, monkeypatch):
    # REPLAY mode: portal reported "skipped" (D-16), db+redis healthy -> 200.
    # replay_range is present (D-15, Phase 5 05-04) since REPLAY is set.
    monkeypatch.setenv("REPLAY", "true")
    response = api_client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {
        "db": True,
        "redis": True,
        "portal": "skipped",
        "replay_range": {"date_from": "06/01/2026", "date_to": "06/30/2026"},
    }

    # A "down" live portal never flips the status code (D-15) -- db+redis
    # still up, portal down, status stays 200. REPLAY unset -> no replay_range.
    monkeypatch.delenv("REPLAY", raising=False)
    monkeypatch.setattr(health, "_check_portal_live", lambda: "down")
    response = api_client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"db": True, "redis": True, "portal": "down"}

    # Redis down -> 503; the body still carries all three keys (D-17), and no
    # replay_range since REPLAY is unset in this branch.
    monkeypatch.setattr(health, "_check_redis", lambda redis_client: False)
    response = api_client.get("/healthz")
    assert response.status_code == 503
    body = response.json()
    assert set(body.keys()) == {"db", "redis", "portal"}
    assert body["redis"] is False
    assert body["db"] is True


def test_healthz_replay_range_present_only_under_replay(api_client, monkeypatch):
    """Phase 5 05-04-PLAN.md Task 1 (D-15): replay_range appears with MM/DD/YYYY
    date_from/date_to matching the committed happy_path fixture set's real
    end-to-end-replayable range when REPLAY is set, and is absent otherwise --
    regardless of db/redis health, since it never affects the status code."""
    monkeypatch.setenv("REPLAY", "true")
    response = api_client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["replay_range"] == {"date_from": "06/01/2026", "date_to": "06/30/2026"}

    monkeypatch.delenv("REPLAY", raising=False)
    response = api_client.get("/healthz")
    assert response.status_code == 200
    assert "replay_range" not in response.json()


def _metric_values(metrics_text: str) -> dict[str, float]:
    values: dict[str, float] = {}
    for family in text_string_to_metric_families(metrics_text):
        for sample in family.samples:
            values[sample.name] = sample.value
    return values


def _seed_job_run(db, *, cases_found: int, parse_failures: int, degraded: bool) -> None:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO job_runs (engine, started_at, finished_at, cases_found, "
            "parse_failures, degraded) VALUES (%s, now(), now(), %s, %s, %s)",
            ("replay", cases_found, parse_failures, degraded),
        )
    db.commit()


@pytest.mark.requires_postgres
def test_metrics_reflects_job_runs_not_in_process_state(api_client, db):
    _seed_job_run(db, cases_found=10, parse_failures=1, degraded=False)
    _seed_job_run(db, cases_found=5, parse_failures=0, degraded=True)

    response = api_client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]

    values = _metric_values(response.text)
    assert values["cases_parsed_total"] == 15
    assert values["parse_failures_total"] == 1
    assert values["jobs_total"] == 2
    assert values["jobs_degraded_total"] == 1
    assert "parse_failure_rate" not in response.text

    # Add one more degraded row -- the exposed counters must track the
    # fresh Postgres query, proving they are not an in-process accumulator.
    _seed_job_run(db, cases_found=0, parse_failures=0, degraded=True)

    values_after = _metric_values(api_client.get("/metrics").text)
    assert values_after["jobs_total"] == 3
    assert values_after["jobs_degraded_total"] == 2
