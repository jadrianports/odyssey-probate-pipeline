import * as React from "react";
import { Tooltip, TooltipContent, TooltipTrigger } from "./ui/tooltip";

const ADMIN_DISABLED_REASON = "Requires admin role";

export interface AdminGateProps {
  role: string | null;
  children: React.ReactElement<{ disabled?: boolean }>;
}

// D-26: admin-only controls render visible but disabled, with a stated
// reason -- never hidden. RBAC becomes a *visible feature*: a viewer sees
// exactly what an admin sees, minus a working button, with a stated reason
// on hover/focus. The disabled attribute here is a UX affordance only; the
// real gate is the server's require_role("admin") dependency (05-02),
// proven by a viewer-token test there -- never trust this component as a
// security boundary (see 05-07-PLAN.md threat_model T-05-02).
//
// The reason is exposed two ways so it never depends on Radix's
// hover-driven portal timing: an always-present aria-label/title (screen
// readers, and a stable DOM target), plus the shadcn Tooltip's visual
// hover/focus popover for sighted mouse users per 05-UI-SPEC's Registry
// Safety (tooltip block, D-26).
export function AdminGate({ role, children }: AdminGateProps) {
  if (role === "admin") {
    return children;
  }

  const disabledChild = React.cloneElement(children, { disabled: true });

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          tabIndex={0}
          role="group"
          aria-label={ADMIN_DISABLED_REASON}
          title={ADMIN_DISABLED_REASON}
          className="inline-flex cursor-not-allowed"
        >
          {disabledChild}
        </span>
      </TooltipTrigger>
      <TooltipContent>{ADMIN_DISABLED_REASON}</TooltipContent>
    </Tooltip>
  );
}
