"""Job-control REST tests (API-01/API-02): `POST /jobs` (idempotent
submission via `dispatch()`), `GET /jobs/{id}` (live status + counts that
must equal `count_by_status()` exactly, D-27), and `GET /jobs` (paginated
run-history list).

Mirrors `tests/test_reaper.py`'s `requires_postgres` shape (04-PATTERNS.md
Test Patterns) -- `_seed_job`/`_seed_work_item` helpers via `db.cursor()` +
`db.commit()` -- extended with `requires_redis` since `POST /jobs` exercises
`dispatch()`'s SETNX idempotency reservation + `XADD` onto `jobs:discover`
(mirrors `tests/test_stream_dispatch.py`'s `_clean_redis` autouse fixture, so
a prior test run's idempotency key never causes a false dedup here).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jwt
import pytest

from src.api.deps import JWT_ALGORITHM, JWT_SECRET
from src.queue.dispatch import STREAM
from src.queue.finalize import count_by_status

pytestmark = [pytest.mark.requires_postgres, pytest.mark.requires_redis]


@pytest.fixture(autouse=True)
def _clean_redis(redis_client):
    """Stream + idempotency keys this module's tests touch, before and after."""
    redis_client.delete(STREAM)
    idem_keys = redis_client.keys("idem:*")
    if idem_keys:
        redis_client.delete(*idem_keys)
    yield
    redis_client.delete(STREAM)
    idem_keys = redis_client.keys("idem:*")
    if idem_keys:
        redis_client.delete(*idem_keys)


def _admin_token() -> str:
    payload = {
        "sub": "admin",
        "role": "admin",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=60),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_job(db, source="odyssey", date_from="01/01/2026", date_to="01/31/2026"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to) VALUES (%s, %s, %s) RETURNING id",
            (source, date_from, date_to),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id, status="pending"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id, status) VALUES (%s, %s, %s) RETURNING id",
            (job_id, case_id, status),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    return item_id


def _seed_job_run(db, job_id, engine="odyssey"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO job_runs (engine, started_at, finished_at, duration_seconds, "
            "cases_found, job_id) VALUES (%s, now(), now(), 1.5, 3, %s)",
            (engine, job_id),
        )
    db.commit()


def _seed_job_run_with_completeness(
    db,
    job_id,
    *,
    cases=None,
    case_number=None,
    filing_date=None,
    name=None,
    role=None,
    address=None,
    engine="odyssey",
):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO job_runs (engine, started_at, finished_at, job_id, "
            "completeness_cases, completeness_case_number, completeness_filing_date, "
            "completeness_name, completeness_role, completeness_address) "
            "VALUES (%s, now(), now(), %s, %s, %s, %s, %s, %s, %s)",
            (engine, job_id, cases, case_number, filing_date, name, role, address),
        )
    db.commit()


# -- POST /jobs (API-01) -----------------------------------------------------


def test_post_jobs_returns_job_id(api_client, pg_pool):
    token = _admin_token()

    response = api_client.post(
        "/jobs",
        json={"source": "odyssey", "date_from": "01/01/2026", "date_to": "01/31/2026"},
        headers=_auth_headers(token),
    )

    assert response.status_code == 200
    job_id = response.json()["job_id"]
    assert isinstance(job_id, int)

    with pg_pool.connection() as conn:
        row = conn.execute("SELECT id FROM jobs WHERE id = %(id)s", {"id": job_id}).fetchone()
    assert row is not None


def test_post_jobs_duplicate_submission_returns_same_job_id_no_second_row(api_client, pg_pool):
    token = _admin_token()
    body = {"source": "odyssey", "date_from": "02/01/2026", "date_to": "02/28/2026"}

    first = api_client.post("/jobs", json=body, headers=_auth_headers(token))
    second = api_client.post("/jobs", json=body, headers=_auth_headers(token))

    assert first.status_code == second.status_code == 200
    assert first.json()["job_id"] == second.json()["job_id"]

    with pg_pool.connection() as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE source = %(source)s "
            "AND date_from = %(date_from)s AND date_to = %(date_to)s",
            {"source": body["source"], "date_from": body["date_from"], "date_to": body["date_to"]},
        ).fetchone()
    assert count == 1


# -- GET /jobs/{id} (API-02, D-27) -------------------------------------------


def test_get_job_counts_match_count_by_status(api_client, db, pg_pool):
    token = _admin_token()
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "CID-1", status="pending")
    _seed_work_item(db, job_id, "CID-2", status="claimed")
    _seed_work_item(db, job_id, "CID-3", status="done")
    _seed_work_item(db, job_id, "CID-4", status="failed")

    response = api_client.get(f"/jobs/{job_id}", headers=_auth_headers(token))

    assert response.status_code == 200
    body = response.json()
    assert body["job_id"] == job_id
    assert body["counts"] == count_by_status(pg_pool, job_id)
    assert body["counts"] == {"pending": 1, "claimed": 1, "done": 1, "failed": 1}


def test_get_job_zero_work_items_returns_all_zero_counts(api_client, db):
    token = _admin_token()
    job_id = _seed_job(db)

    response = api_client.get(f"/jobs/{job_id}", headers=_auth_headers(token))

    assert response.status_code == 200
    assert response.json()["counts"] == {"pending": 0, "claimed": 0, "done": 0, "failed": 0}


def test_get_job_unknown_id_returns_404(api_client, db):
    token = _admin_token()

    response = api_client.get("/jobs/999999999", headers=_auth_headers(token))

    assert response.status_code == 404


# -- GET /jobs/{id} completeness (D-24, 11-05-PLAN.md Task 2) ---------------


def test_get_job_completeness_populated_object_in_field_order(api_client, db):
    token = _admin_token()
    job_id = _seed_job(db)
    _seed_job_run_with_completeness(
        db,
        job_id,
        cases=4,
        case_number=1.0,
        filing_date=0.75,
        name=1.0,
        role=1.0,
        address=0.5,
    )

    response = api_client.get(f"/jobs/{job_id}", headers=_auth_headers(token))

    assert response.status_code == 200
    body = response.json()
    completeness = body["completeness"]
    assert completeness is not None
    assert isinstance(completeness["cases"], int)
    assert completeness["cases"] == 4
    assert list(completeness.keys()) == [
        "cases",
        "case_number",
        "filing_date",
        "name",
        "role",
        "address",
    ]
    assert completeness == {
        "cases": 4,
        "case_number": 1.0,
        "filing_date": 0.75,
        "name": 1.0,
        "role": 1.0,
        "address": 0.5,
    }


def test_get_job_completeness_null_when_no_job_runs_row_yet(api_client, db):
    token = _admin_token()
    job_id = _seed_job(db)  # still running -- no job_runs row at all

    response = api_client.get(f"/jobs/{job_id}", headers=_auth_headers(token))

    assert response.status_code == 200
    assert response.json()["completeness"] is None


def test_get_job_completeness_null_when_job_runs_row_predates_migration(api_client, db):
    token = _admin_token()
    job_id = _seed_job(db)
    _seed_job_run(db, job_id)  # pre-migration shape: NULL completeness_cases

    response = api_client.get(f"/jobs/{job_id}", headers=_auth_headers(token))

    assert response.status_code == 200
    assert response.json()["completeness"] is None


def test_get_job_completeness_zero_cases_distinguishable_from_all_zero_ratios(api_client, db):
    """UAT-SPEC backstop: cases=0/ratios=null (nothing measured) must be
    JSON-distinguishable from cases=N/ratios=0.0 (measured, all absent)."""
    token = _admin_token()

    zero_case_job = _seed_job(db, source="odyssey-zero-cases")
    _seed_job_run_with_completeness(db, zero_case_job, cases=0)

    zero_ratio_job = _seed_job(db, source="odyssey-zero-ratios")
    _seed_job_run_with_completeness(
        db,
        zero_ratio_job,
        cases=2,
        case_number=1.0,
        filing_date=0.0,
        name=0.0,
        role=0.0,
        address=0.0,
    )

    zero_case_response = api_client.get(f"/jobs/{zero_case_job}", headers=_auth_headers(token))
    zero_ratio_response = api_client.get(f"/jobs/{zero_ratio_job}", headers=_auth_headers(token))

    zero_case_completeness = zero_case_response.json()["completeness"]
    zero_ratio_completeness = zero_ratio_response.json()["completeness"]

    assert zero_case_completeness["cases"] == 0
    assert zero_case_completeness["case_number"] is None
    assert zero_case_completeness["filing_date"] is None
    assert zero_case_completeness["name"] is None
    assert zero_case_completeness["role"] is None
    assert zero_case_completeness["address"] is None

    assert zero_ratio_completeness["cases"] == 2
    assert zero_ratio_completeness["case_number"] == 1.0
    assert zero_ratio_completeness["filing_date"] == 0.0
    assert zero_ratio_completeness["name"] == 0.0
    assert zero_ratio_completeness["role"] == 0.0
    assert zero_ratio_completeness["address"] == 0.0

    assert zero_case_completeness != zero_ratio_completeness


def test_get_job_completeness_route_still_requires_authentication(api_client, db):
    job_id = _seed_job(db)
    _seed_job_run_with_completeness(db, job_id, cases=1, case_number=1.0)

    response = api_client.get(f"/jobs/{job_id}")

    assert response.status_code == 401


# -- GET /jobs (API-02, D-27 run history) ------------------------------------


def test_get_jobs_run_history_paginates(api_client, db):
    token = _admin_token()
    job_ids = [_seed_job(db, source=f"odyssey-{i}") for i in range(3)]
    _seed_job_run(db, job_ids[-1])

    response = api_client.get("/jobs?limit=2&offset=0", headers=_auth_headers(token))

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert body["limit"] == 2
    assert body["offset"] == 0
    assert len(body["items"]) == 2
    # Deterministic order: submitted_at DESC, id DESC -- most-recently-seeded first.
    assert body["items"][0]["job_id"] == job_ids[-1]
    assert body["items"][1]["job_id"] == job_ids[-2]
    assert body["items"][0]["engine"] == "odyssey"
    assert body["items"][0]["cases_found"] == 3

    second_page = api_client.get("/jobs?limit=2&offset=2", headers=_auth_headers(token))
    assert second_page.status_code == 200
    second_body = second_page.json()
    assert len(second_body["items"]) == 1
    assert second_body["items"][0]["job_id"] == job_ids[0]


# -- 05-REVIEW.md WR-04: limit/offset lacked ge bounds -- a negative value ---
# -- reached Postgres unvalidated and surfaced as an unhandled 500. ----------


def test_get_jobs_negative_offset_returns_422_not_500(api_client, db):
    token = _admin_token()

    response = api_client.get("/jobs", params={"offset": -1}, headers=_auth_headers(token))

    assert response.status_code == 422


def test_get_jobs_limit_out_of_bounds_returns_422(api_client, db):
    token = _admin_token()

    too_small = api_client.get("/jobs", params={"limit": 0}, headers=_auth_headers(token))
    assert too_small.status_code == 422

    too_large = api_client.get("/jobs", params={"limit": 500}, headers=_auth_headers(token))
    assert too_large.status_code == 422
