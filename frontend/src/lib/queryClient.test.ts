import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as React from "react";
import type { ReactNode } from "react";
import { ApiError, clearToken, setToken } from "../api/client";
import { handleApiError, queryClient } from "./queryClient";
import { useThrottledInvalidate } from "../hooks/useThrottledInvalidate";

describe("handleApiError (D-25 global 401 interceptor)", () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    sessionStorage.clear();
  });

  it("clears the sessionStorage token and redirects to /login on a 401 ApiError", () => {
    setToken("some-token");
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    handleApiError(new ApiError("Could not validate credentials", 401));

    expect(sessionStorage.getItem("token")).toBeNull();
    expect(assignSpy).toHaveBeenCalledWith("/login?reason=expired");
  });

  it("leaves the session alone on a non-401 ApiError", () => {
    setToken("some-token");
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    handleApiError(new ApiError("Item already reworked or in progress", 409));

    expect(sessionStorage.getItem("token")).toBe("some-token");
    expect(assignSpy).not.toHaveBeenCalled();
    clearToken();
  });

  it("ignores a non-ApiError value entirely", () => {
    setToken("some-token");
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    handleApiError(new Error("network down"));

    expect(sessionStorage.getItem("token")).toBe("some-token");
    expect(assignSpy).not.toHaveBeenCalled();
    clearToken();
  });

  it("wires handleApiError into both the QueryCache and MutationCache onError callbacks", () => {
    setToken("some-token");
    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign: assignSpy });

    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (queryClient.getQueryCache().config.onError as any)?.(new ApiError("dead", 401));
    expect(sessionStorage.getItem("token")).toBeNull();

    setToken("some-token");
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (queryClient.getMutationCache().config.onError as any)?.(new ApiError("dead", 401));
    expect(sessionStorage.getItem("token")).toBeNull();
  });
});

describe("useThrottledInvalidate (D-20)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 0, 1, 0, 0, 0));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("suppresses a second invalidate call within the ~2s throttle window", () => {
    const client = new QueryClient();
    const spy = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
    const { result } = renderHook(() => useThrottledInvalidate(), {
      wrapper: ({ children }: { children: ReactNode }) =>
        React.createElement(QueryClientProvider, { client }, children),
    });

    result.current([["cases"]]);
    vi.advanceTimersByTime(500);
    result.current([["cases"]]);

    expect(spy).toHaveBeenCalledTimes(1);
  });

  it("fires immediately when told the job is terminal, bypassing the throttle", () => {
    const client = new QueryClient();
    const spy = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
    const { result } = renderHook(() => useThrottledInvalidate(), {
      wrapper: ({ children }: { children: ReactNode }) =>
        React.createElement(QueryClientProvider, { client }, children),
    });

    result.current([["cases"]]);
    vi.advanceTimersByTime(500);
    result.current([["cases"]], true);

    expect(spy).toHaveBeenCalledTimes(2);
  });

  it("allows a call again once the throttle window elapses", () => {
    const client = new QueryClient();
    const spy = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
    const { result } = renderHook(() => useThrottledInvalidate(), {
      wrapper: ({ children }: { children: ReactNode }) =>
        React.createElement(QueryClientProvider, { client }, children),
    });

    result.current([["cases"]]);
    vi.advanceTimersByTime(2100);
    result.current([["cases"]]);

    expect(spy).toHaveBeenCalledTimes(2);
  });
});
