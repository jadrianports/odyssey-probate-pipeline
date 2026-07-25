// The one hand-rolled piece of realtime state in the app: subscribes to
// GET /jobs/{id}/events (src/api/sse.py) and renders each `progress`
// snapshot verbatim (QUEUE-09, Phase 4 D-27) -- never accumulates its own
// running counts from SSE deltas.
//
// SEC-03 (Phase 07): the stream requires a short-TTL (~60s) scope=="sse"
// ticket (src/api/deps.py::get_current_user_sse, required_scope=SSE_SCOPE)
// -- the general API bearer is refused by the server. connect() mints a
// fresh ticket via mintSseTicket() (rides the general bearer, the ONE
// place it's used in this flow) immediately before opening each stream,
// and re-mints on every reconnect.
//
// Phase 09 (D-01/D-12/D-22): the transport is @microsoft/fetch-event-source
// carrying the ticket in a real `Authorization: Bearer` header -- never in
// a URL, query string or browser history (SSEH-01). The library delegates
// 100% of retry policy to the caller when onerror always re-throws (D-12):
// this hook owns the single reconnect state machine below -- one
// classification table (SseAuthError/SseTransientError/SseFatalError,
// D-15), one deterministic 1s/2s/4s/8s/8s backoff (D-13, no jitter), one
// schedule. The library's own opt-out-by-throwing retry is therefore
// unreachable by construction, closing the "library retries with a
// once-copied stale ticket" trap (D-12's rationale) and the old zero-delay
// recursion defect (D-13).
//
// The dead-SESSION check (decodeExp + redirect to /login?reason=expired)
// stays pinned to the GENERAL bearer's own exp, decided at the top of
// connect() -- it covers both mount and every reconnect. The ticket's own
// ~60s exp is never used to decide logout; it is a routine re-mint trigger.
//
// WR-01 (07-REVIEW.md): reconnecting clears as soon as the stream opens
// (onopen), not only on the next progress event -- an idle-but-healthy
// stream would otherwise keep showing "reconnecting..." after it has
// already recovered.
//
// WR-02 (05-REVIEW.md): a 401 not caused by session death (rotated secret,
// revoked/tampered token, or a mint failure) looks identical to a blip -- a
// MAX_CONSECUTIVE_ERRORS ceiling (reset by any live "progress" event, or by
// D-17's new 5s stable-open timer) stops a persistently-failing connection
// from retrying forever.
//
// CR-01 (07-REVIEW.md): a mint failure alone (no stream ever opened, so no
// onerror/onclose could otherwise fire) must still drive the SAME
// ceiling+backoff+reconnect the stream-side errors use -- Phase 09 folds
// this in by construction: the mint await sits inside the SAME try as
// fetchEventSource(), landing any mint failure in the identical catch
// below, rather than a parallel/unbounded recursion.

import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { fetchEventSource } from "@microsoft/fetch-event-source";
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

// D-20 (queryClient.ts throttle): unchanged this phase -- throttle query
// invalidation to ~2s while a job is running, firing immediately when the
// terminal flag arrives.
const THROTTLE_MS = 2000;

// D-13: deterministic backoff between reconnect attempts, no jitter --
// tests advance fake timers by exact known amounts. The base (1000ms)
// matches the library's own DefaultRetryInterval; the curve bridges ~23s,
// closing the old zero-delay-recursion defect that burned all five
// MAX_CONSECUTIVE_ERRORS attempts in tens of milliseconds.
const BACKOFF_DELAYS_MS = [1000, 2000, 4000, 8000, 8000];

// D-17: a connection that passes onopen and stays open this long with zero
// progress events is treated as healthy again -- resets the ceiling, same
// as a live progress event. A keepalive `: ping` comment cannot serve as
// this observable: the parser discards comments and dispatches no
// progress-typed message for one (see the carried-forward finding in
// 09-02-SUMMARY.md).
const STABLE_RESET_MS = 5000;

// D-21: client.ts::request()'s bare fetch() has no timeout, so a HUNG (not
// down) /sse-token call would otherwise leave await mintSseTicket() never
// settling -- upstream of onopen/onclose/onerror, so no branch could ever
// observe it. This bounds the mint with the effect's own controller.
const MINT_TIMEOUT_MS = 10000;

// WR-02 (05-REVIEW.md): a 401/mint-failure NOT caused by session expiry
// (a rotated JWT_SECRET, a revoked/tampered token, or a transient mint
// 401) is indistinguishable from a genuine network blip -- without a
// ceiling, the app-driven re-mint+reconnect loop (SEC-03) would retry
// forever. This ceiling caps consecutive failures (reset by any successful
// "progress" event or D-17's stable-open timer) and gives up once crossed.
export const MAX_CONSECUTIVE_ERRORS = 5;

// D-15: three named error classes, matching SSEH-03's own branch
// vocabulary so tests assert in the requirement's terms. Classified at the
// boundary that holds the facts (onopen has the Response; onclose knows
// whether a terminal frame was seen) and acted on exactly once, in
// connect()'s own catch (D-12).
export class SseAuthError extends Error {
  constructor(message = "SSE ticket rejected (401)") {
    super(message);
    this.name = "SseAuthError";
  }
}

export class SseTransientError extends Error {
  constructor(message = "SSE connection failed transiently") {
    super(message);
    this.name = "SseTransientError";
  }
}

export class SseFatalError extends Error {
  constructor(message = "SSE connection failed fatally") {
    super(message);
    this.name = "SseFatalError";
  }
}

export function useJobEvents(jobId: number) {
  const [snapshot, setSnapshot] = useState<ProgressSnapshot | null>(null);
  const [reconnecting, setReconnecting] = useState(false);
  const [giveUp, setGiveUp] = useState(false);
  const queryClient = useQueryClient();
  const lastInvalidateRef = useRef(0);
  const consecutiveErrorsRef = useRef(0);
  const backoffStepRef = useRef(0);

  useEffect(() => {
    // D-28: cancelled/controller/backoffTimer/stableTimer are per-EFFECT-
    // INVOCATION `let` bindings -- fresh every time this effect body runs
    // (mount, remount, or a StrictMode-discarded throwaway invocation),
    // cleared by that SAME invocation's own cleanup below. No generation-
    // counter ref; that would be equivalent machinery for the same
    // guarantee. consecutiveErrorsRef/backoffStepRef are refs and so
    // persist ACROSS invocations by design -- reset them here, at the top,
    // so a discarded invocation that had already spent part of its error
        // budget never hands the real mount a partially-spent one.
    let cancelled = false;
    let controller: AbortController | null = null;
    let backoffTimer: ReturnType<typeof setTimeout> | null = null;
    let stableTimer: ReturnType<typeof setTimeout> | null = null;
    consecutiveErrorsRef.current = 0;
    backoffStepRef.current = 0;

    async function connect(): Promise<void> {
      const mainToken = getToken();
      if (!mainToken) {
        return;
      }

      // DEAD-SESSION GATE: pinned to the GENERAL bearer's own exp -- this
      // is the ONLY logout trigger, never the short-lived ticket's exp.
      // Runs on mount AND every reconnect, synchronously, before the
      // StrictMode discard-safety yield below -- it has no side effect
      // beyond a possibly-redundant (idempotent) redirect, so running it
      // on a throwaway invocation too is harmless.
      const mainExp = decodeExp(mainToken);
      if (mainExp !== null && Date.now() > mainExp) {
        clearToken();
        window.location.assign("/login?reason=expired");
        return;
      }

      // D-29: React 19 StrictMode runs mount -> cleanup -> mount
      // synchronously in ONE commit. Without this yield, a discarded
      // invocation's synchronous prefix (the dead-session gate above) runs
      // to completion and reaches the mint before `cancelled` is ever set
      // -- two mints, two connections, for one visible mount. Any `await`
      // defers to the microtask queue, which drains AFTER that whole
      // commit, so by the time this resumes, the discarded invocation's
      // own cleanup has already flipped `cancelled = true`. Do not remove
      // this line -- it looks like dead code and is not.
      await Promise.resolve();
      if (cancelled) return;

      controller = new AbortController();
      const attemptController = controller;
      let sawTerminalFrame = false;
      let mintTimer: ReturnType<typeof setTimeout> | null = setTimeout(() => {
        attemptController.abort();
      }, MINT_TIMEOUT_MS);

      try {
        // MINT (SEC-03/D-21): a fresh ~60s scope=="sse" ticket, minted
        // fresh for every connect()/reconnect -- the general bearer is
        // used ONLY to reach mintSseTicket() (via request()'s existing
        // Authorization attachment); it never itself rides in the stream
        // request. Bounded by mintTimer above so a hung (not down)
        // /sse-token call can't stall this state machine forever.
        const result = await mintSseTicket(attemptController.signal);
        if (mintTimer) {
          clearTimeout(mintTimer);
          mintTimer = null;
        }
        if (cancelled) return;
        const ticket = result.access_token;

        await fetchEventSource(`/api/jobs/${jobId}/events`, {
          // A credential carried as a URL query parameter is exactly what
          // this phase retires (SSEH-01) -- the ticket rides ONLY here, in
          // a real Authorization header, on a URL with no query string at
          // all. `headers` MUST be a plain string-to-string record: a
          // Headers instance is silently ignored by the library, which
          // would strip the credential entirely.
          headers: { Authorization: `Bearer ${ticket}` },
          signal: attemptController.signal,
          // D-19: without this, the library's own onVisibilityChange()
          // aborts and re-creates the request on every tab-hide/tab-show,
          // reusing the headers object it copied once outside create() --
          // any absence longer than the ticket's ~60s TTL guarantees a
          // 401, a ceiling increment and a backoff wait, and the abort
          // listener it registers leaves the awaited promise hanging on
          // tab-hide. Setting true preserves native EventSource's
          // background-tab behaviour and makes "one connect() call
          // produces exactly one create()" exactly true.
          openWhenHidden: true,

          // Pattern 1 (D-09): status first, then content-type. A supplied
          // onopen REPLACES the library's own built-in content-type check
          // entirely -- omitting the check below would let a 200 HTML
          // proxy error page "succeed" as an empty stream: connection
          // opens, no events ever arrive, no error fires, the progress bar
          // freezes silently with nothing in the network tab to explain
          // why.
          async onopen(response) {
            if (response.status === 401) {
              throw new SseAuthError();
            }
            if (!response.ok) {
              if (response.status >= 400 && response.status < 500) {
                // Any other 4xx -- 403/404/422/etc: a fresh ticket for the
                // same user cannot change this answer (D-14).
                throw new SseFatalError(`unexpected status ${response.status}`);
              }
              // 5xx and anything else non-ok: transient, retryable.
              throw new SseTransientError(`unexpected status ${response.status}`);
            }
            const contentType = response.headers.get("content-type") ?? "";
            if (!contentType.startsWith("text/event-stream")) {
              throw new SseTransientError(`unexpected content-type ${contentType}`);
            }
            if (cancelled) return;
            // WR-01 (07-REVIEW.md): clear reconnecting as soon as the
            // stream opens, rather than waiting for the next progress
            // event.
            setReconnecting(false);
            // D-17: an additional ceiling-reset trigger -- a connection
            // that stays open this long with zero progress events is
            // healthy, not stuck.
            stableTimer = setTimeout(() => {
              consecutiveErrorsRef.current = 0;
              backoffStepRef.current = 0;
            }, STABLE_RESET_MS);
          },

          onmessage(event) {
            if (cancelled) return;
            // The real library's parser dispatches onmessage on ANY
            // blank-line-terminated frame, including the `: ping`
            // keepalive comment's own terminator (event/data both empty
            // strings) -- there is no library-level early return on empty
            // data. Filter here rather than assume the library silently
            // swallows comment frames (09-02-SUMMARY.md finding).
            if (event.event !== "progress") return;

            // WR-02/D-17: a live progress message resets both the
            // consecutive-error ceiling and the backoff step -- a healthy
            // reconnect is a fresh start, not a continuation of the prior
            // failure streak.
            consecutiveErrorsRef.current = 0;
            backoffStepRef.current = 0;
            setReconnecting(false);

            const data = JSON.parse(event.data) as ProgressSnapshot;
            // QUEUE-09/D-27: render the snapshot verbatim -- never
            // add/subtract to a locally-held running total.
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
              sawTerminalFrame = true;
              // Abort our own controller: the library's inputSignal abort
              // listener resolves fetchEventSource()'s promise cleanly
              // right away, so the catch below's retry table is never
              // reached (D-14's "silent done" class).
              attemptController.abort();
            }
          },

          onclose() {
            if (cancelled) return;
            if (!sawTerminalFrame) {
              // The stream ended without ever seeing a terminal frame --
              // routes through onerror into the SAME catch below (D-15:
              // "throwing from onclose routes through onerror into the
              // same catch"), taking the retry path (D-14).
              throw new SseTransientError("premature close");
            }
            // Clean close after a terminal frame: return normally -- no
            // throw, no retry scheduled.
          },

          onerror(err) {
            // D-12: ALWAYS re-throw, on every path, never return a value.
            // Returning a number/undefined here means "keep retrying on
            // the library's OWN schedule", re-firing with the ticket that
            // just failed (headers are copied once, outside create()).
            // Always-throwing makes that unreachable by construction --
            // there is exactly one retry schedule in this whole system,
            // the one below.
            throw err;
          },
        });
        // Clean resolution (terminal-frame abort, or a clean onclose after
        // one): no retry.
        if (stableTimer) {
          clearTimeout(stableTimer);
          stableTimer = null;
        }
      } catch (err) {
        if (mintTimer) {
          clearTimeout(mintTimer);
          mintTimer = null;
        }
        if (stableTimer) {
          clearTimeout(stableTimer);
          stableTimer = null;
        }
        if (cancelled) return;

        // D-12/D-14/D-15: the ONE decision table. Every retryable origin
        // (401 via SseAuthError, other non-2xx/wrong-content-type via
        // SseTransientError, a premature onclose via SseTransientError, a
        // raw fetch()/mint rejection, a timed-out mint's AbortError, or
        // any other unrecognised error) lands here identically -- only
        // SseFatalError (an unretryable 4xx) short-circuits straight to
        // giveUp.
        if (err instanceof SseFatalError) {
          setReconnecting(false);
          setGiveUp(true);
          return;
        }

        consecutiveErrorsRef.current += 1;
        if (consecutiveErrorsRef.current >= MAX_CONSECUTIVE_ERRORS) {
          setReconnecting(false);
          setGiveUp(true);
          return;
        }

        setReconnecting(true);
        // D-20: wait, THEN mint -- the delay elapses first, cancelled is
        // re-checked, and only then does the next connect() invocation
        // mint, so the ticket is freshest at the moment of use.
        const delay = BACKOFF_DELAYS_MS[Math.min(backoffStepRef.current, BACKOFF_DELAYS_MS.length - 1)];
        backoffStepRef.current += 1;
        await new Promise<void>((resolve) => {
          backoffTimer = setTimeout(resolve, delay);
        });
        backoffTimer = null;
        if (cancelled) return;
        void connect();
      }
    }

    void connect();

    return () => {
      // D-20: three cleanup duties (up from the pre-Phase-09 two) -- a
      // pending backoff must never survive unmount, and neither must a
      // pending stable-reset timer.
      cancelled = true;
      if (backoffTimer) {
        clearTimeout(backoffTimer);
      }
      if (stableTimer) {
        clearTimeout(stableTimer);
      }
      // Pitfall 2 / D-07 (Azure/fetch-event-source#84): abort() does NOT
      // reliably stop the underlying reader from delivering more bytes --
      // every callback above independently re-checks `cancelled` before
      // acting on a frame, so the hook is immune regardless of whether the
      // network layer actually honours this abort.
      controller?.abort();
    };
  }, [jobId, queryClient]);

  return { snapshot, reconnecting, giveUp };
}
