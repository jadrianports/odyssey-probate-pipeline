// UI-03/UI-04: the Cases view -- composes CaseTable with a Download CSV
// control that reuses the table's OWN active filter state (D-13), never a
// second, independently-tracked filter set that could drift from what the
// table is showing. The "As of last completed run" staleness note (D-14)
// makes visible that GET /cases.csv reads the crm_export MV, which only
// refreshes at job completion -- unlike GET /cases, which reads the live
// normalized tables.

import { useState } from "react";
import { downloadCasesCsv } from "../api/cases";
import { ApiError } from "../api/client";
import { CaseTable, type CaseTableFilters } from "../components/CaseTable";
import { InlineError } from "../components/InlineError";
import { Button } from "../components/ui/button";

export default function Cases() {
  // The single source of truth this view and CaseTable share: CaseTable
  // reports its own current status/degraded/q state up here on every
  // change, and Download CSV reads it back unmodified (D-13) -- never a
  // second filter form that could disagree with what the table shows.
  const [activeFilters, setActiveFilters] = useState<CaseTableFilters>({});
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);

  async function handleDownload() {
    setDownloading(true);
    setDownloadError(null);
    try {
      await downloadCasesCsv(activeFilters);
    } catch (err) {
      setDownloadError(err instanceof ApiError ? err.message : "Something went wrong");
    } finally {
      setDownloading(false);
    }
  }

  return (
    <div className="flex flex-col gap-6 p-8">
      <div className="flex items-center justify-between">
        <h1 className="text-xl font-semibold text-zinc-900">Cases</h1>
        <div className="flex items-center gap-3">
          <span className="text-xs font-semibold text-zinc-500">As of last completed run</span>
          <Button type="button" variant="outline" onClick={handleDownload} disabled={downloading}>
            {downloading ? "Downloading..." : "Download CSV"}
          </Button>
        </div>
      </div>

      {downloadError ? <InlineError message={`Couldn't download CSV: ${downloadError}`} /> : null}

      <CaseTable onFiltersChange={setActiveFilters} />
    </div>
  );
}
