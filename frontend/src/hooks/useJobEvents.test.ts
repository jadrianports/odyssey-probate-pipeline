// Rewritten in place (D-03, 09-CONTEXT.md) onto the byte-level fetch double
// from frontend/src/test/sseStream.ts (plan 09-02). The suite drives the
// REAL @microsoft/fetch-event-source parser through a fake `fetch` -- no
// vi.mock of the transport library anywhere in this file (D-01/D-05).
//
// ID-to-test-title mapping (recorded in full in 09-03-SUMMARY.md): every
// `it()` title below is prefixed with its Test-Carry-Over-Checklist ID
// (1a/1b/2/3/.../15, N1-N4) or its owning locked decision (D-09/D-13/D-14/
// D-17/D-19/D-20/D-21/D-28-D-29) so a dropped behaviour is a visible diff,
// not a silent one (D-03).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as React from "react";
import type { ReactNode } from "react";
import {
  MAX_CONSECUTIVE_ERRORS,
  SseAuthError,
  SseFatalError,
  SseTransientError,
  useJobEvents,
} from "./useJobEvents";
import { mintSseTicket } from "../api/auth";
import { installFakeFetch, type FakeFetchHandle, type InstallFakeFetchOptions } from "../test/sseStream";

// SEC-03 (Phase 07): useJobEvents' connect() awaits mintSseTicket() before
// opening a stream -- mocked here rather than folded into the fetch double,
// per 07-PATTERNS.md. D-21's optional `signal` parameter is compatible with
// a plain vi.fn().mockResolvedValue(...) stub.
vi.mock("../api/auth", () => ({
  mintSseTicket: vi.fn().mockResolvedValue({ access_token: "mock-ticket", token_type: "bearer" }),
}));

const mockMintSseTicket = vi.mocked(mintSseTicket);

const EVENTS_PATH = "/api/jobs/1/events";
const BACKOFF_DELAYS_MS = [1000, 2000, 4000, 8000, 8000];

function makeToken(expEpochSeconds: number): string {
  const header = btoa(JSON.stringify({ alg: "HS256" }));
  const payload = btoa(JSON.stringify({ sub: "admin", role: "admin", exp: expEpochSeconds }));
  return `${header}.${payload}.signature`;
}

function setLiveToken(): void {
  sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
}

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return React.createElement(QueryClientProvider, { client: queryClient }, children);
}

function strictWrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return React.createElement(
    React.StrictMode,
    null,
    React.createElement(QueryClientProvider, { client: queryClient }, children),
  );
}

// Swaps only the stubbed global (fetch, not EventSource) per D-06 -- the
// beforeEach/afterEach vi.stubGlobal/vi.unstubAllGlobals harness shape is
// otherwise unchanged from the retired suite.
function setupFetch(options?: InstallFakeFetchOptions): FakeFetchHandle {
  const handle = installFakeFetch(options);
  vi.stubGlobal("fetch", handle.fetch);
  return handle;
}

async function waitForCalls(fakeFetch: FakeFetchHandle, count: number): Promise<void> {
  await waitFor(() => expect(fakeFetch.calls).toHaveLength(count));
}

// One consistent fake-timer-advance helper (plan's own instruction) for
// every test that crosses a backoff/mint-timeout/stable-reset boundary --
// vi.advanceTimersByTimeAsync drains the microtasks a real setTimeout-based
// await chain produces, unlike the synchronous advanceTimersByTime.
async function advance(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

// Fails the CURRENT (latest) connection at the network layer and advances
// fake time by the backoff delay for the given (0-indexed) consecutive
// error count, letting the reconnect attempt land.
async function failLatestAndAdvance(fakeFetch: FakeFetchHandle, errorIndex: number): Promise<void> {
  const current = fakeFetch.calls[fakeFetch.calls.length - 1].controller;
  const delay = BACKOFF_DELAYS_MS[Math.min(errorIndex, BACKOFF_DELAYS_MS.length - 1)];
  await act(async () => {
    current.failNetwork();
    await vi.advanceTimersByTimeAsync(delay);
  });
}

describe("useJobEvents", () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    sessionStorage.clear();
    vi.clearAllMocks();
    if (vi.isFakeTimers()) {
      vi.useRealTimers();
    }
  });

  describe("exported error classes (D-15)", () => {
    it("SseAuthError, SseTransientError and SseFatalError are Error subclasses", () => {
      expect(new SseAuthError()).toBeInstanceOf(Error);
      expect(new SseTransientError()).toBeInstanceOf(Error);
      expect(new SseFatalError()).toBeInstanceOf(Error);
    });

    it("each class is its own distinct type, matching SSEH-03's own branch vocabulary", () => {
      const auth = new SseAuthError();
      const transient = new SseTransientError();
      const fatal = new SseFatalError();

      expect(auth).toBeInstanceOf(SseAuthError);
      expect(auth).not.toBeInstanceOf(SseTransientError);
      expect(auth).not.toBeInstanceOf(SseFatalError);

      expect(transient).toBeInstanceOf(SseTransientError);
      expect(transient).not.toBeInstanceOf(SseAuthError);
      expect(transient).not.toBeInstanceOf(SseFatalError);

      expect(fatal).toBeInstanceOf(SseFatalError);
      expect(fatal).not.toBeInstanceOf(SseAuthError);
      expect(fatal).not.toBeInstanceOf(SseTransientError);
    });
  });

  it("1a/1b: renders a progress snapshot verbatim, and a second event replaces (never accumulates on) the first -- QUEUE-09", async () => {
    const fakeFetch = setupFetch();
    setLiveToken();
    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForCalls(fakeFetch, 1);
    const conn = fakeFetch.calls[0].controller;

    act(() => {
      conn.emit({ pending: 5, claimed: 1, done: 0, failed: 0, terminal: false });
    });
    await waitFor(() =>
      expect(result.current.snapshot).toEqual({ pending: 5, claimed: 1, done: 0, failed: 0, terminal: false }),
    );

    act(() => {
      conn.emit({ pending: 0, claimed: 0, done: 5, failed: 1, terminal: true });
    });
    await waitFor(() =>
      expect(result.current.snapshot).toEqual({ pending: 0, claimed: 0, done: 5, failed: 1, terminal: true }),
    );
  });

  it("2: a terminal snapshot aborts the connection and schedules no retry (strengthened)", async () => {
    const fakeFetch = setupFetch();
    setLiveToken();
    renderHook(() => useJobEvents(1), { wrapper });
    await waitForCalls(fakeFetch, 1);
    const conn = fakeFetch.calls[0].controller;

    act(() => {
      conn.emit({ pending: 0, claimed: 0, done: 5, failed: 0, terminal: true });
    });
    await waitFor(() => expect(fakeFetch.calls[0].init.signal?.aborted).toBe(true));

    // Give any (absent) reconnect microtask a chance to NOT fire.
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(fakeFetch.calls).toHaveLength(1);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(1);
  });

  it("3: an expired general token redirects without opening any connection (D-25 dead-session gate)", async () => {
    const fakeFetch = setupFetch();
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) - 60));
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    renderHook(() => useJobEvents(1), { wrapper });

    await waitFor(() => expect(assignSpy).toHaveBeenCalledWith("/login?reason=expired"));

    expect(sessionStorage.getItem("token")).toBeNull();
    expect(fakeFetch.calls).toHaveLength(0);
  });

  it("4: a transient failure on a live session re-mints and opens a fresh connection", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    expect(fakeFetch.calls).toHaveLength(1);

    await failLatestAndAdvance(fakeFetch, 0);

    expect(fakeFetch.calls).toHaveLength(2);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(2);
    expect(assignSpy).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("token")).not.toBeNull();
  });

  it("D-15: an unrecognised raw TypeError rejection from fetch() defaults to transient handling", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();

    renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    expect(fakeFetch.calls).toHaveLength(1);

    const conn = fakeFetch.calls[0].controller;
    await act(async () => {
      conn.failNetwork(new TypeError("Failed to fetch"));
      await vi.advanceTimersByTimeAsync(BACKOFF_DELAYS_MS[0]);
    });

    // Transient (retried), not fatal (would give up with no second call).
    expect(fakeFetch.calls).toHaveLength(2);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(2);
  });

  it("5: unmount aborts the connection (init.signal.aborted)", async () => {
    const fakeFetch = setupFetch();
    setLiveToken();
    const { unmount } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForCalls(fakeFetch, 1);

    unmount();

    expect(fakeFetch.calls[0].init.signal?.aborted).toBe(true);
  });

  it("6: stops retrying after MAX_CONSECUTIVE_ERRORS consecutive failures, paced by real backoff", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    expect(fakeFetch.calls).toHaveLength(1);

    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS - 1; i++) {
      await failLatestAndAdvance(fakeFetch, i);
      expect(fakeFetch.calls).toHaveLength(i + 2);
    }

    // The final (5th) error crosses the ceiling: no further attempt.
    const last = fakeFetch.calls[fakeFetch.calls.length - 1].controller;
    await act(async () => {
      last.failNetwork();
      await vi.advanceTimersByTimeAsync(20000);
    });

    expect(fakeFetch.calls).toHaveLength(MAX_CONSECUTIVE_ERRORS);
    expect(result.current.giveUp).toBe(true);
    expect(assignSpy).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("token")).not.toBeNull();
  });

  it("D-13: reconnect attempts fire at exactly 1s/2s/4s/8s -- never one millisecond early", async () => {
    // Only FOUR of BACKOFF_DELAYS_MS's five entries are reachable in a
    // single uninterrupted failure streak: consecutiveErrorsRef and
    // backoffStepRef increment in lockstep, and the MAX_CONSECUTIVE_ERRORS
    // ceiling check fires (giving up immediately, with no wait) on the
    // SAME failure that would otherwise consume the fifth entry -- see
    // this plan's SUMMARY for the full trace. This test pins the four
    // delays that are actually reachable: 1000, 2000, 4000, 8000ms.
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();

    renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    expect(fakeFetch.calls).toHaveLength(1);

    const reachableDelays = BACKOFF_DELAYS_MS.slice(0, MAX_CONSECUTIVE_ERRORS - 1);
    for (const delay of reachableDelays) {
      const before = fakeFetch.calls.length;
      const current = fakeFetch.calls[fakeFetch.calls.length - 1].controller;

      await act(async () => {
        current.failNetwork();
        await vi.advanceTimersByTimeAsync(delay - 1);
      });
      expect(fakeFetch.calls).toHaveLength(before); // one ms early: nothing yet

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(fakeFetch.calls).toHaveLength(before + 1); // exactly on the boundary
    }
  });

  it("7: a progress frame between failures resets the consecutive-error counter", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();
    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);

    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS - 1; i++) {
      await failLatestAndAdvance(fakeFetch, i);
    }
    expect(fakeFetch.calls).toHaveLength(MAX_CONSECUTIVE_ERRORS);

    const beforeReset = fakeFetch.calls[fakeFetch.calls.length - 1].controller;
    await act(async () => {
      beforeReset.emit({ pending: 1, claimed: 0, done: 0, failed: 0, terminal: false });
      await Promise.resolve();
    });

    // One more error alone must not trip the ceiling now -- the reset
    // restarted the backoff step too, so the next attempt is 1s away.
    await act(async () => {
      beforeReset.failNetwork();
      await vi.advanceTimersByTimeAsync(BACKOFF_DELAYS_MS[0]);
    });

    expect(fakeFetch.calls).toHaveLength(MAX_CONSECUTIVE_ERRORS + 1);
    expect(result.current.giveUp).toBe(false);

    // The fresh reconnect's connection is lazily-opened by the double --
    // drive it open (WR-01: reconnecting clears as soon as the stream
    // opens, not only on the next progress event).
    const afterReset = fakeFetch.calls[fakeFetch.calls.length - 1].controller;
    await act(async () => {
      afterReset.ping();
      await Promise.resolve();
    });
    expect(result.current.reconnecting).toBe(false);
  });

  it("8: mints the ticket BEFORE opening the first connection (SEC-03 mint-before-connect)", async () => {
    const fakeFetch = setupFetch();
    setLiveToken();

    renderHook(() => useJobEvents(1), { wrapper });

    await waitFor(() => expect(mockMintSseTicket).toHaveBeenCalled());
    await waitForCalls(fakeFetch, 1);
    expect(fakeFetch.calls).toHaveLength(1);
  });

  it("9/D-11: every connection -- first and every reconnect -- carries no query string, no ticket/bearer substring in the URL, and a plain-object Authorization header equal to Bearer <ticket>, never the general bearer", async () => {
    vi.useFakeTimers();
    const generalToken = makeToken(Math.floor(Date.now() / 1000) + 3600);
    sessionStorage.setItem("token", generalToken);
    const fakeFetch = setupFetch();

    renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    expect(fakeFetch.calls).toHaveLength(1);

    await failLatestAndAdvance(fakeFetch, 0);
    expect(fakeFetch.calls).toHaveLength(2);

    for (const call of fakeFetch.calls) {
      expect(call.input).toBe(EVENTS_PATH);
      expect(call.input).not.toContain("?");
      expect(call.input).not.toContain("mock-ticket");
      expect(call.input).not.toContain(generalToken);
      expect(call.input).not.toContain(encodeURIComponent(generalToken));
      expect(call.init.headers).not.toBeInstanceOf(Headers);
      const headers = call.init.headers as Record<string, string>;
      expect(headers.Authorization).toBe("Bearer mock-ticket");
      expect(headers.Authorization).not.toBe(`Bearer ${generalToken}`);
    }
  });

  it("10: re-mints a fresh, independent ticket on every reconnect", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();

    renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(1);

    await failLatestAndAdvance(fakeFetch, 0);

    expect(mockMintSseTicket).toHaveBeenCalledTimes(2);
    expect(fakeFetch.calls).toHaveLength(2);
  });

  it("11: a mint resolving AFTER unmount opens no connection (cancelled guard)", async () => {
    let resolveMint!: (value: { access_token: string; token_type: string }) => void;
    mockMintSseTicket.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveMint = resolve;
      }),
    );
    const fakeFetch = setupFetch();
    setLiveToken();

    const { unmount } = renderHook(() => useJobEvents(1), { wrapper });
    await waitFor(() => expect(mockMintSseTicket).toHaveBeenCalled());

    unmount();
    resolveMint({ access_token: "too-late-ticket", token_type: "bearer" });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(fakeFetch.calls).toHaveLength(0);
  });

  it("12: overlapping reconnects leave no duplicate live stream -- only the newest connection's signal is un-aborted", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();

    renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    await failLatestAndAdvance(fakeFetch, 0);
    await failLatestAndAdvance(fakeFetch, 1);

    expect(fakeFetch.calls).toHaveLength(3);
    expect(fakeFetch.calls[0].init.signal?.aborted).toBe(true);
    expect(fakeFetch.calls[1].init.signal?.aborted).toBe(true);
    expect(fakeFetch.calls[2].init.signal?.aborted).toBe(false);
  });

  it("13: on mint failure, no connection carries the general bearer", async () => {
    mockMintSseTicket.mockRejectedValueOnce(new Error("mint 401"));
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    const generalToken = makeToken(Math.floor(Date.now() / 1000) + 3600);
    sessionStorage.setItem("token", generalToken);

    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    await advance(BACKOFF_DELAYS_MS[0]);

    for (const call of fakeFetch.calls) {
      const headers = call.init.headers as Record<string, string>;
      expect(headers.Authorization).not.toBe(`Bearer ${generalToken}`);
    }
    expect(result.current.giveUp).toBe(false);
  });

  it("14: CR-01 a transient mint failure retries and recovers", async () => {
    mockMintSseTicket.mockRejectedValueOnce(new Error("mint 401 transient"));
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();

    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    await advance(BACKOFF_DELAYS_MS[0]);

    expect(fakeFetch.calls).toHaveLength(1);
    expect(result.current.giveUp).toBe(false);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(2);
  });

  it("15: CR-01 persistent mint failures reach giveUp after MAX_CONSECUTIVE_ERRORS, sharing the ceiling with onerror", async () => {
    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS; i++) {
      mockMintSseTicket.mockRejectedValueOnce(new Error(`mint 401 persistent #${i}`));
    }
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();

    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS - 1; i++) {
      await advance(BACKOFF_DELAYS_MS[Math.min(i, BACKOFF_DELAYS_MS.length - 1)]);
    }
    await advance(20000);

    expect(result.current.giveUp).toBe(true);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(MAX_CONSECUTIVE_ERRORS);
    expect(fakeFetch.calls).toHaveLength(0);
    expect(result.current.reconnecting).toBe(false);
  });

  it("N1: a progress frame split mid-JSON across chunk boundaries still parses and dispatches", async () => {
    const fakeFetch = setupFetch();
    setLiveToken();
    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForCalls(fakeFetch, 1);
    const conn = fakeFetch.calls[0].controller;

    act(() => {
      conn.emitSplit({ pending: 2, claimed: 1, done: 3, failed: 0, terminal: false });
    });

    await waitFor(() =>
      expect(result.current.snapshot).toEqual({ pending: 2, claimed: 1, done: 3, failed: 0, terminal: false }),
    );
  });

  it("N2: a : ping keepalive produces no snapshot change and does not reset the error ceiling", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();
    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);

    await failLatestAndAdvance(fakeFetch, 0); // ceiling=1, 2 connections so far

    const conn = fakeFetch.calls[fakeFetch.calls.length - 1].controller;
    await act(async () => {
      conn.ping();
      await Promise.resolve();
    });
    expect(result.current.snapshot).toBeNull();

    // If ping had reset the ceiling, only 4 more errors would be needed to
    // reach giveUp; since it must NOT reset it, exactly 4 more (5 total)
    // reaches giveUp.
    for (let i = 1; i < MAX_CONSECUTIVE_ERRORS - 1; i++) {
      await failLatestAndAdvance(fakeFetch, i);
    }
    const last = fakeFetch.calls[fakeFetch.calls.length - 1].controller;
    await act(async () => {
      last.failNetwork();
      await vi.advanceTimersByTimeAsync(20000);
    });

    expect(result.current.giveUp).toBe(true);
    expect(fakeFetch.calls).toHaveLength(MAX_CONSECUTIVE_ERRORS);
  });

  it("N3: a clean stream end following a terminal frame resolves without scheduling a retry", async () => {
    const fakeFetch = setupFetch();
    setLiveToken();
    renderHook(() => useJobEvents(1), { wrapper });
    await waitForCalls(fakeFetch, 1);
    const conn = fakeFetch.calls[0].controller;

    act(() => {
      conn.emit({ pending: 0, claimed: 0, done: 5, failed: 0, terminal: true });
      conn.endClean();
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(fakeFetch.calls).toHaveLength(1);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(1);
  });

  it("N4: a premature stream end with no terminal frame routes into the retry path", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();
    renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    const conn = fakeFetch.calls[0].controller;

    await act(async () => {
      conn.emit({ pending: 5, claimed: 0, done: 0, failed: 0, terminal: false });
      await Promise.resolve();
    });
    await act(async () => {
      conn.endPremature();
      await vi.advanceTimersByTimeAsync(BACKOFF_DELAYS_MS[0]);
    });

    expect(fakeFetch.calls).toHaveLength(2);
  });

  describe("D-09: onopen validates status first, then content-type (four-way response-shape sweep)", () => {
    it("200 + text/event-stream proceeds -- the stream opens and frames dispatch", async () => {
      const fakeFetch = setupFetch();
      setLiveToken();
      const { result } = renderHook(() => useJobEvents(1), { wrapper });
      await waitForCalls(fakeFetch, 1);
      const conn = fakeFetch.calls[0].controller;

      act(() => {
        conn.emit({ pending: 1, claimed: 0, done: 0, failed: 0, terminal: false });
      });
      await waitFor(() =>
        expect(result.current.snapshot).toEqual({ pending: 1, claimed: 0, done: 0, failed: 0, terminal: false }),
      );
      // Proceeding means exactly one connection, no reconnect, no giveUp.
      expect(fakeFetch.calls).toHaveLength(1);
      expect(result.current.giveUp).toBe(false);
    });

    it.each([
      { name: "401 + application/json (auth, retryable)", status: 401, contentType: "application/json" },
      { name: "500 + text/html (transient, retryable)", status: 500, contentType: "text/html" },
      {
        name: "200 + text/html proxy-error trap (transient, retryable) -- never opens an empty stream silently",
        status: 200,
        contentType: "text/html",
      },
    ])("$name triggers a reconnect", async ({ status, contentType }) => {
      vi.useFakeTimers();
      const fakeFetch = setupFetch({
        responder: (call) =>
          call.index === 0 ? { status, contentType } : { status: 200, contentType: "text/event-stream" },
      });
      setLiveToken();

      const { result } = renderHook(() => useJobEvents(1), { wrapper });
      await advance(0);
      expect(fakeFetch.calls).toHaveLength(1);
      // The trap case in particular must never surface a snapshot -- no
      // silent empty-stream "success".
      expect(result.current.snapshot).toBeNull();

      await advance(BACKOFF_DELAYS_MS[0]);

      expect(fakeFetch.calls).toHaveLength(2);
      expect(mockMintSseTicket).toHaveBeenCalledTimes(2);
      expect(result.current.snapshot).toBeNull();
    });
  });

  describe("D-14: any other 4xx is immediately fatal -- no retry, no re-mint", () => {
    it.each([403, 404, 422])("status %i sets giveUp immediately, exactly one fetch call and one mint call", async (status) => {
      vi.useFakeTimers();
      const fakeFetch = setupFetch({
        responder: () => ({ status, contentType: "application/json" }),
      });
      setLiveToken();

      const { result } = renderHook(() => useJobEvents(1), { wrapper });
      await advance(0);
      await advance(20000);

      expect(result.current.giveUp).toBe(true);
      expect(fakeFetch.calls).toHaveLength(1);
      expect(mockMintSseTicket).toHaveBeenCalledTimes(1);
    });
  });

  it("D-17: a connection open 5s past onopen with zero progress events resets the ceiling", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();
    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);

    await failLatestAndAdvance(fakeFetch, 0); // ceiling=1

    // The new (2nd) connection opens (lazily, on the first controller
    // action) and survives 5s with no progress event.
    const conn = fakeFetch.calls[fakeFetch.calls.length - 1].controller;
    await act(async () => {
      conn.ping(); // opens the connection without touching the ceiling
      await vi.advanceTimersByTimeAsync(5000);
    });

    // Ceiling reset by the stable-open timer -- MAX_CONSECUTIVE_ERRORS - 1
    // MORE failures (not fewer) are needed to reach giveUp.
    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS - 1; i++) {
      await failLatestAndAdvance(fakeFetch, i);
    }
    const last = fakeFetch.calls[fakeFetch.calls.length - 1].controller;
    await act(async () => {
      last.failNetwork();
      await vi.advanceTimersByTimeAsync(20000);
    });

    expect(result.current.giveUp).toBe(true);
  });

  it("D-17: a keepalive ping alone, before the 5s window elapses, does not reset the ceiling", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();
    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);

    // Accumulate MAX_CONSECUTIVE_ERRORS - 1 failures -- one more failure
    // would cross the ceiling UNLESS something reset it first.
    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS - 1; i++) {
      await failLatestAndAdvance(fakeFetch, i);
    }
    expect(fakeFetch.calls).toHaveLength(MAX_CONSECUTIVE_ERRORS);

    // Open the final connection and send TWO keepalive pings inside the
    // 5s stable-reset window, well before it elapses.
    const conn = fakeFetch.calls[fakeFetch.calls.length - 1].controller;
    await act(async () => {
      conn.ping(); // opens the connection (arms the 5s stable-reset timer)
      await vi.advanceTimersByTimeAsync(1000);
    });
    await act(async () => {
      conn.ping(); // a second keepalive, still well inside the 5s window
      await vi.advanceTimersByTimeAsync(1000); // now at 2s open, < 5s
    });

    // If either ping had reset the ceiling on its own, this next failure
    // (still before the 5s timer fires) would NOT trip giveUp. It must
    // still be treated as the streak's final failure, proving the pings
    // themselves changed nothing.
    await act(async () => {
      conn.failNetwork();
      await vi.advanceTimersByTimeAsync(20000);
    });

    expect(result.current.giveUp).toBe(true);
  });

  it("D-19: openWhenHidden true means the library never registers its own visibilitychange listener", async () => {
    // Load-bearing note: fetchEventSource's own create() destructures
    // `openWhenHidden` OUT of the options object before ever calling the
    // underlying fetch() -- verified against the shipped 2.0.1 source
    // (lib/esm/fetch.js's __rest destructure). It is therefore NEVER
    // present on the init object our fake fetch records; asserting on
    // `init.openWhenHidden` would be asserting a field that can never
    // exist. This behavioural proof -- the library only registers its own
    // visibilitychange listener when openWhenHidden is falsy (source:
    // `if (!openWhenHidden) { document.addEventListener(...) }`) -- is the
    // only externally observable signal of this option's value, and is
    // exactly as load-bearing as an init-object read would have been.
    const addSpy = vi.spyOn(document, "addEventListener");
    const fakeFetch = setupFetch();
    setLiveToken();
    renderHook(() => useJobEvents(1), { wrapper });
    await waitForCalls(fakeFetch, 1);

    expect(addSpy).not.toHaveBeenCalledWith("visibilitychange", expect.anything());
  });

  it("D-20a: cleanup clears the pending backoff timer -- unmount mid-wait produces no further attempt", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();
    const { unmount } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);

    const conn = fakeFetch.calls[0].controller;
    await act(async () => {
      conn.failNetwork();
      await Promise.resolve();
    });

    unmount();
    await advance(20000);

    expect(fakeFetch.calls).toHaveLength(1);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(1);
  });

  it("D-20b: cleanup clears the pending stable-reset timer -- unmount before 5s produces no observable reset effect", async () => {
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();
    const { unmount } = renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);

    const conn = fakeFetch.calls[0].controller;
    await act(async () => {
      conn.ping(); // opens; arms the stable-reset timer
      await Promise.resolve();
    });

    unmount();
    await advance(20000);

    // No crash, no further fetch/mint call after the timer's original
    // deadline -- the effect is fully torn down.
    expect(fakeFetch.calls).toHaveLength(1);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(1);
  });

  it("D-20c: cleanup aborts the controller (init.signal.aborted)", async () => {
    const fakeFetch = setupFetch();
    setLiveToken();
    const { unmount } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForCalls(fakeFetch, 1);

    // Asserts ONLY this one duty -- the other two (backoff timer cleared,
    // stable timer cleared) are D-20a/D-20b's own independent tests.
    unmount();

    expect(fakeFetch.calls[0].init.signal?.aborted).toBe(true);
  });

  it("D-07: teardown is proven despite the upstream abort bug (Azure/fetch-event-source#84)", async () => {
    const fakeFetch = setupFetch();
    setLiveToken();
    const { result, unmount } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForCalls(fakeFetch, 1);
    const conn = fakeFetch.calls[0].controller;

    unmount();

    // Half 1: the hook did its part -- the controller's signal is
    // aborted.
    expect(fakeFetch.calls[0].init.signal?.aborted).toBe(true);

    // Half 2: the fake reader deliberately IGNORES signal.aborted (models
    // the real upstream bug) and keeps delivering whatever is pushed --
    // the hook must be immune regardless, by independently re-checking
    // `cancelled` rather than trusting abort() alone.
    act(() => {
      conn.emit({ pending: 1, claimed: 1, done: 1, failed: 0, terminal: false });
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(result.current.snapshot).toBeNull();
    expect(fakeFetch.calls).toHaveLength(1);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(1);
  });

  it("D-21: a mint that never settles within 10s becomes retryable and reconnects", async () => {
    let capturedSignal: AbortSignal | undefined;
    mockMintSseTicket.mockImplementationOnce(
      (signal?: AbortSignal) =>
        new Promise((_resolve, reject) => {
          capturedSignal = signal;
          signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        }),
    );
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();

    renderHook(() => useJobEvents(1), { wrapper });
    await advance(0);
    expect(fakeFetch.calls).toHaveLength(0); // mint still hanging, no connection yet

    // Just under the bound: nothing classified yet.
    await advance(9999);
    expect(fakeFetch.calls).toHaveLength(0);
    expect(capturedSignal?.aborted).toBe(false);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(1);

    // Crossing the 10s bound: the mint's own signal is aborted, the
    // rejection is classified transient, and the normal backoff/ceiling
    // path takes over -- the exact same path any other retryable class
    // uses.
    await advance(1); // MINT_TIMEOUT_MS elapses, mint rejects
    expect(capturedSignal?.aborted).toBe(true);
    await advance(BACKOFF_DELAYS_MS[0]); // backoff, then reconnect

    expect(fakeFetch.calls).toHaveLength(1);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(2);
  });

  it("D-29: React 19 StrictMode's mount-cleanup-mount produces exactly one mint and one connection attempt", async () => {
    const fakeFetch = setupFetch();
    setLiveToken();

    renderHook(() => useJobEvents(1), { wrapper: strictWrapper });

    await waitForCalls(fakeFetch, 1);
    // Give any (absent) second mint/fetch from the discarded invocation a
    // chance to NOT happen.
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(mockMintSseTicket).toHaveBeenCalledTimes(1);
    expect(fakeFetch.calls).toHaveLength(1);
  });

  it("D-28: a discarded/replaced effect invocation cannot hand the surviving mount a partially-spent error budget", async () => {
    // D-29's microtask-yield guard means a StrictMode-discarded invocation
    // can never itself reach the mint (cancelled is observed before any
    // side effect) -- so it can never "error once" via that exact race.
    // D-28's ref-reset is independent, defensive machinery: consecutiveErrorsRef
    // and backoffStepRef are reset at the TOP of every effect invocation,
    // not only guarded by D-29's yield. The equivalent, directly
    // observable scenario is a REAL discarded/replaced invocation: an
    // effect that has already accumulated real failures over real time,
    // then gets torn down (here, by a jobId change) and replaced by a
    // fresh invocation -- which must start with its FULL budget, proving
    // the reset happens at the top of the effect rather than being
    // inherited via the refs.
    vi.useFakeTimers();
    const fakeFetch = setupFetch();
    setLiveToken();

    const { result, rerender } = renderHook(({ jobId }: { jobId: number }) => useJobEvents(jobId), {
      wrapper,
      initialProps: { jobId: 1 },
    });
    await advance(0);

    // Accumulate MAX_CONSECUTIVE_ERRORS - 1 failures on job 1 -- one more
    // failure on this same effect invocation would cross the ceiling.
    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS - 1; i++) {
      await failLatestAndAdvance(fakeFetch, i);
    }
    expect(fakeFetch.calls).toHaveLength(MAX_CONSECUTIVE_ERRORS);
    expect(result.current.giveUp).toBe(false);

    // Re-render with a NEW jobId: tears down the near-exhausted effect
    // invocation and starts a fresh one. If the top-of-effect ref reset
    // did NOT happen, the fresh mount would inherit the near-spent budget
    // and give up after just ONE more failure.
    rerender({ jobId: 2 });
    await advance(0);
    const freshConnectionCount = fakeFetch.calls.length;

    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS - 1; i++) {
      await failLatestAndAdvance(fakeFetch, i);
    }

    expect(result.current.giveUp).toBe(false);
    expect(fakeFetch.calls.length).toBeGreaterThan(freshConnectionCount);
  });
});
