// UI-01: the job-submit form -- the phase's central CTA. D-15's
// replay-bounded, self-explaining date-range picker (a shadcn
// calendar+popover, never free-text) plus D-26's admin-gated Start
// Scrape. In replay mode the picker pre-fills and constrains to the
// covered range and states the constraint verbatim; in live mode it
// accepts any range with no disclosure. Errors surface inline with the
// server's own detail (D-27).

import { useEffect, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import type { DateRange } from "react-day-picker";
import { format } from "date-fns";
import { createJob } from "../api/jobs";
import { ApiError } from "../api/client";
import { useReplayInfo, type ReplayRange } from "../hooks/useReplayInfo";
import { AdminGate } from "./AdminGate";
import { InlineError } from "./InlineError";
import { Button } from "./ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "./ui/popover";
import { Calendar } from "./ui/calendar";

// dispatch()'s existing contract (src/api/jobs.py::JobCreate) -- MM/DD/YYYY.
const API_DATE_FORMAT = "MM/dd/yyyy";

function parseApiDate(value: string): Date {
  const [month, day, year] = value.split("/").map(Number);
  return new Date(year, month - 1, day);
}

// Adjacency edge: Start Scrape stays disabled until date_from <= date_to,
// validated client-side before the request is ever sent.
function isValidRange(range: DateRange | undefined): boolean {
  return Boolean(range?.from && range.to && range.from <= range.to);
}

function boundsFor(replayRange: ReplayRange | null) {
  if (!replayRange) {
    return undefined;
  }
  return [{ before: parseApiDate(replayRange.date_from) }, { after: parseApiDate(replayRange.date_to) }];
}

export interface JobSubmitFormProps {
  role: string | null;
  /** True while a previously-submitted job hasn't reached a terminal state yet (Visual Hierarchy: the form recedes and Start Scrape disables while a job is in flight). */
  jobInFlight?: boolean;
  onJobSubmitted: (jobId: number) => void;
}

export function JobSubmitForm({ role, jobInFlight = false, onJobSubmitted }: JobSubmitFormProps) {
  const { replayRange } = useReplayInfo();
  const [range, setRange] = useState<DateRange | undefined>(undefined);
  const [seededFromReplayRange, setSeededFromReplayRange] = useState(false);

  // D-15 empty edge: as soon as the replayable range is known, pre-fill
  // (and thereafter constrain) the picker to it -- the form is never blank
  // on first load. Seeds exactly once; a user's own subsequent picks are
  // never overwritten by a later refetch of the same range.
  useEffect(() => {
    if (replayRange && !seededFromReplayRange) {
      setRange({ from: parseApiDate(replayRange.date_from), to: parseApiDate(replayRange.date_to) });
      setSeededFromReplayRange(true);
    }
  }, [replayRange, seededFromReplayRange]);

  const mutation = useMutation({
    mutationFn: () =>
      createJob({
        source: "odyssey",
        date_from: format(range!.from!, API_DATE_FORMAT),
        date_to: format(range!.to!, API_DATE_FORMAT),
        overlap_days: 0,
      }),
    onSuccess: (result) => onJobSubmitted(result.job_id),
  });

  const rangeValid = isValidRange(range);
  const startDisabled = !rangeValid || mutation.isPending || jobInFlight;

  const triggerLabel =
    range?.from && range?.to
      ? `${format(range.from, API_DATE_FORMAT)} - ${format(range.to, API_DATE_FORMAT)}`
      : "Select date range";

  const errorDetail =
    mutation.error instanceof ApiError
      ? mutation.error.message
      : mutation.error
        ? "Something went wrong"
        : null;

  function handleSubmit() {
    if (startDisabled) {
      return;
    }
    mutation.mutate();
  }

  return (
    <div className="flex flex-col gap-4 rounded-lg border border-zinc-200 bg-white p-6">
      <Popover>
        <PopoverTrigger asChild>
          <Button type="button" variant="outline" className="w-fit">
            {triggerLabel}
          </Button>
        </PopoverTrigger>
        <PopoverContent className="w-auto p-0">
          <Calendar
            mode="range"
            numberOfMonths={2}
            selected={range}
            onSelect={setRange}
            disabled={boundsFor(replayRange)}
          />
        </PopoverContent>
      </Popover>

      {replayRange ? (
        <p className="text-xs font-semibold text-zinc-500">
          {`Replay mode — fixtures cover ${replayRange.date_from}–${replayRange.date_to}. Live mode accepts any range.`}
        </p>
      ) : null}

      {errorDetail ? <InlineError message={`Couldn't start scrape: ${errorDetail}`} /> : null}

      <AdminGate role={role}>
        <Button
          type="button"
          onClick={handleSubmit}
          disabled={startDisabled}
          className="w-fit bg-indigo-600 text-white hover:bg-indigo-700 focus-visible:ring-indigo-600/40"
        >
          {mutation.isPending ? "Starting..." : "Start Scrape"}
        </Button>
      </AdminGate>
    </div>
  );
}
