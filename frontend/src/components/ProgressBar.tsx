// UI-02: the live view is a segmented bar + numeric counts, driven purely
// by SSE (D-19) -- no per-item grid, and never accumulated client-side
// (QUEUE-09). Four proportional segments sized against the job's
// reported_count, each in its locked status color, with the total in
// Display 28/600 beside the bar. Before the first SSE event it seeds from
// the initial GET /jobs/{id} snapshot (Phase 4 D-27 -- same shape SSE
// emits), so the bar never renders blank while waiting on the stream.
//
// D-20's throttled-while-running / immediate-on-terminal invalidation is
// already fully implemented inside useJobEvents (05-06's
// queryClient.invalidateQueries calls) -- this component intentionally
// does NOT also call useThrottledInvalidate; doing so would double-invoke
// invalidation for the same query keys on every SSE nudge.

import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { getJob, type JobCounts } from "../api/jobs";
import { useJobEvents } from "../hooks/useJobEvents";
import { EmptyState } from "./EmptyState";

const STATUSES = ["pending", "claimed", "done", "failed"] as const;
type Status = (typeof STATUSES)[number];

// Locked 05-UI-SPEC status semantic colors -- the same palette every
// status badge across the app reuses, so the bar and badges always agree.
const STATUS_COLOR: Record<Status, string> = {
  pending: "bg-zinc-400",
  claimed: "bg-amber-500",
  done: "bg-emerald-500",
  failed: "bg-red-600",
};

export interface ProgressBarProps {
  jobId: number;
  /** Fires once when a terminal snapshot arrives, so a caller (Dashboard) can re-enable job submission. */
  onTerminal?: () => void;
}

export function ProgressBar({ jobId, onTerminal }: ProgressBarProps) {
  const jobQuery = useQuery({ queryKey: ["jobs", jobId], queryFn: () => getJob(jobId) });
  const { snapshot, reconnecting, giveUp } = useJobEvents(jobId);

  useEffect(() => {
    if (snapshot?.terminal) {
      onTerminal?.();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [snapshot?.terminal]);

  // QUEUE-09/D-27: render the latest snapshot verbatim -- never accumulate.
  // Before the first SSE event, seed from the initial GET /jobs/{id} read,
  // the same count_by_status() shape SSE emits.
  const counts: JobCounts | null = snapshot ?? jobQuery.data?.counts ?? null;
  const total = jobQuery.data?.reported_count ?? null;

  // Pre-discovery (UAT G-05-3): `reported_count` stays null until the consumer
  // finishes seeding work_items, so there is a window right after Start Scrape
  // where the real total is unknowable. Returning null here rendered an empty
  // gap where the bar belongs -- the one thing the UI-SPEC's loading state says
  // must never happen ("never a blank or spinner placeholder"). Render an
  // indeterminate track instead, so the click has visible consequence
  // immediately and the layout doesn't jump when the real bar replaces it.
  if (total === null) {
    return (
      <div className="flex flex-col gap-2" data-state="discovering">
        <div className="flex items-baseline gap-3">
          <span role="status" className="text-xs font-semibold text-zinc-500">
            Starting...
          </span>
        </div>
        <div className="h-3 w-full overflow-hidden rounded-full bg-zinc-100">
          <div className="h-full w-1/3 animate-pulse rounded-full bg-zinc-300" />
        </div>
      </div>
    );
  }

  if (counts === null) {
    return null;
  }

  if (total === 0) {
    return (
      <EmptyState
        heading="No items in this run"
        body="This job reported zero cases for the selected range."
      />
    );
  }

  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-baseline gap-3">
        <span className="text-[28px] leading-[1.2] font-semibold text-zinc-900">{total}</span>
        <span className="text-xs font-semibold text-zinc-500">items</span>
        {giveUp ? (
          <span role="status" className="text-xs font-semibold text-zinc-500">
            live updates stopped
          </span>
        ) : reconnecting ? (
          <span role="status" className="text-xs font-semibold text-zinc-500">
            reconnecting...
          </span>
        ) : null}
      </div>
      <div className="flex h-3 w-full overflow-hidden rounded-full bg-zinc-100">
        {STATUSES.map((status) => {
          const count = counts[status];
          // Sized against the REPORTED total, never against the sum of the
          // four counts -- if they don't sum to it (a mid-transition
          // snapshot), the shortfall renders as unfilled track rather than
          // being normalised to 100% (backstop).
          const widthPct = (count / total) * 100;
          if (widthPct <= 0) {
            return null;
          }
          return (
            <div
              key={status}
              data-status={status}
              className={STATUS_COLOR[status]}
              style={{ width: `${widthPct}%` }}
              title={`${status}: ${count}`}
            />
          );
        })}
      </div>
    </div>
  );
}
