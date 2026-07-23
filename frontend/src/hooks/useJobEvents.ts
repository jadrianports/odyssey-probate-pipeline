// The one hand-rolled piece of realtime state in the app: subscribes to
// GET /jobs/{id}/events (src/api/sse.py) and renders each `progress`
// snapshot verbatim (QUEUE-09, Phase 4 D-27) -- never accumulates its own
// running counts from SSE deltas.
//
// SEC-03 (Phase 07): the stream now requires a short-TTL (~60s)
// scope=="sse" ticket (src/api/deps.py::get_current_user_from_query,
// required_scope=SSE_SCOPE) -- the general API bearer is refused by the
// server. connect() mints a fresh ticket via mintSseTicket() (rides the
// general bearer, the ONE place it's used in this flow) immediately
// before constructing each EventSource, and re-mints on every reconnect.
// This replaces the browser's native EventSource auto-reconnect for the
// "live session, transient blip" branch (RESEARCH Pitfall 1): a ~60s
// ticket baked into the URL goes stale well within many jobs' runtime, and
// native reconnect has no way to refresh a value it doesn't own -- it
// would just keep retrying the same now-401'd URL forever (the exact
// WR-02 storm the error ceiling below was built to catch), silently
// stalling any job over ~60s.
//
// The dead-SESSION check (decodeExp + redirect to /login?reason=expired)
// stays pinned to the GENERAL bearer's own exp, decided at the top of
// connect() -- it now covers both mount and every reconnect (folded from
// the old onerror-only check). The ticket's own ~60s exp is never used to
// decide logout; it is a routine re-mint trigger (RESEARCH Anti-Patterns).
// WR-02 (05-REVIEW.md): a 401 not caused by session death (rotated
// secret, revoked/tampered token, or a mint failure) looks identical to a
// blip -- a MAX_CONSECUTIVE_ERRORS ceiling (reset by any live "progress"
// event) stops a persistently-failing connection from retrying forever.

import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { mintSseTicket } from "../api/auth";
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

// WR-02 (05-REVIEW.md): a 401/mint-failure NOT caused by session expiry
// (a rotated JWT_SECRET, a revoked/tampered token, or a transient mint
// 401) is indistinguishable from a genuine network blip -- without a
// ceiling, the app-driven re-mint+reconnect loop (SEC-03) would retry
// forever. This ceiling caps consecutive onerror/mint-failure events
// (reset by any successful "progress" event) and gives up once crossed.
export const MAX_CONSECUTIVE_ERRORS = 5;

export function useJobEvents(jobId: number) {
  const [snapshot, setSnapshot] = useState<ProgressSnapshot | null>(null);
  const [reconnecting, setReconnecting] = useState(false);
  const [giveUp, setGiveUp] = useState(false);
  const queryClient = useQueryClient();
  const lastInvalidateRef = useRef(0);
  const consecutiveErrorsRef = useRef(0);

  useEffect(() => {
    let cancelled = false;
    let source: EventSource | null = null;

    async function connect() {
      const mainToken = getToken();
      if (!mainToken) {
        return;
      }

      // DEAD-SESSION GATE (relocated from onerror, SEC-03): pinned to the
      // GENERAL bearer's own exp -- this is the ONLY logout trigger, never
      // the short-lived ticket's exp. Runs on mount AND every reconnect,
      // since onerror now calls connect() again instead of relying on
      // native auto-reconnect.
      const mainExp = decodeExp(mainToken);
      if (mainExp !== null && Date.now() > mainExp) {
        clearToken();
        window.location.assign("/login?reason=expired");
        return;
      }

      // MINT (SEC-03): a fresh ~60s scope=="sse" ticket, minted fresh for
      // every connect()/reconnect -- the general bearer is used ONLY to
      // reach mintSseTicket() (via request()'s existing Authorization
      // attachment); it never itself goes into ?token=.
      let ticket: string;
      try {
        const result = await mintSseTicket();
        ticket = result.access_token;
      } catch {
        // Mint failed even though the session looked alive (rotated
        // secret, revoked token, transient 401/network error). Do NOT
        // fall back to the general bearer in ?token= -- that would
        // silently reopen the exact exposure this phase closes. Surface
        // it through the existing WR-02 ceiling instead.
        //
        // CR-01 (07-REVIEW.md): no EventSource exists in this branch, so
        // source.onerror can never fire to drive the next attempt --
        // without an explicit connect() recursion here (mirroring the
        // onerror handler below), a single transient /sse-token failure
        // would stall the stream forever with reconnecting=true and
        // giveUp never reached. Route through the SAME ceiling+recursion
        // the onerror path uses, not a parallel/unbounded loop.
        if (cancelled) return;
        consecutiveErrorsRef.current += 1;
        if (consecutiveErrorsRef.current >= MAX_CONSECUTIVE_ERRORS) {
          setReconnecting(false);
          setGiveUp(true);
          return;
        }
        setReconnecting(true);
        void connect();
        return;
      }

      // BACKSTOP GUARD (RESEARCH A4): a mint that resolves after
      // unmount/close must open no EventSource, and must not race a
      // newer connect() call.
      if (cancelled) return;

      // ?token= query param, not an Authorization header -- EventSource
      // cannot set custom headers (Phase 4 D-05). Only the short-lived
      // ticket is ever placed here (SC-4).
      source = new EventSource(
        `/api/jobs/${jobId}/events?token=${encodeURIComponent(ticket)}`,
      );
      // WR-01 (07-REVIEW.md): clear reconnecting as soon as the new
      // EventSource is open, rather than waiting for the next "progress"
      // event -- an idle-but-healthy stream (no fresh progress yet)
      // would otherwise keep showing "reconnecting..." after it has
      // already recovered. The progress listener below still clears it
      // too, so this is a no-op on subsequent live events.
      setReconnecting(false);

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
          source?.close();
        }
      });

      source.onerror = () => {
        // SEC-03/RESEARCH Pitfall 1: close FIRST to stop the browser's own
        // native auto-reconnect against the now-stale ticket URL -- a
        // ~60s ticket goes stale well within most jobs' runtime, and
        // native reconnect can't refresh a value baked into a URL it
        // doesn't own. The app re-mints and reopens itself instead.
        source?.close();

        // WR-02: any error not explained by the dead-session gate above
        // (already checked at the top of THIS connect() call, and
        // re-checked on every re-mint call below) looks identical to a
        // network blip here -- cap consecutive failures so a
        // persistently-bad connection stops retrying instead of storming
        // the endpoint forever.
        consecutiveErrorsRef.current += 1;
        if (consecutiveErrorsRef.current >= MAX_CONSECUTIVE_ERRORS) {
          setReconnecting(false);
          setGiveUp(true);
          return;
        }

        // D-25 branch, folded for SEC-03: re-mint a fresh ticket and open
        // a brand-new EventSource -- the single reconnect path, no
        // reliance on native auto-reconnect anywhere.
        setReconnecting(true);
        void connect();
      };
    }

    void connect();

    return () => {
      cancelled = true;
      source?.close();
    };
  }, [jobId, queryClient]);

  return { snapshot, reconnecting, giveUp };
}
