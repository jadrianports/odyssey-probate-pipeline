"""Per-job field-completeness snapshot tests (D-21/D-22, CNRY-05).

Covers every bullet in 11-04-PLAN.md's Task 2 `<behavior>` block:
`maybe_finalize` writes a frozen five-field completeness snapshot into its
own `job_runs` row, computed once from the run's own
`work_items` -> `cases` -> `parties` join chain (`_COMPLETENESS_SQL`),
preserving the any-party rule 10-06 fixed for real in
`tools/live_preflight.py::_field_presence`, excluding a done item with no
matching `cases` row from both numerator and denominator, and representing
"nothing to measure" as NULL ratios -- never `0.0000` -- when a job
finalizes with zero done items. One test drives finalize through
`src/queue/consumer.py`'s zero-item discovery path (rather than calling
`maybe_finalize` directly) to prove the "one body, five call sites" claim
for real, not merely assert it.
"""

from __future__ import annotations

import pytest

from src.queue.consumer import run_discovery
from src.queue.finalize import maybe_finalize

pytestmark = pytest.mark.requires_postgres


def _seed_job(db, *, date_from="2026-01-01", date_to="2026-01-31"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to) VALUES (%s, %s, %s) RETURNING id",
            ("odyssey", date_from, date_to),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id, status="done"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id, status) VALUES (%s, %s, %s) RETURNING id",
            (job_id, case_id, status),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    return item_id


def _seed_case(db, case_number, case_id, *, filing_date="01/01/2026"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id, filing_date) VALUES (%s, %s, %s)",
            (case_number, case_id, filing_date),
        )
    db.commit()


def _seed_party(db, case_number, ordinal, *, role="Applicant", name="Jane Doe", address="1 Main St"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO parties (case_number, party_ordinal, role, name, address) "
            "VALUES (%s, %s, %s, %s, %s)",
            (case_number, ordinal, role, name, address),
        )
    db.commit()


def _completeness_row(db, job_id):
    with db.cursor() as cur:
        cur.execute(
            "SELECT completeness_cases, completeness_case_number, completeness_filing_date, "
            "completeness_name, completeness_role, completeness_address "
            "FROM job_runs WHERE job_id = %s",
            (job_id,),
        )
        return cur.fetchone()


def test_all_fields_present_scores_1_0000_across_five_ratios(db, pg_pool):
    job_id = _seed_job(db)
    for n in (1, 2, 3):
        case_number = f"PR-COMPLETE-{n}"
        _seed_case(db, case_number, f"case-complete-{n}")
        _seed_party(db, case_number, 0)
        _seed_work_item(db, job_id, f"case-complete-{n}", status="done")

    assert maybe_finalize(pg_pool, job_id) is True

    cases, case_number, filing_date, name, role, address = _completeness_row(db, job_id)
    assert cases == 3
    for value in (case_number, filing_date, name, role, address):
        assert float(value) == pytest.approx(1.0)


def test_one_of_three_null_filing_date_computes_0_6667(db, pg_pool):
    job_id = _seed_job(db)
    for n in (1, 2, 3):
        case_number = f"PR-FILING-{n}"
        filing_date = None if n == 2 else "01/01/2026"
        _seed_case(db, case_number, f"case-filing-{n}", filing_date=filing_date)
        _seed_party(db, case_number, 0)
        _seed_work_item(db, job_id, f"case-filing-{n}", status="done")

    assert maybe_finalize(pg_pool, job_id) is True

    cases, case_number, filing_date, name, role, address = _completeness_row(db, job_id)
    assert cases == 3
    assert float(filing_date) == pytest.approx(0.6667)
    for value in (case_number, name, role, address):
        assert float(value) == pytest.approx(1.0)


def test_second_party_address_counts_via_any_party_rule(db, pg_pool):
    """A case whose FIRST party has no address but whose SECOND party does
    counts as address-present -- the 10-06 any-party rule, not a
    first-party rule.
    """
    job_id = _seed_job(db)
    case_number = "PR-ANYPARTY-1"
    _seed_case(db, case_number, "case-anyparty-1")
    _seed_party(db, case_number, 0, role="Applicant", name="First Party", address=None)
    _seed_party(db, case_number, 1, role="Decedent", name="Second Party", address="2 Oak St")
    _seed_work_item(db, job_id, "case-anyparty-1", status="done")

    assert maybe_finalize(pg_pool, job_id) is True

    cases, case_number_ratio, filing_date, name, role, address = _completeness_row(db, job_id)
    assert cases == 1
    assert float(address) == pytest.approx(1.0)


def test_zero_party_case_counts_absent_for_party_fields_without_raising(db, pg_pool):
    job_id = _seed_job(db)
    case_number = "PR-NOPARTY-1"
    _seed_case(db, case_number, "case-noparty-1")
    # Deliberately no _seed_party call.
    _seed_work_item(db, job_id, "case-noparty-1", status="done")

    assert maybe_finalize(pg_pool, job_id) is True

    cases, case_number_ratio, filing_date, name, role, address = _completeness_row(db, job_id)
    assert cases == 1
    assert float(case_number_ratio) == pytest.approx(1.0)
    assert float(filing_date) == pytest.approx(1.0)
    assert float(name) == pytest.approx(0.0)
    assert float(role) == pytest.approx(0.0)
    assert float(address) == pytest.approx(0.0)


def test_zero_done_items_stores_zero_cases_and_null_ratios(db, pg_pool):
    """A job that finalizes with zero done items (here: zero work_items at
    all, so pending == claimed == 0 vacuously) stores completeness_cases =
    0 and NULL -- never 0.0000 -- for all five ratios.
    """
    job_id = _seed_job(db)

    assert maybe_finalize(pg_pool, job_id) is True

    cases, case_number, filing_date, name, role, address = _completeness_row(db, job_id)
    assert cases == 0
    assert case_number is None
    assert filing_date is None
    assert name is None
    assert role is None
    assert address is None


def test_done_item_with_no_matching_case_excluded_from_denominator(db, pg_pool):
    """A done work item whose case_id has no matching cases row is
    excluded from both numerator and denominator -- the ratio never
    exceeds 1.
    """
    job_id = _seed_job(db)
    case_number = "PR-MATCHED-1"
    _seed_case(db, case_number, "case-matched-1")
    _seed_party(db, case_number, 0)
    _seed_work_item(db, job_id, "case-matched-1", status="done")
    _seed_work_item(db, job_id, "case-orphan-1", status="done")  # no cases row

    assert maybe_finalize(pg_pool, job_id) is True

    cases, case_number_ratio, filing_date, name, role, address = _completeness_row(db, job_id)
    assert cases == 1
    for value in (case_number_ratio, filing_date, name, role, address):
        assert float(value) == pytest.approx(1.0)


class _EmptyResultsSource:
    """Minimal OdysseySource stand-in returning zero result pages -- a
    genuine "no records found" discovery, distinct from a
    `PaginationLoopError` (already covered by
    `tests/test_discovery_reconciliation.py`).
    """

    def collect_all_pages(self, date_from: str, date_to: str) -> list[str]:
        return []


def _empty_results_source_builder(*, throttle=None, transport=None):
    del throttle, transport
    return _EmptyResultsSource()


def test_consumer_zero_item_discovery_path_writes_same_zero_cases_representation(db, pg_pool):
    """Drives finalize through `src/queue/consumer.py::run_discovery`'s
    zero-item path (`_maybe_finalize_and_publish`) rather than calling
    `maybe_finalize` directly -- proving the "one body, five call sites"
    claim for real: this call site gets the same completeness snapshot
    with zero code changes to consumer.py.
    """
    job_id = _seed_job(db)
    fields = {
        "job_id": str(job_id),
        "source": "odyssey",
        "date_from": "2026-01-01",
        "date_to": "2026-01-31",
        "overlap_days": "0",
    }

    result = run_discovery(
        None, pg_pool, fields, source_builder=_empty_results_source_builder
    )

    assert result.reported_count == 0
    assert result.collected_count == 0

    cases, case_number, filing_date, name, role, address = _completeness_row(db, job_id)
    assert cases == 0
    assert case_number is None
    assert filing_date is None
    assert name is None
    assert role is None
    assert address is None
