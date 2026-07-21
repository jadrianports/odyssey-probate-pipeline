import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as React from "react";
import type { ReactNode } from "react";
import { useJobEvents } from "./useJobEvents";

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

describe("useJobEvents", () => {
  beforeEach(() => {
    MockEventSource.instances = [];
    vi.stubGlobal("EventSource", MockEventSource);
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    sessionStorage.clear();
  });

  it("renders a progress snapshot verbatim, and a second event replaces (never accumulates on) the first -- QUEUE-09", () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    const { result } = renderHook(() => useJobEvents(1), { wrapper });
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

  it("closes the EventSource when a terminal snapshot arrives", () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    renderHook(() => useJobEvents(1), { wrapper });
    const source = MockEventSource.instances[0];

    act(() => {
      source.emit("progress", { pending: 0, claimed: 0, done: 5, failed: 0, terminal: true });
    });

    expect(source.closed).toBe(true);
  });

  it("on onerror with an expired token: closes, clears the token, and redirects (D-25 dead-token trap)", () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) - 60));
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    renderHook(() => useJobEvents(1), { wrapper });
    const source = MockEventSource.instances[0];
    act(() => {
      source.triggerError();
    });

    expect(source.closed).toBe(true);
    expect(sessionStorage.getItem("token")).toBeNull();
    expect(assignSpy).toHaveBeenCalledWith("/login?reason=expired");
  });

  it("on onerror with a live token: sets reconnecting and does not redirect (network blip, D-12 auto-reconnect)", () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    const { result } = renderHook(() => useJobEvents(1), { wrapper });
    const source = MockEventSource.instances[0];
    act(() => {
      source.triggerError();
    });

    expect(result.current.reconnecting).toBe(true);
    expect(assignSpy).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("token")).not.toBeNull();
    expect(source.closed).toBe(false);
  });

  it("closes the source on unmount", () => {
    sessionStorage.setItem("token", makeToken(Math.floor(Date.now() / 1000) + 3600));
    const { unmount } = renderHook(() => useJobEvents(1), { wrapper });
    const source = MockEventSource.instances[0];

    unmount();

    expect(source.closed).toBe(true);
  });
});
