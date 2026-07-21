// Locked 05-UI-SPEC status semantic colors (#Status semantic colors) --
// pending zinc-400 / claimed amber-500 / done emerald-500 / failed red-600
// (== Destructive). One palette, reused across the case table's row status,
// run history, and the failed-item drawer, so a status always renders the
// same color everywhere it appears (Phase 4 D-27's "same snapshot"
// guarantee, made visible). Colors are applied via direct Tailwind
// utilities on top of the shadcn Badge primitive -- never remapped shadcn
// semantic tokens (05-07/05-08 convention).
//
// `cases.case_status` (GET /cases) carries the Odyssey portal's own case
// status vocabulary (e.g. "Open"/"Closed") -- a different vocabulary from
// the pending/claimed/done/failed work-item processing states the locked
// palette above was defined for. This component is intentionally generic:
// it applies the locked color when the value IS one of the four canonical
// processing states (case-insensitive, so it's ready to reuse verbatim for
// run history / the failed-item drawer's work_item.status column), and
// falls back to a neutral secondary style for any other status string --
// never crashing or rendering blank on an unrecognized value.

import { Badge } from "./ui/badge";

const CANONICAL_STATUSES = ["pending", "claimed", "done", "failed"] as const;
type CanonicalStatus = (typeof CANONICAL_STATUSES)[number];

const STATUS_STYLES: Record<CanonicalStatus, string> = {
  pending: "bg-zinc-400 text-zinc-900",
  claimed: "bg-amber-500 text-zinc-900",
  done: "bg-emerald-500 text-white",
  failed: "bg-red-600 text-white",
};

const FALLBACK_STYLE = "bg-zinc-100 text-zinc-900";

function isCanonicalStatus(value: string): value is CanonicalStatus {
  return (CANONICAL_STATUSES as readonly string[]).includes(value);
}

export interface StatusBadgeProps {
  status: string | null;
}

export function StatusBadge({ status }: StatusBadgeProps) {
  const label = status ?? "unknown";
  const normalized = label.toLowerCase();
  const style = isCanonicalStatus(normalized) ? STATUS_STYLES[normalized] : FALLBACK_STYLE;

  return (
    <Badge data-status={normalized} className={style}>
      {label}
    </Badge>
  );
}
