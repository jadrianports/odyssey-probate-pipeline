// UI-05/UI-06 (D-21): the job view a run-history row links into -- job
// status/counts plus the failed-item drawer (D-17's nested-under-a-job-
// route shape: the drawer is a sheet INSIDE this already-routed view, not a
// second route, so /jobs/:jobId stays deep-linkable and the back button
// works). Replaces App.tsx's JobDetailStub -- the stub's own comment named
// this as "built in a later plan" (05-08/09/10); this is that plan.
//
// Deviation (Rule 2, auto-add missing critical functionality): not in this
// plan's declared files_modified list, but without a real host view the
// run-history row's link (D-21) and the failed-item drawer (UI-06) would
// have nowhere to render inside the running app -- undemonstrable per the
// phase's own manual walkthrough ("open a degraded run -> its job -> a
// failed item's error -> requeue it").

import { useParams } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { useAuth } from "../hooks/useAuth";
import { getJob } from "../api/jobs";
import { FailedItemDrawer } from "../components/FailedItemDrawer";
import { StatusBadge } from "../components/StatusBadge";
import { InlineError } from "../components/InlineError";
import { Button } from "../components/ui/button";
import { Skeleton } from "../components/ui/skeleton";

export default function JobDetail() {
  const { jobId } = useParams<{ jobId: string }>();
  const { role } = useAuth();
  const id = Number(jobId);

  const query = useQuery({
    queryKey: ["jobs", id],
    queryFn: () => getJob(id),
    enabled: Number.isFinite(id),
  });

  if (query.isLoading) {
    return (
      <div className="flex flex-col gap-4 p-8">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-24 w-full" />
      </div>
    );
  }

  if (query.isError || !query.data) {
    return (
      <div className="flex flex-col items-start gap-2 p-8">
        <InlineError message="Couldn't load job." />
        <Button type="button" variant="outline" onClick={() => query.refetch()}>
          Retry
        </Button>
      </div>
    );
  }

  const job = query.data;

  return (
    <div className="flex flex-col gap-6 p-8">
      <div className="flex items-center gap-3">
        <h1 className="text-xl font-semibold text-zinc-900">Job #{job.job_id}</h1>
        <StatusBadge status={job.status} />
      </div>

      <dl className="grid grid-cols-4 gap-4 text-sm">
        <div className="flex flex-col gap-1">
          <dt className="text-xs font-semibold text-zinc-500">Pending</dt>
          <dd className="text-zinc-900">{job.counts.pending}</dd>
        </div>
        <div className="flex flex-col gap-1">
          <dt className="text-xs font-semibold text-zinc-500">Claimed</dt>
          <dd className="text-zinc-900">{job.counts.claimed}</dd>
        </div>
        <div className="flex flex-col gap-1">
          <dt className="text-xs font-semibold text-zinc-500">Done</dt>
          <dd className="text-zinc-900">{job.counts.done}</dd>
        </div>
        <div className="flex flex-col gap-1">
          <dt className="text-xs font-semibold text-zinc-500">Failed</dt>
          <dd className="text-zinc-900">{job.counts.failed}</dd>
        </div>
      </dl>

      <div>
        <FailedItemDrawer jobId={job.job_id} role={role} />
      </div>
    </div>
  );
}
