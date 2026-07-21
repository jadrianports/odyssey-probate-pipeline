// UI-06 (D-01...D-07 backend, D-04/D-05/D-06/D-26 frontend): the failed-item
// drawer, a shadcn sheet self-triggered from the job view, nested under
// /jobs/:jobId (D-17 -- deep-linkable, back button works because the SHEET
// lives inside the already-routed job view, not a separate route). Lists
// GET /jobs/{job_id}/items?status=failed: case number (font-mono), failure
// timestamp, `last_error` rendered VERBATIM (D-04) in a scrollable
// monospace pre-wrapped block -- never dangerouslySetInnerHTML (D-24) --
// and a labeled, admin-gated Requeue Item button (D-05/D-06/D-26).
//
// A successful requeue invalidates the items query (and the job's own
// counts) so the row reflects pending on refetch. A 404/409 (D-06's safe
// no-op -- an already-reworked or in-progress item) surfaces the
// informational "This item was already reworked or is in progress."
// message, never styled as a hard error; any other failure surfaces
// "Couldn't requeue item: {detail}" per the D-27 inline-error convention.

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError } from "../api/client";
import { listJobItems, requeueItem, type WorkItem } from "../api/jobs";
import { AdminGate } from "./AdminGate";
import { EmptyState } from "./EmptyState";
import { InlineError } from "./InlineError";
import { Button } from "./ui/button";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
  SheetTrigger,
} from "./ui/sheet";
import { Skeleton } from "./ui/skeleton";

const PAGE_SIZE = 25;

interface ItemMessage {
  kind: "info" | "error";
  text: string;
}

export interface FailedItemDrawerProps {
  jobId: number;
  role: string | null;
}

export function FailedItemDrawer({ jobId, role }: FailedItemDrawerProps) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const [messages, setMessages] = useState<Record<number, ItemMessage>>({});
  const queryClient = useQueryClient();

  // Only fetches while the sheet is open (D-17: nested under the job route,
  // not its own route -- no reason to hold the failed-items poll alive
  // while the drawer is closed).
  const query = useQuery({
    queryKey: ["job-items", jobId, "failed", { limit: PAGE_SIZE, offset }],
    queryFn: () => listJobItems(jobId, "failed", { limit: PAGE_SIZE, offset }),
    enabled: open,
  });

  const requeueMutation = useMutation({
    mutationFn: (itemId: number) => requeueItem(jobId, itemId),
  });

  function handleRequeue(itemId: number) {
    setMessages((prev) => {
      const next = { ...prev };
      delete next[itemId];
      return next;
    });

    requeueMutation.mutate(itemId, {
      onSuccess: () => {
        // Invalidate every items query for this job (any status filter) and
        // the job's own counts, so the requeued item's new pending status
        // is reflected on refetch.
        void queryClient.invalidateQueries({ queryKey: ["job-items", jobId] });
        void queryClient.invalidateQueries({ queryKey: ["jobs", jobId] });
      },
      onError: (err) => {
        const isSafeNoOp = err instanceof ApiError && (err.status === 404 || err.status === 409);
        setMessages((prev) => ({
          ...prev,
          [itemId]: isSafeNoOp
            ? { kind: "info", text: "This item was already reworked or is in progress." }
            : {
                kind: "error",
                text: `Couldn't requeue item: ${err instanceof ApiError ? err.message : "Something went wrong"}`,
              },
        }));
      },
    });
  }

  const items = query.data?.items ?? [];
  const total = query.data?.total ?? 0;

  return (
    <Sheet open={open} onOpenChange={setOpen}>
      <SheetTrigger asChild>
        <Button type="button" variant="outline">
          View Failed Items
        </Button>
      </SheetTrigger>
      <SheetContent className="flex w-full flex-col overflow-y-auto sm:max-w-lg">
        <SheetHeader>
          {/* D-17 zero-one-many: the numeral is shown for every N, never a
              singular/plural branch. */}
          <SheetTitle>{query.isSuccess ? `${total} failed` : "Failed Items"}</SheetTitle>
        </SheetHeader>

        <div className="flex flex-col gap-4 px-4 pb-4">
          {query.isLoading ? (
            <div className="flex flex-col gap-2" aria-label="Loading failed items">
              {[0, 1, 2].map((i) => (
                <Skeleton key={i} className="h-16 w-full" />
              ))}
            </div>
          ) : query.isError ? (
            <div className="flex flex-col items-start gap-2">
              <InlineError message="Couldn't load failed items." />
              <Button type="button" variant="outline" onClick={() => query.refetch()}>
                Retry
              </Button>
            </div>
          ) : items.length === 0 ? (
            <EmptyState
              heading="No failed items"
              body="Every item in this run completed successfully."
            />
          ) : (
            <>
              <ul className="flex flex-col gap-3">
                {items.map((item) => (
                  <FailedItemRow
                    key={item.id}
                    item={item}
                    role={role}
                    onRequeue={() => handleRequeue(item.id)}
                    pending={requeueMutation.isPending && requeueMutation.variables === item.id}
                    message={messages[item.id]}
                  />
                ))}
              </ul>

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
      </SheetContent>
    </Sheet>
  );
}

function FailedItemRow({
  item,
  role,
  onRequeue,
  pending,
  message,
}: {
  item: WorkItem;
  role: string | null;
  onRequeue: () => void;
  pending: boolean;
  message?: ItemMessage;
}) {
  return (
    <li className="flex flex-col gap-2 rounded-lg border border-zinc-200 p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono text-sm text-zinc-900">{item.case_number}</span>
        <span className="font-mono text-xs text-zinc-500">{item.completed_at ?? "—"}</span>
      </div>

      {/* D-04 verbatim, D-24 never dangerouslySetInnerHTML -- a plain text
          node in a scrollable monospace pre-wrapped block (long-text
          backstop). Partial backstop: a null/empty last_error renders "No
          error recorded" rather than a blank body. */}
      {item.last_error ? (
        <pre className="max-h-40 overflow-y-auto rounded border border-zinc-200 bg-zinc-50 p-2 font-mono text-xs whitespace-pre-wrap break-words text-zinc-900">
          {item.last_error}
        </pre>
      ) : (
        <p className="text-sm font-normal text-zinc-500">No error recorded</p>
      )}

      {message ? (
        message.kind === "info" ? (
          <p className="text-sm font-normal text-zinc-500">{message.text}</p>
        ) : (
          <InlineError message={message.text} />
        )
      ) : null}

      <div>
        {/* D-26: a labeled button, never a bare icon -- the AdminGate
            disables it with "Requires admin role" for a viewer; the real
            gate is server-side require_role("admin") (05-02, T-05-02). */}
        <AdminGate role={role}>
          <Button
            type="button"
            onClick={onRequeue}
            disabled={pending}
            className="bg-indigo-600 text-white hover:bg-indigo-700 focus-visible:ring-indigo-600/40"
          >
            {pending ? "Requeuing..." : "Requeue Item"}
          </Button>
        </AdminGate>
      </div>
    </li>
  );
}
