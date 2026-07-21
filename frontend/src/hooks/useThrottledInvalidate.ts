// D-20: query invalidation throttled to ~2s while a job is running, firing
// immediately when told the job reached a terminal state. SSE nudges on
// every item transition (~138x per a full run) -- throttling means rows
// appear steadily without a full list refetch on every nudge and without
// the table visibly reshuffling mid-read; the immediate terminal
// invalidation guarantees the final state is correct the instant the job
// finishes.

import { useCallback, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { QueryKey } from "@tanstack/react-query";

const THROTTLE_MS = 2000;

export function useThrottledInvalidate() {
  const queryClient = useQueryClient();
  const lastInvalidateRef = useRef(0);

  return useCallback(
    (queryKeys: QueryKey[], immediate = false) => {
      const now = Date.now();
      if (!immediate && now - lastInvalidateRef.current < THROTTLE_MS) {
        return;
      }
      lastInvalidateRef.current = now;
      for (const queryKey of queryKeys) {
        void queryClient.invalidateQueries({ queryKey });
      }
    },
    [queryClient],
  );
}
