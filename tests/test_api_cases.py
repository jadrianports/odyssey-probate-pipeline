"""Case-query surface tests (API-03/API-04): `GET /cases` (filters +
offset/limit pagination over normalized `cases`/`parties`/`work_items`) and
`GET /cases.csv` (byte-identical CRM CSV, reusing `export_crm_csv`).

Mirrors `tests/test_api_jobs.py`'s `requires_postgres` shape (04-PATTERNS.md
Test Patterns) -- seed helpers via `db.cursor()`/`db.commit()`. Both routes
require only `get_current_user` (any authenticated role reads, D-03) -- no
RBAC gate to exercise here, so a single viewer token covers both tests.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jwt
import pytest

from src.api.deps import JWT_ALGORITHM, JWT_SECRET
from src.data.refresh import refresh_crm_export
from src.export.csv_writer import export_crm_csv

pytestmark = pytest.mark.requires_postgres

# Pinned so a real calendar-month rollover between the endpoint call and the
# export_crm_csv() comparison call can never break byte-parity (mirrors
# tests/test_csv_golden.py's own DATE_PULLED-pinning rationale).
_PINNED_DATE_PULLED = "07/2026"


def _viewer_token() -> str:
    payload = {
        "sub": "viewer",
        "role": "viewer",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=60),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_case(db, case_number, case_id, filing_date, case_status, case_type="Probate"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id, filing_date, case_type, case_status) "
            "VALUES (%s, %s, %s, %s, %s)",
            (case_number, case_id, filing_date, case_type, case_status),
        )
    db.commit()


def _seed_party(db, case_number, ordinal, role, name, address=None):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO parties (case_number, party_ordinal, role, name, address) "
            "VALUES (%s, %s, %s, %s, %s)",
            (case_number, ordinal, role, name, address),
        )
    db.commit()


def _seed_job(db, source="odyssey"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to) VALUES (%s, %s, %s) RETURNING id",
            (source, "01/01/2026", "01/31/2026"),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id, item_status):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id, status) VALUES (%s, %s, %s)",
            (job_id, case_id, item_status),
        )
    db.commit()


# -- GET /cases (API-03, D-25/D-26) ------------------------------------------


def test_get_cases_filters_and_paginates(api_client, db):
    token = _viewer_token()

    _seed_case(db, "CASE-001", "CID-001", "01/15/2026", "Open")
    _seed_party(db, "CASE-001", 0, "Applicant", "John SMITH")

    _seed_case(db, "CASE-002", "CID-002", "02/15/2026", "Closed")
    _seed_party(db, "CASE-002", 0, "Applicant", "Jane Doe")
    job_id = _seed_job(db)
    _seed_work_item(db, job_id, "CID-002", "failed")

    _seed_case(db, "CASE-003", "CID-003", "03/15/2026", "Open")
    _seed_party(db, "CASE-003", 0, "Applicant", "Bob Jones")

    # No filing_date at all -- must never blow up the date-range guard.
    _seed_case(db, "CASE-004", "CID-004", None, "Open")

    # No filters -- every seeded case comes back, newest (highest id) first.
    response = api_client.get("/cases", headers=_auth_headers(token))
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 4
    assert body["limit"] == 50
    assert body["offset"] == 0
    assert [item["case_number"] for item in body["items"]] == [
        "CASE-004", "CASE-003", "CASE-002", "CASE-001",
    ]

    # Date-filed range -- only CASE-002 falls inside February 2026; the
    # NULL-filing_date CASE-004 must not raise and must not match.
    response = api_client.get(
        "/cases",
        params={"date_from": "02/01/2026", "date_to": "02/28/2026"},
        headers=_auth_headers(token),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["case_number"] == "CASE-002"

    # Status filter.
    response = api_client.get(
        "/cases", params={"status": "Closed"}, headers=_auth_headers(token)
    )
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["case_number"] == "CASE-002"

    # Degraded filter -- only CASE-002 has a failed work_item.
    response = api_client.get(
        "/cases", params={"degraded": "true"}, headers=_auth_headers(token)
    )
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["case_number"] == "CASE-002"

    # Free-text name search across parties.
    response = api_client.get(
        "/cases", params={"q": "SMITH"}, headers=_auth_headers(token)
    )
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["case_number"] == "CASE-001"

    # A filter matching nothing -- empty items, total 0, still HTTP 200.
    response = api_client.get(
        "/cases", params={"q": "NO-SUCH-NAME"}, headers=_auth_headers(token)
    )
    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["total"] == 0

    # limit/offset pagination with a total reflecting the unfiltered count.
    response = api_client.get(
        "/cases", params={"limit": 2, "offset": 0}, headers=_auth_headers(token)
    )
    body = response.json()
    assert body["total"] == 4
    assert body["limit"] == 2
    assert body["offset"] == 0
    assert [item["case_number"] for item in body["items"]] == ["CASE-004", "CASE-003"]

    response = api_client.get(
        "/cases", params={"limit": 2, "offset": 2}, headers=_auth_headers(token)
    )
    body = response.json()
    assert body["total"] == 4
    assert [item["case_number"] for item in body["items"]] == ["CASE-002", "CASE-001"]


# -- GET /cases.csv (API-04, D-24) -------------------------------------------


def test_cases_csv_matches_export_crm_csv(api_client, db, pg_pool, tmp_path, monkeypatch):
    _seed_case(db, "CASE-100", "CID-100", "05/01/2026", "Open")
    _seed_party(
        db, "CASE-100", 0, "Decedent", "Mary Public",
        address="123 Main St, Conroe, TX 77301",
    )
    _seed_party(
        db, "CASE-100", 1, "Applicant", "John Public",
        address="456 Oak St, Conroe, TX 77301",
    )

    assert refresh_crm_export(pg_pool) is True

    # Pin datetime.now() as seen by src.api.cases so the endpoint's own
    # date_pulled matches export_crm_csv()'s pinned DATE_PULLED below
    # exactly -- a real calendar-month rollover between the two calls must
    # never break this byte-parity assertion.
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, tzinfo=tz)

    monkeypatch.setattr("src.api.cases.datetime", _FrozenDatetime)

    token = _viewer_token()
    response = api_client.get("/cases.csv", headers=_auth_headers(token))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == "attachment; filename=cases.csv"

    out_path = tmp_path / "expected.csv"
    export_crm_csv(pg_pool, out_path, date_pulled=_PINNED_DATE_PULLED)
    expected_bytes = out_path.read_bytes()

    assert response.content == expected_bytes
