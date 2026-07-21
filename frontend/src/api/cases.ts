// GET /cases, GET /cases.csv (src/api/cases.py) -- API-03/API-04, D-11/D-12/
// D-13.

import { fetchWithAuth, request } from "./client";

export interface Case {
  id: number;
  case_number: string;
  filing_date: string | null;
  case_type: string | null;
  case_status: string | null;
  decedent_name: string | null;
}

export interface ListCasesResult {
  items: Case[];
  total: number;
  limit: number;
  offset: number;
}

export interface ListCasesParams {
  date_from?: string;
  date_to?: string;
  status?: string;
  degraded?: boolean;
  q?: string;
  sort?: string;
  order?: string;
  limit?: number;
  offset?: number;
}

// GET /cases.csv accepts the same filter params as GET /cases (D-13) --
// this is that subset (sort/order/limit/offset have no meaning for a full
// filtered export).
export type CasesCsvFilters = Pick<
  ListCasesParams,
  "date_from" | "date_to" | "status" | "q" | "degraded"
>;

function toQueryString(params: object): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") {
      search.set(key, String(value));
    }
  }
  const qs = search.toString();
  return qs ? `?${qs}` : "";
}

export function listCases(params: ListCasesParams = {}): Promise<ListCasesResult> {
  return request<ListCasesResult>(`/cases${toQueryString(params)}`);
}

// D-13/D-14: downloads the CRM CSV filtered identically to the case
// table's current filters ("as of last completed run" -- the export reads
// the crm_export MV, refreshed only at job completion, D-24). Fetches the
// blob, turns it into an object URL, clicks a hidden anchor, then revokes
// the URL -- one shared helper so this blob-URL lifecycle (a leak risk if
// revokeObjectURL is ever forgotten) is written exactly once (Don't
// Hand-Roll, 05-RESEARCH.md).
export async function downloadCasesCsv(filters: CasesCsvFilters = {}): Promise<void> {
  const response = await fetchWithAuth(`/cases.csv${toQueryString(filters)}`);
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);

  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = "cases.csv";
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);

  URL.revokeObjectURL(url);
}
