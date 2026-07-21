// The one hand-rolled piece of realtime state in the app: subscribes to
// GET /jobs/{id}/events (src/api/sse.py) and renders each `progress`
// snapshot verbatim (QUEUE-09, Phase 4 D-27) -- never accumulates its own
// running counts from SSE deltas. Disarms the dead-token reconnect storm
// (D-25/Pitfall 2): EventSource can't read a 401 response body, so on
// error we decode the token's own exp claim client-side to tell a dead
// token (close + redirect) apart from a genuine network blip (let
// EventSource auto-reconnect per Phase 4 D-12's stateless-reconnect
// contract). WR-02 (05-REVIEW.md): a 401 not caused by expiry (rotated
// secret, revoked/tampered token) looks identical to a blip by exp alone --
// a MAX_CONSECUTIVE_ERRORS ceiling (reset by any live "progress" event)
// stops a persistently-failing connection from retrying forever.

import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { clearToken, getToken } from "../api/client";
import { decodeExp } from "./useAuth";

// Mirrors src/api/sse.py::_snapshot_event's payload exactly -- the same
// count_by_status() snapshot GET /jobs/{id} returns (D-27).
export interface ProgressSnapshot {
  pending: number;
  claimed: number;
  done: number;
  failed: number;
  terminal: boolean;
}

// D-20: throttle query invalidation to ~2s while a job is running, firing
// immediately when the terminal flag arrives.
const THROTTLE_MS = 2000;

// WR-02 (05-REVIEW.md): the exp-based dead-token check only recognizes
// actual expiration -- a 401 caused by anything else (a rotated
// JWT_SECRET, a revoked/tampered token) is indistinguishable from a
// genuine network blip by exp alone, since exp is still in the future. In
// that case the browser's native EventSource auto-reconnect would retry
// the same always-401 endpoint forever, with no cap and no user-facing way
// out short of a manual reload. This ceiling caps consecutive onerror
// events (reset by any successful "progress" event) and gives up --
// closing the connection for good -- once it's crossed.
export const MAX_CONSECUTIVE_ERRORS = 5;

export function useJobEvents(jobId: number) {
  const [snapshot, setSnapshot] = useState<ProgressSnapshot | null>(null);
  const [reconnecting, setReconnecting] = useState(false);
  const [giveUp, setGiveUp] = useState(false);
  const queryClient = useQueryClient();
  const lastInvalidateRef = useRef(0);
  const consecutiveErrorsRef = useRef(0);

  useEffect(() => {
    const token = getToken();
    if (!token) {
      return undefined;
    }

    // ?token= query param, not an Authorization header -- EventSource
    // cannot set custom headers (Phase 4 D-05).
    const source = new EventSource(
      `/api/jobs/${jobId}/events?token=${encodeURIComponent(token)}`,
    );

    source.addEventListener("progress", (event) => {
      consecutiveErrorsRef.current = 0; // WR-02: a live message resets the ceiling.
      setReconnecting(false);
      const data = JSON.parse((event as MessageEvent).data) as ProgressSnapshot;
      // QUEUE-09/D-27: render the snapshot verbatim -- never add/subtract
      // to a locally-held running total.
      setSnapshot(data);

      const now = Date.now();
      if (data.terminal || now - lastInvalidateRef.current > THROTTLE_MS) {
        lastInvalidateRef.current = now;
        void queryClient.invalidateQueries({ queryKey: ["jobs", jobId] });
        void queryClient.invalidateQueries({ queryKey: ["jobs", jobId, "items"] });
        void queryClient.invalidateQueries({ queryKey: ["jobs"] });
        void queryClient.invalidateQueries({ queryKey: ["cases"] });
      }

      if (data.terminal) {
        source.close();
      }
    });

    source.onerror = () => {
      // D-25's trap: EventSource cannot read a 401 response body -- with a
      // dead token it would otherwise auto-reconnect forever, an invisible
      // retry storm. Decode exp client-side to distinguish a dead token
      // from a network blip.
      const exp = decodeExp(token);
      if (exp !== null && Date.now() > exp) {
        source.close();
        clearToken();
        window.location.assign("/login?reason=expired");
        return;
      }

      // WR-02: any 401 NOT caused by expiry (rotated secret, revoked/
      // tampered token) looks identical to a network blip here -- cap
      // consecutive failures so a persistently-bad connection stops
      // retrying instead of storming the endpoint forever.
      consecutiveErrorsRef.current += 1;
      if (consecutiveErrorsRef.current >= MAX_CONSECUTIVE_ERRORS) {
        source.close();
        setReconnecting(false);
        setGiveUp(true);
        return;
      }

      // Genuine network blip -- EventSource auto-reconnects on its own
      // (Phase 4 D-12's stateless-reconnect contract); just reflect it.
      setReconnecting(true);
    };

    return () => {
      source.close();
    };
  }, [jobId, queryClient]);

  return { snapshot, reconnecting, giveUp };
}
