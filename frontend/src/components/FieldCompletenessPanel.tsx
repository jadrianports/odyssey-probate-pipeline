// CNRY-06/D-24: JobDetail's per-job field-completeness panel. Every string,
// color, label and layout value below is locked by 11-UI-SPEC.md (approved
// 2026-08-01) and must not be re-derived. The panel is read-only -- no
// fetch, no mutation, no state of its own -- it renders whatever
// job.completeness already carries on the GET /jobs/{job_id} response
// JobDetail already fetches.

import type { JobCompleteness } from "../api/jobs";

// D-22: exactly CRM_LOAD_BEARING_FIELDS order with the locked display
// labels. This order is load-bearing and is never re-sorted, the same
// discipline RunHistory and CaseTable already apply to their own ordered
// data.
export const COMPLETENESS_FIELD_LABELS: {
  key: keyof Omit<JobCompleteness, "cases">;
  label: string;
}[] = [
  { key: "case_number", label: "Case Number" },
  { key: "filing_date", label: "Filing Date" },
  { key: "name", label: "Name" },
  { key: "role", label: "Role" },
  { key: "address", label: "Address" },
];

// Mirrors RunHistory.tsx's formatParseFailureRate convention: a null ratio
// renders an em dash, never "0%", which would misreport "value
// unavailable" as "field never present".
function formatPercent(ratio: number | null): string {
  if (ratio === null) {
    return "—";
  }
  return `${(ratio * 100).toFixed(1)}%`;
}

// Bar width is a separate, clamped computation from the displayed text --
// an out-of-range or null ratio must never paint outside (or falsely fill)
// its track, even though the raw formatted percentage is still shown.
function clampWidth(ratio: number | null): number {
  if (ratio === null) {
    return 0;
  }
  return Math.min(100, Math.max(0, ratio * 100));
}

export interface FieldCompletenessPanelProps {
  completeness: JobCompleteness | null;
}

export function FieldCompletenessPanel({ completeness }: FieldCompletenessPanelProps) {
  return (
    <div className="flex flex-col gap-3 rounded-lg border border-zinc-200 p-4">
      <h2 className="text-xs font-semibold text-zinc-500">Field Completeness</h2>

      {completeness === null ? (
        // Pending: no job_runs row yet (still running) or a pre-migration
        // row -- reuses job.completeness's existing null, no new sentinel.
        <div className="flex flex-col gap-1">
          <p className="text-sm font-normal text-zinc-900">Completeness pending</p>
          <p className="text-sm font-normal text-zinc-500">
            Field completeness is calculated when this run finishes.
          </p>
        </div>
      ) : completeness.cases === 0 ? (
        // Zero-cases: distinct from a populated run whose five ratios are
        // all 0 -- that run has cases > 0 and falls into the row-list
        // branch below reading 0.0% on every row (T-11-19 backstop).
        <div className="flex flex-col gap-1">
          <p className="text-sm font-normal text-zinc-900">No cases to measure</p>
          <p className="text-sm font-normal text-zinc-500">
            This run finished with no parsed cases, so field completeness could not be calculated.
          </p>
        </div>
      ) : (
        COMPLETENESS_FIELD_LABELS.map(({ key, label }) => {
          const ratio = completeness[key];
          return (
            <div key={key} data-field={key} className="flex flex-col gap-1">
              <div className="flex items-center justify-between gap-2 text-sm">
                <span className="font-normal text-zinc-900">{label}</span>
                <span className="font-mono text-zinc-900">{formatPercent(ratio)}</span>
              </div>
              <div className="h-1.5 w-full overflow-hidden rounded-full bg-zinc-100">
                <div
                  className="h-full rounded-full bg-zinc-900"
                  style={{ width: `${clampWidth(ratio)}%` }}
                />
              </div>
            </div>
          );
        })
      )}
    </div>
  );
}
