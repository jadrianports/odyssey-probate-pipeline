// D-15: the submit form's replay-bound source of truth. Reads /healthz
// (src/api/health.py), which already knows whether it is in replay mode
// (Phase 4 D-16) and, when it is, discloses the exact date range every
// committed fixture covers end-to-end. Fails open: any fetch/parse error
// (including a 503 when db/redis themselves are down) resolves to "no
// replay range known" rather than throwing into the form -- the picker
// then simply behaves as an unconstrained live-mode picker, which is the
// safe default when health information itself is unavailable.

import { useQuery } from "@tanstack/react-query";
import { request } from "../api/client";

export interface ReplayRange {
  date_from: string; // MM/DD/YYYY, matches JobCreatePayload's format
  date_to: string;
}

interface HealthzResponse {
  db: boolean;
  redis: boolean;
  portal: string;
  replay_range?: ReplayRange;
}

async function fetchReplayRange(): Promise<ReplayRange | null> {
  try {
    const body = await request<HealthzResponse>("/healthz");
    return body.replay_range ?? null;
  } catch {
    return null;
  }
}

export function useReplayInfo() {
  const query = useQuery({
    queryKey: ["healthz", "replay_range"],
    queryFn: fetchReplayRange,
    // fetchReplayRange never throws -- nothing to retry.
    retry: false,
    staleTime: Infinity,
  });

  return {
    replayRange: query.data ?? null,
    isLoading: query.isLoading,
  };
}
