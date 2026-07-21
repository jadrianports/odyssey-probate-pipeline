// UI-03: sortable (server-side, D-12), filterable case table -- decedent
// name (D-11), case number, filing date, status badge per row. Sort/filter
// state is client UI state mirrored into query params; GET /cases does the
// actual filtering/sorting server-side (D-12 anti-pattern: never a
// client-side re-sort of a fetched page -- so paging never restarts the
// ordering; the server's own c.id DESC stable tiebreak, src/api/cases.py,
// keeps it that way).
//
// Reports its own active filter state (status/degraded/q) up to the parent
// via onFiltersChange so Cases.tsx's Download CSV can reuse the identical
// filters (D-13) -- sort/order/pagination have no meaning for a full CSV
// export and are deliberately excluded from what's reported.

import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { listCases, type Case, type ListCasesParams } from "../api/cases";
import { EmptyState } from "./EmptyState";
import { InlineError } from "./InlineError";
import { StatusBadge } from "./StatusBadge";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "./ui/select";
import { Skeleton } from "./ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "./ui/table";

type SortColumn = "case_number" | "filing_date" | "case_status" | "decedent_name";
type SortOrder = "asc" | "desc";

// Mirrors src/api/cases.py::_SORT_COLUMNS -- the server-side allowlist and
// injection defense (D-12/T-05-01). This list only decides which header is
// clickable and what value is sent; the allowlist enforcement itself lives
// on the server.
const SORT_HEADERS: { key: SortColumn; label: string }[] = [
  { key: "decedent_name", label: "Decedent" },
  { key: "case_number", label: "Case Number" },
  { key: "filing_date", label: "Filing Date" },
  { key: "case_status", label: "Status" },
];

const PAGE_SIZE = 25;

export interface CaseTableFilters {
  status?: string;
  degraded?: boolean;
  q?: string;
}

export interface CaseTableProps {
  onFiltersChange?: (filters: CaseTableFilters) => void;
}

export function CaseTable({ onFiltersChange }: CaseTableProps) {
  const [sort, setSort] = useState<SortColumn>("case_number");
  const [order, setOrder] = useState<SortOrder>("desc");
  const [status, setStatus] = useState<string>("");
  const [degraded, setDegraded] = useState<string>("");
  const [q, setQ] = useState<string>("");
  const [offset, setOffset] = useState(0);

  const statusParam = status === "" ? undefined : status;
  const degradedParam = degraded === "" ? undefined : degraded === "true";
  const qParam = q === "" ? undefined : q;

  // D-13: the single source of truth Cases.tsx's Download CSV reuses --
  // reported on every change so the CSV always matches what the table is
  // currently showing.
  useEffect(() => {
    onFiltersChange?.({ status: statusParam, degraded: degradedParam, q: qParam });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [statusParam, degradedParam, qParam]);

  const queryParams: ListCasesParams = {
    sort,
    order,
    status: statusParam,
    degraded: degradedParam,
    q: qParam,
    limit: PAGE_SIZE,
    offset,
  };

  const query = useQuery({
    queryKey: ["cases", queryParams],
    queryFn: () => listCases(queryParams),
  });

  function handleSort(column: SortColumn) {
    if (sort === column) {
      setOrder((prev) => (prev === "asc" ? "desc" : "asc"));
    } else {
      setSort(column);
      setOrder("asc");
    }
    setOffset(0);
  }

  function handleStatusChange(value: string) {
    setStatus(value === "all" ? "" : value);
    setOffset(0);
  }

  function handleDegradedChange(value: string) {
    setDegraded(value === "all" ? "" : value);
    setOffset(0);
  }

  function handleQChange(value: string) {
    setQ(value);
    setOffset(0);
  }

  const items = query.data?.items ?? [];
  const total = query.data?.total ?? 0;

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-3">
        <Input
          placeholder="Search decedent name..."
          value={q}
          onChange={(e) => handleQChange(e.target.value)}
          className="w-64"
        />
        <Select value={status || "all"} onValueChange={handleStatusChange}>
          <SelectTrigger aria-label="Filter by status">
            <SelectValue placeholder="Status" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All statuses</SelectItem>
            <SelectItem value="Open">Open</SelectItem>
            <SelectItem value="Closed">Closed</SelectItem>
          </SelectContent>
        </Select>
        <Select value={degraded || "all"} onValueChange={handleDegradedChange}>
          <SelectTrigger aria-label="Filter by degraded">
            <SelectValue placeholder="Degraded" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All cases</SelectItem>
            <SelectItem value="true">Degraded only</SelectItem>
            <SelectItem value="false">Not degraded</SelectItem>
          </SelectContent>
        </Select>
      </div>

      {query.isLoading ? (
        <div className="flex flex-col gap-2" aria-label="Loading cases">
          {[0, 1, 2, 3].map((i) => (
            <Skeleton key={i} className="h-10 w-full" />
          ))}
        </div>
      ) : query.isError ? (
        <div className="flex flex-col items-start gap-2">
          <InlineError message="Couldn't load cases." />
          <Button type="button" variant="outline" onClick={() => query.refetch()}>
            Retry
          </Button>
        </div>
      ) : items.length === 0 ? (
        <EmptyState heading="No cases yet" body="Run a scrape job to populate this table." />
      ) : (
        <>
          <div className="max-h-[480px] overflow-y-auto rounded-lg border border-zinc-200">
            <Table>
              <TableHeader className="sticky top-0 z-10 bg-zinc-100">
                <TableRow>
                  {SORT_HEADERS.map(({ key, label }) => (
                    <TableHead key={key}>
                      <button
                        type="button"
                        onClick={() => handleSort(key)}
                        className="text-xs font-semibold text-zinc-500 hover:text-zinc-900"
                      >
                        {label}
                        {sort === key ? (order === "asc" ? " ↑" : " ↓") : ""}
                      </button>
                    </TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((item) => (
                  <CaseRow key={item.id} item={item} />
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
                onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
              >
                Previous
              </Button>
              <Button
                type="button"
                variant="outline"
                disabled={offset + PAGE_SIZE >= total}
                onClick={() => setOffset(offset + PAGE_SIZE)}
              >
                Next
              </Button>
            </div>
          </div>
        </>
      )}
    </div>
  );
}

// Long-text backstop: bounded by D-16 to surname + given + one middle, but
// truncates with an ellipsis + title tooltip regardless. Partial backstop:
// a null decedent_name shows the case number instead of a blank cell (never
// omitted from the row, D-24's escaping applies to both -- React's default
// text-node rendering, never dangerouslySetInnerHTML).
function CaseRow({ item }: { item: Case }) {
  return (
    <TableRow>
      <TableCell className="max-w-[220px] truncate" title={item.decedent_name ?? item.case_number}>
        {item.decedent_name ?? <span className="font-mono text-zinc-500">{item.case_number}</span>}
      </TableCell>
      <TableCell className="font-mono">{item.case_number}</TableCell>
      <TableCell>{item.filing_date ?? "—"}</TableCell>
      <TableCell>
        <StatusBadge status={item.case_status} />
      </TableCell>
    </TableRow>
  );
}
