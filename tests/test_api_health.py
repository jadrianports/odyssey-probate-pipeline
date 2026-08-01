"""Wave-0 smoke test (04-01-PLAN.md): the FastAPI skeleton boots under
`TestClient` and serves its own auto-docs (D-30).

Extended by 04-03-PLAN.md with the `/healthz` (API-09) and `/metrics`
(API-10) coverage: the replay-aware, db-AND-redis-keyed health check
(D-15/D-16/D-17) and the job_runs-derived Prometheus counters (D-13/D-14).

Extended by 11-05-PLAN.md Task 1 with the `case_field_completeness_ratio`
gauge family coverage (D-23): five field-labelled gauges from the most
recent finalized run, omitted entirely when the denominator is NULL or 0.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from prometheus_client.parser import text_string_to_metric_families

from src.api import health
from src.sources.odyssey.contract import CRM_LOAD_BEARING_FIELDS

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


# -- case_field_completeness_ratio (D-23, 11-05-PLAN.md Task 1) -------------

# Deterministic "most recent" ordering by explicit finished_at rather than
# clock-dependent insertion order -- each seeded row gets its own offset
# from a fixed anchor.
_ANCHOR = datetime(2026, 6, 1, tzinfo=timezone.utc)

# Matches a single completeness sample line by field label + value, so the
# TYPE-line and per-sample assertions below read the exposition line by
# line (not substring-in-blob), making a `# TYPE ... gauge` check unambiguous.
_COMPLETENESS_SAMPLE_RE = re.compile(
    r'^case_field_completeness_ratio\{field="([^"]+)"\}\s+([0-9.eE+-]+)$'
)


def _seed_completeness_run(
    db,
    *,
    finished_at,
    cases=None,
    case_number=None,
    filing_date=None,
    name=None,
    role=None,
    address=None,
    cases_found=0,
    parse_failures=0,
    degraded=False,
):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO job_runs (engine, started_at, finished_at, cases_found, "
            "parse_failures, degraded, completeness_cases, completeness_case_number, "
            "completeness_filing_date, completeness_name, completeness_role, "
            "completeness_address) VALUES (%s, now(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                "replay",
                finished_at,
                cases_found,
                parse_failures,
                degraded,
                cases,
                case_number,
                filing_date,
                name,
                role,
                address,
            ),
        )
    db.commit()


def _completeness_lines(metrics_text: str) -> list[str]:
    return [line for line in metrics_text.splitlines() if "case_field_completeness_ratio" in line]


def _completeness_samples(metrics_text: str) -> list[tuple[str, float]]:
    samples = []
    for line in metrics_text.splitlines():
        match = _COMPLETENESS_SAMPLE_RE.match(line)
        if match:
            samples.append((match.group(1), float(match.group(2))))
    return samples


def test_metrics_completeness_gauge_family_for_finalized_run(api_client, db):
    _seed_completeness_run(
        db,
        finished_at=_ANCHOR,
        cases=10,
        case_number=1.0,
        filing_date=0.9,
        name=0.8,
        role=0.7,
        address=0.6,
    )

    response = api_client.get("/metrics")
    assert response.status_code == 200
    lines = response.text.splitlines()

    assert "# TYPE case_field_completeness_ratio gauge" in lines
    assert "# TYPE case_field_completeness_ratio counter" not in lines

    samples = _completeness_samples(response.text)
    assert len(samples) == 5
    assert tuple(field for field, _ in samples) == CRM_LOAD_BEARING_FIELDS
    assert tuple(field for field, _ in samples) == (
        "case_number",
        "filing_date",
        "name",
        "role",
        "address",
    )
    assert [value for _, value in samples] == [1.0, 0.9, 0.8, 0.7, 0.6]


def test_metrics_completeness_omitted_when_denominator_null(api_client, db):
    # Pre-migration row: completeness_cases and all five ratios are SQL
    # NULL (never measured), exactly the shape of the two real Phase 10
    # harvest runs -- must never read as zero.
    _seed_completeness_run(db, finished_at=_ANCHOR, cases_found=5, parse_failures=1)

    response = api_client.get("/metrics")
    assert response.status_code == 200
    assert _completeness_lines(response.text) == []

    values = _metric_values(response.text)
    assert values["cases_parsed_total"] == 5
    assert values["parse_failures_total"] == 1


def test_metrics_completeness_omitted_when_denominator_zero(api_client, db):
    # Finalized with zero done cases -- "nothing to measure", stored as
    # completeness_cases=0 and NULL ratios (never 0.0000, per migration
    # 0009's header). Distinct from "never measured" but omitted the same way.
    _seed_completeness_run(db, finished_at=_ANCHOR, cases=0)

    response = api_client.get("/metrics")
    assert response.status_code == 200
    assert _completeness_lines(response.text) == []


def test_metrics_completeness_individual_null_ratio_omits_only_that_field(api_client, db):
    _seed_completeness_run(
        db,
        finished_at=_ANCHOR,
        cases=3,
        case_number=1.0,
        filing_date=None,  # one field genuinely absent on every case this run
        name=0.6667,
        role=1.0,
        address=0.3333,
    )

    response = api_client.get("/metrics")
    samples = _completeness_samples(response.text)
    fields = [field for field, _ in samples]

    assert len(samples) == 4
    assert "filing_date" not in fields
    assert fields == ["case_number", "name", "role", "address"]


def test_metrics_completeness_omitted_with_empty_job_runs_table(api_client, db):
    response = api_client.get("/metrics")
    assert response.status_code == 200
    assert _completeness_lines(response.text) == []

    values = _metric_values(response.text)
    assert values["cases_parsed_total"] == 0
    assert values["parse_failures_total"] == 0
    assert values["jobs_total"] == 0
    assert values["jobs_degraded_total"] == 0


def test_metrics_completeness_uses_most_recent_finished_at_not_insertion_order(api_client, db):
    # Older row (inserted first) carries real measured ratios; the newest
    # row (inserted second, later finished_at) is a pre-migration-shaped
    # NULL row -- "most recent" must mean finished_at, not insertion order.
    older = _ANCHOR
    newer = _ANCHOR + timedelta(days=1)

    _seed_completeness_run(db, finished_at=older, cases=4, case_number=1.0)
    _seed_completeness_run(db, finished_at=newer)  # NULL denominator, most recent

    response = api_client.get("/metrics")
    assert _completeness_lines(response.text) == []
