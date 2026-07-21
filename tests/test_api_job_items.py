"""UI-06 backend surface tests: `GET /jobs/{job_id}/items` (per-job,
status-filterable work-item read, D-02/D-03/D-04) and
`POST /jobs/{job_id}/items/{item_id}/requeue` (admin-only single-item
requeue, D-05/D-06/D-07).

Mirrors `tests/test_api_jobs.py`'s `requires_postgres` shape (04-PATTERNS.md
Test Patterns) and reuses `tests/test_requeue.py`'s claim/fail-terminal
seeding pattern so `last_error`/`retry_count` are populated exactly as a
real worker failure populates them, not hand-set.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jwt
import pytest

from src.api.deps import JWT_ALGORITHM, JWT_SECRET
from src.queue.claims import claim_next, fail_item_terminal
from src.sources.odyssey.errors import ParserDriftError

pytestmark = pytest.mark.requires_postgres


def _admin_token() -> str:
    payload = {
        "sub": "admin",
        "role": "admin",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=60),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _viewer_token() -> str:
    payload = {
        "sub": "viewer",
        "role": "viewer",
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


def _seed_job_run(db, job_id, engine="odyssey"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO job_runs (engine, started_at, finished_at, duration_seconds, "
            "cases_found, job_id) VALUES (%s, now(), now(), 1.5, 1, %s)",
            (engine, job_id),
        )
    db.commit()


def _seed_work_item(db, job_id, case_id, status="pending"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id, status) VALUES (%s, %s, %s) RETURNING id",
            (job_id, case_id, status),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    return item_id


def _seed_case(db, case_number, case_id):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id) VALUES (%s, %s)",
            (case_number, case_id),
        )
    db.commit()


def _seed_failed_item(db, pg_pool, job_id, case_id):
    """Seed a pending item, then drive it to terminal `failed` via the real
    claim/fail_item_terminal state machine (mirrors tests/test_requeue.py's
    `_seed_failed_item`) so `last_error`/`retry_count` are populated exactly
    as a genuine worker failure populates them.
    """
    item_id = _seed_work_item(db, job_id, case_id, status="pending")
    claimed = claim_next(pg_pool, job_id, worker_id="w1")
    fail_item_terminal(
        pg_pool, item_id, claimed[0].lease_token, ParserDriftError("bad markup", case_id=case_id)
    )
    return item_id


# -- GET /jobs/{job_id}/items (UI-06, D-02/D-03/D-04) ------------------------


def test_list_job_items_returns_joined_case_number_and_filters_by_status(api_client, db, pg_pool):
    token = _viewer_token()
    job_id = _seed_job(db)

    # CID-1 has a matching cases row (an earlier successful run) -- the
    # joined case_number should be surfaced (D-03).
    _seed_case(db, "CASE-001", "CID-1")
    done_item_id = _seed_work_item(db, job_id, "CID-1", status="done")

    # CID-2 has no matching cases row at all -- the failed item, raw
    # case_id fallback (D-03), with last_error/retry_count/requeue_count/
    # claimed_by surfaced verbatim (D-04).
    failed_item_id = _seed_failed_item(db, pg_pool, job_id, "CID-2")

    response = api_client.get(f"/jobs/{job_id}/items", headers=_auth_headers(token))

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["limit"] == 50
    assert body["offset"] == 0
    by_id = {item["id"]: item for item in body["items"]}

    done_item = by_id[done_item_id]
    assert done_item["case_id"] == "CID-1"
    assert done_item["case_number"] == "CASE-001"
    assert done_item["status"] == "done"

    failed_item = by_id[failed_item_id]
    assert failed_item["case_id"] == "CID-2"
    assert failed_item["case_number"] == "CID-2"  # no cases row -- raw CaseID fallback
    assert failed_item["status"] == "failed"
    assert "bad markup" in failed_item["last_error"]
    assert failed_item["retry_count"] >= 0
    assert failed_item["requeue_count"] == 0
    assert failed_item["claimed_by"] is None  # cleared on terminal failure

    # status filter -- only the failed item.
    filtered = api_client.get(
        f"/jobs/{job_id}/items", params={"status": "failed"}, headers=_auth_headers(token)
    )
    assert filtered.status_code == 200
    filtered_body = filtered.json()
    assert filtered_body["total"] == 1
    assert filtered_body["items"][0]["id"] == failed_item_id


def test_list_job_items_empty_job_returns_zero_total(api_client, db):
    token = _viewer_token()
    job_id = _seed_job(db)

    response = api_client.get(f"/jobs/{job_id}/items", headers=_auth_headers(token))

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["total"] == 0


# -- 05-REVIEW.md WR-04: limit/offset lacked ge bounds -- a negative value ---
# -- reached Postgres unvalidated and surfaced as an unhandled 500. ----------


def test_list_job_items_negative_offset_returns_422_not_500(api_client, db):
    token = _viewer_token()
    job_id = _seed_job(db)

    response = api_client.get(
        f"/jobs/{job_id}/items", params={"offset": -1}, headers=_auth_headers(token)
    )

    assert response.status_code == 422


def test_list_job_items_limit_out_of_bounds_returns_422(api_client, db):
    token = _viewer_token()
    job_id = _seed_job(db)

    too_small = api_client.get(
        f"/jobs/{job_id}/items", params={"limit": 0}, headers=_auth_headers(token)
    )
    assert too_small.status_code == 422

    too_large = api_client.get(
        f"/jobs/{job_id}/items", params={"limit": 500}, headers=_auth_headers(token)
    )
    assert too_large.status_code == 422


# -- POST /jobs/{job_id}/items/{item_id}/requeue (UI-06, D-05/D-06/D-07) -----


def test_requeue_happy_path_flips_item_to_pending(api_client, db, pg_pool):
    admin_token = _admin_token()
    job_id = _seed_job(db)
    item_id = _seed_failed_item(db, pg_pool, job_id, "CID-3")

    response = api_client.post(
        f"/jobs/{job_id}/items/{item_id}/requeue", headers=_auth_headers(admin_token)
    )

    assert response.status_code == 200
    assert response.json() == {"item_id": item_id, "status": "requeued"}
    with pg_pool.connection() as conn:
        (status_after,) = conn.execute(
            "SELECT status FROM work_items WHERE id = %(id)s", {"id": item_id}
        ).fetchone()
    assert status_after == "pending"


def test_requeue_on_claimed_or_absent_item_returns_409_never_500(api_client, db, pg_pool):
    admin_token = _admin_token()
    job_id = _seed_job(db)
    claimed_item_id = _seed_work_item(db, job_id, "CID-4", status="pending")
    claim_next(pg_pool, job_id, worker_id="w1")  # now status='claimed'

    claimed_response = api_client.post(
        f"/jobs/{job_id}/items/{claimed_item_id}/requeue", headers=_auth_headers(admin_token)
    )
    assert claimed_response.status_code == 409

    absent_response = api_client.post(
        f"/jobs/{job_id}/items/9999999/requeue", headers=_auth_headers(admin_token)
    )
    assert absent_response.status_code == 409


def test_requeue_viewer_403_admin_200(api_client, db, pg_pool):
    job_id = _seed_job(db)
    item_id = _seed_failed_item(db, pg_pool, job_id, "CID-5")

    viewer_response = api_client.post(
        f"/jobs/{job_id}/items/{item_id}/requeue", headers=_auth_headers(_viewer_token())
    )
    assert viewer_response.status_code == 403

    admin_response = api_client.post(
        f"/jobs/{job_id}/items/{item_id}/requeue", headers=_auth_headers(_admin_token())
    )
    assert admin_response.status_code == 200


def test_requeue_after_finalize_refreshes_crm_export_without_second_job_run(
    api_client, db, pg_pool
):
    """D-07: a requeue completing on an already-finalized job refreshes
    `crm_export` directly (never re-runs `maybe_finalize()`), so the
    reworked case reaches the CSV export and no second `job_runs` row or
    webhook is produced.
    """
    admin_token = _admin_token()
    job_id = _seed_job(db)
    _seed_job_run(db, job_id)  # simulates the job already having finalized
    item_id = _seed_failed_item(db, pg_pool, job_id, "CID-D07")

    # Simulate the item's rework already landing in the normalized tables
    # (a worker upsert) -- the crm_export MV has not yet been refreshed to
    # pick it up.
    _seed_case(db, "CASE-D07", "CID-D07")
    with pg_pool.connection() as conn:
        (before_count,) = conn.execute(
            "SELECT COUNT(*) FROM crm_export WHERE case_number = %s", ("CASE-D07",)
        ).fetchone()
    assert before_count == 0

    response = api_client.post(
        f"/jobs/{job_id}/items/{item_id}/requeue", headers=_auth_headers(admin_token)
    )
    assert response.status_code == 200

    with pg_pool.connection() as conn:
        (after_count,) = conn.execute(
            "SELECT COUNT(*) FROM crm_export WHERE case_number = %s", ("CASE-D07",)
        ).fetchone()
        (job_run_count,) = conn.execute(
            "SELECT COUNT(*) FROM job_runs WHERE job_id = %(job_id)s", {"job_id": job_id}
        ).fetchone()
    assert after_count == 1
    assert job_run_count == 1  # unchanged -- no second finalize/job_runs row
