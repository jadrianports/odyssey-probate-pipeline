// POST /jobs, GET /jobs/{id}, GET /jobs, GET /jobs/{id}/items, and the
// per-item requeue route (src/api/jobs.py) -- shapes mirror that module's
// response dicts exactly (API-01/API-02, D-01/D-02/D-05/D-06).

import { request, toQueryString } from "./client";

export interface JobCreatePayload {
  source: string;
  date_from: string; // MM/DD/YYYY, matches dispatch()'s existing contract
  date_to: string;
  overlap_days?: number;
}

export interface JobCreateResult {
  job_id: number;
}

export function createJob(payload: JobCreatePayload): Promise<JobCreateResult> {
  return request<JobCreateResult>("/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

// Mirrors src/api/sse.py's _snapshot_event payload verbatim (QUEUE-09,
// Phase 4 D-27) -- GET /jobs/{id} and every SSE `progress` event are the
// same count_by_status() snapshot, so this shape is shared with
// useJobEvents' ProgressSnapshot.
export interface JobCounts {
  pending: number;
  claimed: number;
  done: number;
  failed: number;
}

// D-24: mirrors src/api/jobs.py::get_job's `completeness` object. Values are
// 0-1 fractions matching RunHistoryItem.parse_failure_rate's existing wire
// convention. Display formatting (null renders an em dash, never "0%") is
// locked by 11-UI-SPEC.md.
export interface JobCompleteness {
  cases: number;
  case_number: number | null;
  filing_date: number | null;
  name: number | null;
  role: number | null;
  address: number | null;
}

export interface Job {
  job_id: number;
  status: string;
  submitted_at: string;
  reported_count: number | null;
  degraded: boolean | null;
  counts: JobCounts;
  // Nullable-until-finalized, same precedent as reported_count/degraded
  // above -- null covers both "still running" and "pre-migration job_runs
  // row"; the panel treats both as a single "Completeness pending" state.
  completeness: JobCompleteness | null;
}

export function getJob(jobId: number): Promise<Job> {
  return request<Job>(`/jobs/${jobId}`);
}

export interface RunHistoryItem {
  job_id: number;
  source: string;
  status: string;
  submitted_at: string;
  engine: string | null;
  duration_seconds: number | null;
  cases_found: number | null;
  cases_new: number | null;
  cases_changed: number | null;
  parse_failure_rate: number | null;
}

export interface ListJobsResult {
  items: RunHistoryItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface PageParams {
  limit?: number;
  offset?: number;
}

export function listJobs(params: PageParams = {}): Promise<ListJobsResult> {
  return request<ListJobsResult>(`/jobs${toQueryString(params)}`);
}

export interface WorkItem {
  id: number;
  case_id: string;
  case_number: string;
  status: string;
  claimed_by: string | null;
  claimed_at: string | null;
  retry_count: number;
  requeue_count: number;
  last_error: string | null;
  completed_at: string | null;
  created_at: string;
}

export interface ListJobItemsResult {
  items: WorkItem[];
  total: number;
  limit: number;
  offset: number;
}

export function listJobItems(
  jobId: number,
  status?: string,
  params: PageParams = {},
): Promise<ListJobItemsResult> {
  const qs = toQueryString({ status, ...params });
  return request<ListJobItemsResult>(`/jobs/${jobId}/items${qs}`);
}

export interface RequeueResult {
  item_id: number;
  status: string;
}

// D-05/D-06: admin-only, single-item requeue. A claimed/done/absent item id
// is a safe no-op mapped server-side to a 409 (never a 500) -- surfaces
// here as an ApiError with that detail, same as any other failed request.
export function requeueItem(jobId: number, itemId: number): Promise<RequeueResult> {
  return request<RequeueResult>(`/jobs/${jobId}/items/${itemId}/requeue`, {
    method: "POST",
  });
}
