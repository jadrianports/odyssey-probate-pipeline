// UI-05: one row per prior run -- engine, duration, cases found/new/changed,
// parse-failure rate -- reading GET /jobs (src/api/jobs.py::list_jobs,
// _RUN_HISTORY_SQL) via TanStack Query. The API already orders newest-first
// with a stable id tiebreak (submitted_at DESC, id DESC) -- this component
// never re-sorts client-side (same D-12 discipline CaseTable follows for
// GET /cases).
//
// Each row links into /jobs/:jobId (D-21) -- accent-colored per 05-UI-SPEC's
// Color section ("hyperlinks (run-history rows linking into their job view
// per D-21)"), turning a degraded run into a path to "what broke, and
// requeue it" (UI-06).
//
// A still-running job has null job_runs columns (LEFT JOIN, no row yet) --
// duration and the three case counts render an em-dash placeholder rather
// than 0, so "in progress" is never misread as "completed with zero"
// (backstop).

import { Link } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { listJobs, type RunHistoryItem } from "../api/jobs";
import { EmptyState } from "./EmptyState";
import { InlineError } from "./InlineError";
import { Button } from "./ui/button";
import { Skeleton } from "./ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "./ui/table";

const PAGE_SIZE = 25;

// Em-dash placeholder for any null job_runs column (partial backstop) --
// never 0, which would misread as "completed with zero".
function cell(value: number | null): string {
  return value === null ? "—" : String(value);
}

function formatDuration(seconds: number | null): string {
  if (seconds === null) {
    return "—";
  }
  const mins = Math.floor(seconds / 60);
  const secs = Math.round(seconds % 60);
  return mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
}

function formatParseFailureRate(rate: number | null): string {
  if (rate === null) {
    return "—";
  }
  return `${(rate * 100).toFixed(1)}%`;
}

export interface RunHistoryProps {
  offset: number;
  onOffsetChange: (offset: number) => void;
}

export function RunHistory({ offset, onOffsetChange }: RunHistoryProps) {
  const query = useQuery({
    queryKey: ["jobs", { limit: PAGE_SIZE, offset }],
    queryFn: () => listJobs({ limit: PAGE_SIZE, offset }),
  });

  const items = query.data?.items ?? [];
  const total = query.data?.total ?? 0;

  if (query.isLoading) {
    return (
      <div className="flex flex-col gap-2" aria-label="Loading run history">
        {[0, 1, 2, 3].map((i) => (
          <Skeleton key={i} className="h-10 w-full" />
        ))}
      </div>
    );
  }

  if (query.isError) {
    return (
      <div className="flex flex-col items-start gap-2">
        <InlineError message="Couldn't load run history." />
        <Button type="button" variant="outline" onClick={() => query.refetch()}>
          Retry
        </Button>
      </div>
    );
  }

  if (items.length === 0) {
    return <EmptyState heading="No runs yet" body="Submit a date range above to start one." />;
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="overflow-y-auto rounded-lg border border-zinc-200">
        <Table>
          <TableHeader className="bg-zinc-100">
            <TableRow>
              <TableHead>Engine</TableHead>
              <TableHead>Duration</TableHead>
              <TableHead>Found</TableHead>
              <TableHead>New</TableHead>
              <TableHead>Changed</TableHead>
              <TableHead>Parse Failure Rate</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {items.map((item) => (
              <RunRow key={item.job_id} item={item} />
            ))}
          </TableBody>
        </Table>
      </div>

      <div className="flex items-center justify-between text-sm font-normal text-zinc-500">
        <span>
          {offset + 1}-{Math.min(offset + PAGE_SIZE, total)} of {total}
        </span>
        <div className="flex gap-2">
          <Button
            type="button"
            variant="outline"
            disabled={offset === 0}
            onClick={() => onOffsetChange(Math.max(0, offset - PAGE_SIZE))}
          >
            Previous
          </Button>
          <Button
            type="button"
            variant="outline"
            disabled={offset + PAGE_SIZE >= total}
            onClick={() => onOffsetChange(offset + PAGE_SIZE)}
          >
            Next
          </Button>
        </div>
      </div>
    </div>
  );
}

function RunRow({ item }: { item: RunHistoryItem }) {
  return (
    <TableRow>
      <TableCell>
        <Link to={`/jobs/${item.job_id}`} className="font-medium text-indigo-600 hover:underline">
          {item.engine ?? item.source}
        </Link>
      </TableCell>
      <TableCell>{formatDuration(item.duration_seconds)}</TableCell>
      <TableCell>{cell(item.cases_found)}</TableCell>
      <TableCell>{cell(item.cases_new)}</TableCell>
      <TableCell>{cell(item.cases_changed)}</TableCell>
      <TableCell>{formatParseFailureRate(item.parse_failure_rate)}</TableCell>
    </TableRow>
  );
}
