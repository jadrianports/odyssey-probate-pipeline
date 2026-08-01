"""Owns `POST /jobs`, `GET /jobs/{id}`, `GET /jobs` (API-01/API-02).

`POST /jobs` is a thin, admin-gated wrapper over `src.queue.dispatch.dispatch()`
-- no re-implemented queue logic, no re-implemented idempotency (D-15 already
lives there; a duplicate submission within the dedup window returns the same
`job_id` with no second `jobs` row and no second `XADD`).

`GET /jobs/{job_id}` reads the live `jobs` row and calls
`src.queue.finalize.count_by_status()` for the per-item counts -- the SAME
function every SSE snapshot calls (D-27), so REST-poll and SSE never
disagree by construction. No second counting query is ever run here.

`GET /jobs` is a paginated run-history list, `jobs` LEFT JOINed to
`job_runs` (a job with no run yet -- still queued/running -- has null
`job_runs` columns), ordered `submitted_at DESC, id DESC` with a
`COUNT(*) OVER()` total (D-25's pagination shape, reused for D-27's list).

Every SQL statement here uses `%(name)s` bound params -- never an f-string
or `.format()`-built statement (T-04-14).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from src.api.deps import get_current_user, get_pool, get_sync_redis, require_role
from src.common.logging import get_logger
from src.data.refresh import refresh_crm_export
from src.queue.claims import requeue_item
from src.queue.dispatch import dispatch
from src.queue.finalize import count_by_status
from src.sources.odyssey.contract import CRM_LOAD_BEARING_FIELDS

logger = get_logger(__name__)
router = APIRouter()


class JobCreate(BaseModel):
    """`POST /jobs` request body -- matches `dispatch()`'s existing contract."""

    source: str
    date_from: str  # MM/DD/YYYY, matches dispatch()'s existing contract
    date_to: str
    overlap_days: int = 0


# D-24: the panel reads the completeness columns through this existing
# route rather than a new endpoint -- this LEFT JOIN is the concrete change
# that claim requires, since the route had no `job_runs` visibility at all
# before. Mirrors _RUN_HISTORY_SQL's join shape one route over rather than
# inventing a second idiom. `%(job_id)s` stays a bound parameter.
_JOB_LOOKUP_SQL = """
SELECT
    j.status, j.submitted_at, j.reported_count, j.degraded,
    jr.completeness_cases, jr.completeness_case_number,
    jr.completeness_filing_date, jr.completeness_name,
    jr.completeness_role, jr.completeness_address
FROM jobs j
LEFT JOIN job_runs jr ON jr.job_id = j.id
WHERE j.id = %(job_id)s
"""

_RUN_HISTORY_SQL = """
SELECT
    j.id, j.source, j.status, j.submitted_at,
    jr.engine, jr.duration_seconds,
    jr.cases_found, jr.cases_new, jr.cases_changed, jr.parse_failure_rate,
    COUNT(*) OVER() AS total_count
FROM jobs j
LEFT JOIN job_runs jr ON jr.job_id = j.id
ORDER BY j.submitted_at DESC, j.id DESC
LIMIT %(limit)s OFFSET %(offset)s
"""

# Per-job, status-filterable work-item read (UI-06, D-02/D-03/D-04). LEFT
# JOINs `cases` on `case_id` to recover a human-readable `case_number` --
# `cases.case_id` is UNIQUE (migration 0001), so the join is clean; an item
# with no matching `cases` row (never made it past a failure) falls back to
# the raw CaseID at the Python layer below. `status` is `::text`-cast since
# its only occurrence when NULL is an IS NULL comparison (AmbiguousParameter,
# same discipline as src/api/cases.py). Deterministic `ORDER BY wi.id` gives
# equal-status rows a stable, page-safe order.
_ITEMS_SQL = """
SELECT
    wi.id, wi.case_id, c.case_number, wi.status, wi.claimed_by,
    wi.claimed_at, wi.retry_count, wi.requeue_count, wi.last_error,
    wi.completed_at, wi.created_at,
    COUNT(*) OVER() AS total_count
FROM work_items wi
LEFT JOIN cases c ON c.case_id = wi.case_id
WHERE wi.job_id = %(job_id)s
  AND (%(status)s::text IS NULL OR wi.status = %(status)s::text)
ORDER BY wi.id
LIMIT %(limit)s OFFSET %(offset)s
"""


@router.post("/jobs", dependencies=[Depends(require_role("admin"))])
def create_job(
    body: JobCreate,
    pool=Depends(get_pool),
    redis_client=Depends(get_sync_redis),
):
    """Admin-gated job submission -- wraps `dispatch()` verbatim (API-01, T-04-04)."""
    job_id = dispatch(
        redis_client, pool, body.source, body.date_from, body.date_to, body.overlap_days
    )
    logger.info("job submitted via API", extra={"job_id": job_id, "source": body.source})
    return {"job_id": job_id}


@router.get("/jobs/{job_id}", dependencies=[Depends(get_current_user)])
def get_job(job_id: int, pool=Depends(get_pool)):
    """Live job status + counts -- the same snapshot SSE emits (API-02, D-27).

    `completeness` (D-24) is `None` whenever the denominator is NULL --
    covering both "no `job_runs` row yet" (the LEFT JOIN yields NULLs for a
    still-running job) and "pre-migration row" -- and otherwise an object
    carrying the integer denominator plus the five ratios in
    `CRM_LOAD_BEARING_FIELDS` order. A job finalized with zero done cases
    returns `cases: 0` with all five ratios `None`, distinguishable from a
    run that measured 0% on every field.
    """
    with pool.connection() as conn:
        row = conn.execute(_JOB_LOOKUP_SQL, {"job_id": job_id}).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")

    (
        job_status,
        submitted_at,
        reported_count,
        degraded,
        completeness_cases,
        *completeness_ratios,
    ) = row
    counts = count_by_status(pool, job_id)

    completeness = None
    if completeness_cases is not None:
        completeness = {"cases": completeness_cases}
        for field, ratio in zip(CRM_LOAD_BEARING_FIELDS, completeness_ratios):
            completeness[field] = float(ratio) if ratio is not None else None

    return {
        "job_id": job_id,
        "status": job_status,
        "submitted_at": submitted_at,
        "reported_count": reported_count,
        "degraded": degraded,
        "counts": counts,
        "completeness": completeness,
    }


@router.get("/jobs", dependencies=[Depends(get_current_user)])
def list_jobs(
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), pool=Depends(get_pool)
):
    """Paginated run-history list, `jobs` LEFT JOINed to `job_runs` (API-02, D-27)."""
    with pool.connection() as conn:
        rows = conn.execute(_RUN_HISTORY_SQL, {"limit": limit, "offset": offset}).fetchall()

    items = [
        {
            "job_id": r[0],
            "source": r[1],
            "status": r[2],
            "submitted_at": r[3],
            "engine": r[4],
            "duration_seconds": r[5],
            "cases_found": r[6],
            "cases_new": r[7],
            "cases_changed": r[8],
            "parse_failure_rate": r[9],
        }
        for r in rows
    ]
    total = rows[0][10] if rows else 0
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/jobs/{job_id}/items", dependencies=[Depends(get_current_user)])
def list_job_items(
    job_id: int,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    pool=Depends(get_pool),
):
    """Per-job, status-filterable work-item read (UI-06, D-02/D-03/D-04).

    Any authenticated role may read -- this route is read-only. `case_number`
    falls back to the raw `case_id` when no `cases` row exists yet (D-03).
    """
    with pool.connection() as conn:
        rows = conn.execute(
            _ITEMS_SQL, {"job_id": job_id, "status": status, "limit": limit, "offset": offset}
        ).fetchall()

    items = [
        {
            "id": r[0],
            "case_id": r[1],
            "case_number": r[2] if r[2] is not None else r[1],
            "status": r[3],
            "claimed_by": r[4],
            "claimed_at": r[5],
            "retry_count": r[6],
            "requeue_count": r[7],
            "last_error": r[8],
            "completed_at": r[9],
            "created_at": r[10],
        }
        for r in rows
    ]
    total = rows[0][11] if rows else 0
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.post(
    "/jobs/{job_id}/items/{item_id}/requeue",
    dependencies=[Depends(require_role("admin"))],
)
def requeue_job_item(job_id: int, item_id: int, pool=Depends(get_pool)):
    """Admin-only single-item requeue (UI-06, D-05/D-06/D-07).

    Wraps `requeue_item()` verbatim -- no re-implemented claim/requeue logic
    (tests/test_requeue.py already covers its semantics). A claimed/done/
    absent item id is a documented safe no-op (D-06): mapped to 409, never a
    500. On success, `refresh_crm_export()` is called DIRECTLY and
    unconditionally (D-07) -- never `maybe_finalize()` again, whose
    `job_runs`-exists guard would silently no-op on an already-finalized job
    and never refresh the export.
    """
    ok = requeue_item(pool, item_id)
    if not ok:
        raise HTTPException(status.HTTP_409_CONFLICT, "Item already reworked or in progress")

    refresh_crm_export(pool)

    logger.info("work item requeued via API", extra={"job_id": job_id, "item_id": item_id})
    return {"item_id": item_id, "status": "requeued"}
