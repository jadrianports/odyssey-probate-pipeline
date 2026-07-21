"""UI-06 backend surface tests: `GET /jobs/{job_id}/items` (per-job,
status-filterable work-item read, D-02/D-03/D-04).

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
