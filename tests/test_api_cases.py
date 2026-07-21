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


def test_get_cases_returns_decedent_name_inline(api_client, db):
    token = _viewer_token()

    _seed_case(db, "CASE-010", "CID-010", "01/15/2026", "Open")
    _seed_party(db, "CASE-010", 0, "Applicant", "John Applicant")
    _seed_party(db, "CASE-010", 1, "Decedent", "Mary Decedent")

    # No decedent party at all -- must return null, not raise.
    _seed_case(db, "CASE-011", "CID-011", "01/16/2026", "Open")
    _seed_party(db, "CASE-011", 0, "Applicant", "Jane Applicant")

    response = api_client.get("/cases", headers=_auth_headers(token))
    assert response.status_code == 200
    by_case = {item["case_number"]: item["decedent_name"] for item in response.json()["items"]}
    assert by_case["CASE-010"] == "Mary Decedent"
    assert by_case["CASE-011"] is None


def test_get_cases_sort_allowlist_columns_asc_and_desc(api_client, db):
    token = _viewer_token()

    _seed_case(db, "CASE-020", "CID-020", "01/15/2026", "Closed")
    _seed_party(db, "CASE-020", 0, "Decedent", "Zed Decedent")
    _seed_case(db, "CASE-021", "CID-021", "02/15/2026", "Open")
    _seed_party(db, "CASE-021", 0, "Decedent", "Amy Decedent")

    # case_number ascending.
    response = api_client.get(
        "/cases", params={"sort": "case_number", "order": "asc"}, headers=_auth_headers(token)
    )
    assert [item["case_number"] for item in response.json()["items"]] == [
        "CASE-020", "CASE-021",
    ]

    # case_number descending.
    response = api_client.get(
        "/cases", params={"sort": "case_number", "order": "desc"}, headers=_auth_headers(token)
    )
    assert [item["case_number"] for item in response.json()["items"]] == [
        "CASE-021", "CASE-020",
    ]

    # case_status ascending ("Closed" < "Open" lexically).
    response = api_client.get(
        "/cases", params={"sort": "case_status", "order": "asc"}, headers=_auth_headers(token)
    )
    assert [item["case_number"] for item in response.json()["items"]] == [
        "CASE-020", "CASE-021",
    ]

    # decedent_name ascending ("Amy" < "Zed").
    response = api_client.get(
        "/cases", params={"sort": "decedent_name", "order": "asc"}, headers=_auth_headers(token)
    )
    assert [item["case_number"] for item in response.json()["items"]] == [
        "CASE-021", "CASE-020",
    ]


def test_get_cases_filing_date_sorts_chronologically_not_lexically(api_client, db):
    token = _viewer_token()

    # Lexical (string) order would put "01/01/2026" before "12/01/2025"
    # (comparing the leading "0" vs "1" character), but "12/01/2025"
    # (Dec 2025) is chronologically EARLIER than "01/01/2026" (Jan 2026) --
    # exactly the divergence D-12 exists to guard against.
    _seed_case(db, "CASE-030", "CID-030", "01/01/2026", "Open")
    _seed_case(db, "CASE-031", "CID-031", "12/01/2025", "Open")

    response = api_client.get(
        "/cases",
        params={"sort": "filing_date", "order": "asc"},
        headers=_auth_headers(token),
    )
    assert response.status_code == 200
    assert [item["case_number"] for item in response.json()["items"]] == [
        "CASE-031", "CASE-030",
    ]

    response = api_client.get(
        "/cases",
        params={"sort": "filing_date", "order": "desc"},
        headers=_auth_headers(token),
    )
    assert [item["case_number"] for item in response.json()["items"]] == [
        "CASE-030", "CASE-031",
    ]


def test_get_cases_bogus_sort_falls_back_to_default_order_never_injects(api_client, db):
    token = _viewer_token()

    _seed_case(db, "CASE-040", "CID-040", "01/15/2026", "Open")
    _seed_case(db, "CASE-041", "CID-041", "02/15/2026", "Open")

    # Adversarial: a SQL-fragment-shaped ?sort= value must never reach SQL --
    # it falls back to the default ORDER BY c.id DESC and returns rows
    # unharmed rather than erroring or injecting (V5, T-05-01).
    response = api_client.get(
        "/cases",
        params={"sort": "case_number; DROP TABLE cases;--", "order": "asc; SELECT 1"},
        headers=_auth_headers(token),
    )
    assert response.status_code == 200
    body = response.json()
    # Default order is c.id DESC -- most-recently-inserted first, same as
    # the unfiltered/unsorted baseline in test_get_cases_filters_and_paginates.
    assert [item["case_number"] for item in body["items"]] == ["CASE-041", "CASE-040"]

    # A bogus column falls back to c.id, but a recognized order still
    # applies to that fallback column -- order=asc means c.id ASC (oldest,
    # i.e. lowest id, first).
    response = api_client.get(
        "/cases", params={"sort": "not_a_real_column", "order": "asc"}, headers=_auth_headers(token)
    )
    assert response.status_code == 200
    assert [item["case_number"] for item in response.json()["items"]] == [
        "CASE-040", "CASE-041",
    ]


# -- 05-REVIEW.md WR-04: limit/offset lacked ge bounds -- a negative value ---
# -- reached Postgres unvalidated and surfaced as an unhandled 500. ----------


def test_get_cases_negative_offset_returns_422_not_500(api_client, db):
    token = _viewer_token()

    response = api_client.get("/cases", params={"offset": -1}, headers=_auth_headers(token))

    assert response.status_code == 422


def test_get_cases_limit_out_of_bounds_returns_422(api_client, db):
    token = _viewer_token()

    too_small = api_client.get("/cases", params={"limit": 0}, headers=_auth_headers(token))
    assert too_small.status_code == 422

    too_large = api_client.get("/cases", params={"limit": 500}, headers=_auth_headers(token))
    assert too_large.status_code == 422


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


def test_cases_csv_filters_reduce_rows_but_keep_headers_and_row_format(
    api_client, db, pg_pool, monkeypatch
):
    _seed_case(db, "CASE-200", "CID-200", "05/01/2026", "Open")
    _seed_party(
        db, "CASE-200", 0, "Decedent", "Mary Open",
        address="123 Main St, Conroe, TX 77301",
    )
    _seed_case(db, "CASE-201", "CID-201", "05/02/2026", "Closed")
    _seed_party(
        db, "CASE-201", 0, "Decedent", "Sam Closed",
        address="456 Oak St, Conroe, TX 77301",
    )

    assert refresh_crm_export(pg_pool) is True

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, tzinfo=tz)

    monkeypatch.setattr("src.api.cases.datetime", _FrozenDatetime)

    token = _viewer_token()

    unfiltered = api_client.get("/cases.csv", headers=_auth_headers(token))
    assert unfiltered.status_code == 200
    unfiltered_lines = unfiltered.content.decode("utf-8").splitlines()
    assert len(unfiltered_lines) == 3  # header + 2 rows

    filtered = api_client.get(
        "/cases.csv", params={"status": "Closed"}, headers=_auth_headers(token)
    )
    assert filtered.status_code == 200
    filtered_lines = filtered.content.decode("utf-8").splitlines()

    # Identical header row -- filtering never changes column shape.
    assert filtered_lines[0] == unfiltered_lines[0]
    # Fewer rows: only the "Closed" case matches.
    assert len(filtered_lines) == 2  # header + 1 row
    assert "Sam" in filtered_lines[1] and "Closed" in filtered_lines[1]

    # Per-row formatting is unchanged -- the matching row is byte-identical
    # to its counterpart in the unfiltered export (D-13: byte-parity is
    # about row format, not row count).
    assert filtered_lines[1] in unfiltered_lines


def test_cases_csv_q_filter_matches_the_table_row_for_row(
    api_client, db, pg_pool, monkeypatch
):
    """UI-04's promise is that Download CSV exports what the table is showing.

    The two paths used to implement `q` differently -- `GET /cases` matched any
    `parties` row, while the export matched the MV's `decedent_name` column --
    so a case matched by a non-decedent party appeared in the table and was
    silently dropped from the CSV (UAT G-05-5: table showed 4 rows, CSV had 3).
    Pin them together: same filter, same cases, in both directions.
    """
    # A case whose DECEDENT matches the search term.
    _seed_case(db, "CASE-300", "CID-300", "05/01/2026", "Open")
    _seed_party(
        db, "CASE-300", 0, "Decedent", "Ada Dunmore",
        address="123 Main St, Conroe, TX 77301",
    )
    # A case whose APPLICANT matches while its decedent does not -- the shape
    # that diverged.
    _seed_case(db, "CASE-301", "CID-301", "05/02/2026", "Open")
    _seed_party(
        db, "CASE-301", 0, "Decedent", "Bob Northridge",
        address="456 Oak St, Conroe, TX 77301",
    )
    _seed_party(db, "CASE-301", 1, "Applicant", "Cara Dunmore")
    # A case that matches neither.
    _seed_case(db, "CASE-302", "CID-302", "05/03/2026", "Open")
    _seed_party(
        db, "CASE-302", 0, "Decedent", "Dan Ashworth",
        address="789 Elm St, Conroe, TX 77301",
    )

    assert refresh_crm_export(pg_pool) is True

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, tzinfo=tz)

    monkeypatch.setattr("src.api.cases.datetime", _FrozenDatetime)

    token = _viewer_token()

    listed = api_client.get(
        "/cases", params={"q": "Dunmore"}, headers=_auth_headers(token)
    )
    assert listed.status_code == 200
    listed_case_numbers = {item["case_number"] for item in listed.json()["items"]}

    exported = api_client.get(
        "/cases.csv", params={"q": "Dunmore"}, headers=_auth_headers(token)
    )
    assert exported.status_code == 200
    exported_lines = exported.content.decode("utf-8").splitlines()
    exported_case_numbers = {line.split(",")[0] for line in exported_lines[1:]}

    # Both must find the applicant-matched case, not just the decedent-matched
    # one -- and must agree with each other.
    assert listed_case_numbers == {"CASE-300", "CASE-301"}
    assert exported_case_numbers == listed_case_numbers
