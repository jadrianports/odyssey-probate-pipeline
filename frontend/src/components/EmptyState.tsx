import type { ReactNode } from "react";

// D-22: empty states are purposeful and point at the next action, so a
// fresh `docker compose up` (no job has ever run) reads as "nothing here
// yet" rather than "looks broken". One reusable heading + body (+ optional
// CTA) primitive for the verbatim 05-UI-SPEC empty-state copy across every
// view (Dashboard/Run history, Case table, Failed-item drawer).

export interface EmptyStateProps {
  heading: string;
  body: string;
  action?: ReactNode;
}

export function EmptyState({ heading, body, action }: EmptyStateProps) {
  return (
    <div className="flex flex-col items-center gap-2 rounded-lg border border-dashed border-zinc-200 bg-white px-6 py-12 text-center">
      <p className="text-xl font-semibold text-zinc-900">{heading}</p>
      <p className="text-sm font-normal text-zinc-500">{body}</p>
      {action ? <div className="mt-2">{action}</div> : null}
    </div>
  );
}
