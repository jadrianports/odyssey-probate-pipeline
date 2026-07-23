import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as React from "react";
import type { ReactNode } from "react";
import { MAX_CONSECUTIVE_ERRORS, useJobEvents } from "./useJobEvents";
import { mintSseTicket } from "../api/auth";

// SEC-03 (Phase 07): useJobEvents' connect() now awaits mintSseTicket()
// before constructing an EventSource, so the first (and every
// re-minted) instance appears only after this mock promise resolves --
// mocked here rather than folded into MockEventSource, per
// 07-PATTERNS.md.
vi.mock("../api/auth", () => ({
  mintSseTicket: vi.fn().mockResolvedValue({ access_token: "mock-ticket", token_type: "bearer" }),
}));

const mockMintSseTicket = vi.mocked(mintSseTicket);

// Single mocked EventSource class (Vitest + jsdom, no real network, no
// MSW) -- addEventListener("progress", ...) + a settable onerror, per
// 05-RESEARCH.md Pattern 1.
class MockEventSource {
  static instances: MockEventSource[] = [];
  url: string;
  onerror: ((event: Event) => void) | null = null;
  private listeners: Record<string, Array<(event: MessageEvent) => void>> = {};
  closed = false;

  constructor(url: string) {
    this.url = url;
    MockEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void): void {
    (this.listeners[type] ??= []).push(listener);
  }

  close(): void {
    this.closed = true;
  }

  emit(type: string, data: unknown): void {
    for (const listener of this.listeners[type] ?? []) {
      listener({ data: JSON.stringify(data) } as MessageEvent);
    }
  }

  triggerError(): void {
    this.onerror?.(new Event("error"));
  }
}

function makeToken(expEpochSeconds: number): string {
  const header = btoa(JSON.stringify({ alg: "HS256" }));
  const payload = btoa(JSON.stringify({ sub: "admin", role: "admin", exp: expEpochSeconds }));
  return `${header}.${payload}.signature`;
}

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return React.createElement(QueryClientProvider, { client: queryClient }, children);
}

// Awaits the mint-before-connect handshake (SEC-03): connect() is async,
// so the Nth EventSource instance only exists once its mint promise has
// resolved and the microtask queue has drained.
async function waitForInstanceCount(count: number): Promise<void> {
  await waitFor(() => expect(MockEventSource.instances).toHaveLength(count));
}

describe("useJobEvents", () => {
  beforeEach(() => {
    MockEventSource.instances = [];
    vi.stubGlobal("EventSource", MockEventSource);
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    sessionStorage.clear();
    vi.clearAllMocks();
  });

  it("renders a progress snapshot verbatim, and a second event replaces (never accumulates on) the first -- QUEUE-09", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForInstanceCount(1);
    const source = MockEventSource.instances[0];

    act(() => {
      source.emit("progress", { pending: 5, claimed: 1, done: 0, failed: 0, terminal: false });
    });
    expect(result.current.snapshot).toEqual({
      pending: 5,
      claimed: 1,
      done: 0,
      failed: 0,
      terminal: false,
    });

    act(() => {
      source.emit("progress", { pending: 0, claimed: 0, done: 5, failed: 1, terminal: true });
    });
    expect(result.current.snapshot).toEqual({
      pending: 0,
      claimed: 0,
      done: 5,
      failed: 1,
      terminal: true,
    });
  });

  it("closes the EventSource when a terminal snapshot arrives", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    renderHook(() => useJobEvents(1), { wrapper });
    await waitForInstanceCount(1);
    const source = MockEventSource.instances[0];

    act(() => {
      source.emit("progress", { pending: 0, claimed: 0, done: 5, failed: 0, terminal: true });
    });

    expect(source.closed).toBe(true);
  });

  it("on connect() with an expired general token: redirects without opening any EventSource (D-25 dead-session gate)", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) - 60));
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    renderHook(() => useJobEvents(1), { wrapper });

    // SEC-03: the dead-session gate now runs at the TOP of connect(),
    // BEFORE any mint/EventSource construction -- there is no onerror to
    // trigger, and no instance is ever created.
    await waitFor(() => expect(assignSpy).toHaveBeenCalledWith("/login?reason=expired"));

    expect(sessionStorage.getItem("token")).toBeNull();
    expect(MockEventSource.instances).toHaveLength(0);
  });

  it("on onerror with a live token: closes the stale source, re-mints, and opens a fresh EventSource (SEC-03 re-mint, replaces D-12 native auto-reconnect)", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForInstanceCount(1);
    const firstSource = MockEventSource.instances[0];

    act(() => {
      firstSource.triggerError();
    });

    // The old source is closed immediately (stops native auto-reconnect
    // against the now-stale ticket URL) and a SECOND instance opens once
    // the re-mint resolves.
    expect(firstSource.closed).toBe(true);
    await waitForInstanceCount(2);

    // WR-01 (07-REVIEW.md): reconnecting is cleared as soon as the new
    // EventSource is constructed -- it no longer waits for the next
    // "progress" event to report the stream healthy again.
    expect(result.current.reconnecting).toBe(false);
    expect(assignSpy).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("token")).not.toBeNull();
  });

  it("closes the source on unmount", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    const { unmount } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForInstanceCount(1);
    const source = MockEventSource.instances[0];

    unmount();

    expect(source.closed).toBe(true);
  });

  // WR-02 (05-REVIEW.md): a 401 NOT caused by session expiry (rotated
  // JWT_SECRET, revoked/tampered token, or a persistent mint failure) is
  // indistinguishable from a network blip -- without a ceiling, the
  // app-driven re-mint+reconnect loop (SEC-03) would retry forever. A
  // consecutive-error ceiling caps this instead.
  it("stops retrying after MAX_CONSECUTIVE_ERRORS consecutive onerror events with a live (non-expired) token", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForInstanceCount(1);

    // Each onerror closes the current (latest) instance and, below the
    // ceiling, re-mints a new one -- follow the successive instances.
    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS; i++) {
      const current = MockEventSource.instances[MockEventSource.instances.length - 1];
      const expectedCountAfter =
        i < MAX_CONSECUTIVE_ERRORS - 1
          ? MockEventSource.instances.length + 1
          : MockEventSource.instances.length; // the final error does not open a new instance
      act(() => {
        current.triggerError();
      });
      if (expectedCountAfter > MockEventSource.instances.length) {
        await waitForInstanceCount(expectedCountAfter);
      } else {
        // Ceiling reached -- give any (absent) re-mint microtask a chance
        // to NOT fire, then assert no new instance appeared.
        await act(async () => {
          await Promise.resolve();
        });
      }
    }

    const lastSource = MockEventSource.instances[MockEventSource.instances.length - 1];
    expect(lastSource.closed).toBe(true);
    expect(result.current.giveUp).toBe(true);
    // Never mistaken for the dead-session (expired) case -- no redirect,
    // token untouched.
    expect(assignSpy).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("token")).not.toBeNull();
  });

  it("resets the consecutive-error counter when a progress event arrives between errors", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    await waitForInstanceCount(1);

    // MAX_CONSECUTIVE_ERRORS - 1 errors, each below the ceiling: each one
    // closes the current instance and re-mints a fresh one.
    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS - 1; i++) {
      const current = MockEventSource.instances[MockEventSource.instances.length - 1];
      act(() => {
        current.triggerError();
      });
      await waitForInstanceCount(i + 2);
    }

    // A live progress event on the CURRENT (latest) instance resets the
    // ceiling before the last error.
    const beforeReset = MockEventSource.instances[MockEventSource.instances.length - 1];
    act(() => {
      beforeReset.emit("progress", { pending: 1, claimed: 0, done: 0, failed: 0, terminal: false });
    });

    // One more error alone must not trip the ceiling -- the progress
    // event reset the consecutive count, so a fresh reconnect opens.
    const countBeforeLastError = MockEventSource.instances.length;
    act(() => {
      beforeReset.triggerError();
    });
    await waitForInstanceCount(countBeforeLastError + 1);

    expect(result.current.giveUp).toBe(false);
    // WR-01: the fresh reconnect's EventSource construction clears
    // reconnecting immediately, same as the other onerror-recovery case.
    expect(result.current.reconnecting).toBe(false);
  });

  // --- SEC-03 forward coverage (Task 3) ---------------------------------

  it("mints the ticket BEFORE constructing the first EventSource (SEC-03 mint-before-connect)", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));

    renderHook(() => useJobEvents(1), { wrapper });

    await waitFor(() => expect(mockMintSseTicket).toHaveBeenCalled());
    // The mint promise must have already resolved (mint-BEFORE-connect,
    // not mint-in-parallel-with-connect) before the instance exists.
    await waitForInstanceCount(1);
    expect(MockEventSource.instances).toHaveLength(1);
  });

  it("the constructed URL carries the mocked ticket and NEVER the general bearer (SC-4, general bearer never in ?token=)", async () => {
    const generalToken = makeToken(Math.floor(Date.now() / 1000) + 3600);
    sessionStorage.setItem("token", generalToken);

    renderHook(() => useJobEvents(1), { wrapper });
    await waitForInstanceCount(1);

    const url = MockEventSource.instances[0].url;
    expect(url).toContain("mock-ticket");
    expect(url).not.toContain(encodeURIComponent(generalToken));
    expect(url).not.toContain(generalToken);
  });

  it("re-mints a fresh, independent ticket on every reconnect (re-mint idempotency)", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));

    renderHook(() => useJobEvents(1), { wrapper });
    await waitForInstanceCount(1);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(1);

    const firstSource = MockEventSource.instances[0];
    act(() => {
      firstSource.triggerError();
    });
    await waitForInstanceCount(2);

    // A second, independent mint call was made for the reconnect --
    // repeated mints are safe with no shared client state to corrupt.
    expect(mockMintSseTicket).toHaveBeenCalledTimes(2);
    expect(MockEventSource.instances[1].url).toContain("mock-ticket");
  });

  it("a mint resolving AFTER unmount opens NO EventSource (concurrency backstop, cancelled guard)", async () => {
    let resolveMint!: (value: { access_token: string; token_type: string }) => void;
    mockMintSseTicket.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveMint = resolve;
      }),
    );
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));

    const { unmount } = renderHook(() => useJobEvents(1), { wrapper });
    await waitFor(() => expect(mockMintSseTicket).toHaveBeenCalled());

    unmount();
    resolveMint({ access_token: "too-late-ticket", token_type: "bearer" });
    // Let the resolved mint promise's continuation (if any) run.
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(MockEventSource.instances).toHaveLength(0);
  });

  it("overlapping reconnects leave no duplicate open stream (only the latest instance unclosed)", async () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));

    renderHook(() => useJobEvents(1), { wrapper });
    await waitForInstanceCount(1);

    act(() => {
      MockEventSource.instances[0].triggerError();
    });
    await waitForInstanceCount(2);

    act(() => {
      MockEventSource.instances[1].triggerError();
    });
    await waitForInstanceCount(3);

    expect(MockEventSource.instances[0].closed).toBe(true);
    expect(MockEventSource.instances[1].closed).toBe(true);
    expect(MockEventSource.instances[2].closed).toBe(false);
  });

  it("on mint failure: opens no EventSource carrying the general bearer and never falls back to the general bearer (mint-failure prohibition)", async () => {
    mockMintSseTicket.mockRejectedValueOnce(new Error("mint 401"));
    const generalToken = makeToken(Math.floor(Date.now() / 1000) + 3600);
    sessionStorage.setItem("token", generalToken);

    const { result } = renderHook(() => useJobEvents(1), { wrapper });

    // CR-01 (07-REVIEW.md): the rejected mint retries through the same
    // ceiling+recursion the onerror path uses, so a single transient
    // failure recovers on its own -- an EventSource eventually opens
    // rather than the stream stalling forever at reconnecting=true.
    await waitForInstanceCount(1);

    // No instance was ever constructed with the general bearer in its URL
    // -- either zero instances exist, or none carry the general token.
    for (const instance of MockEventSource.instances) {
      expect(instance.url).not.toContain(generalToken);
      expect(instance.url).not.toContain(encodeURIComponent(generalToken));
    }
    expect(result.current.giveUp).toBe(false);
  });

  // CR-01 (07-REVIEW.md): the mintSseTicket()-catch branch inside connect()
  // previously returned without ever scheduling another attempt -- no
  // EventSource existed yet, so source.onerror could never fire to drive
  // recovery either, permanently stalling the feed after one transient
  // /sse-token failure. These two tests prove the fixed behavior: a
  // transient mint failure recovers, and persistent mint failures still
  // reach the SAME giveUp ceiling onerror failures do.
  it("CR-01: a transient mint failure retries and recovers once mintSseTicket succeeds again", async () => {
    mockMintSseTicket.mockRejectedValueOnce(new Error("mint 401 transient"));
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));

    const { result } = renderHook(() => useJobEvents(1), { wrapper });

    // The retry (mirroring onerror's void connect()) re-mints -- this
    // time the default mocked resolution wins -- and opens a fresh
    // EventSource, proving an actual retry happened, not merely that the
    // failure state was recorded.
    await waitForInstanceCount(1);

    expect(result.current.giveUp).toBe(false);
    expect(mockMintSseTicket).toHaveBeenCalledTimes(2);
  });

  it("CR-01: persistent mint failures reach giveUp after MAX_CONSECUTIVE_ERRORS, exercising the mint-failure path of the shared ceiling (not just onerror)", async () => {
    for (let i = 0; i < MAX_CONSECUTIVE_ERRORS; i++) {
      mockMintSseTicket.mockRejectedValueOnce(new Error(`mint 401 persistent #${i}`));
    }
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));

    const { result } = renderHook(() => useJobEvents(1), { wrapper });

    await waitFor(() => expect(result.current.giveUp).toBe(true));

    expect(mockMintSseTicket).toHaveBeenCalledTimes(MAX_CONSECUTIVE_ERRORS);
    // A mint that never once succeeds must never open an EventSource.
    expect(MockEventSource.instances).toHaveLength(0);
    expect(result.current.reconnecting).toBe(false);
  });
});
