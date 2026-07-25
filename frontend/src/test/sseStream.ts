// A fetch-level SSE test double (D-01/D-05, 09-CONTEXT.md). Stubs the
// global `fetch` and hands the REAL `@microsoft/fetch-event-source`
// library a hand-built `Response` whose `body.getReader()` yields real SSE
// wire bytes (`event:`/`data:`/blank-line frames, `: ping` comments, split
// chunks). The library's OWN parser does all the parsing -- this file
// supplies bytes only, never pre-parsed dispatch. Nothing in this file
// depends on jsdom's own `fetch`/`Response`/`ReadableStream` -- the entire
// object graph is built here, which is why D-01's approach does not
// inherit `.planning/research/STACK.md:52`'s jsdom-streaming objection.
//
// Do NOT `vi.mock("@microsoft/fetch-event-source", ...)` anywhere -- the
// mock IS the spec here (D-05), so it gets this one reviewable file
// instead of a module shim.

import type { ProgressSnapshot } from "../hooks/useJobEvents";

/** The status/content-type pair a connection opens with. */
export interface FakeResponseShape {
  status: number;
  contentType: string;
}

/** What `installFakeFetch`'s optional `responder` may decide for one call:
 * either a normal open (status/content-type), or an outright network-layer
 * failure -- the fake `fetch()` itself rejects, before any `Response` ever
 * exists. This is the eager path; see `installFakeFetch`'s doc comment for
 * how it differs from the default lazy, controller-driven path. */
export type FakeFetchOutcome = FakeResponseShape | { networkFailure: true; reason?: unknown };

interface FakeReadResult {
  done: boolean;
  value?: Uint8Array;
}

interface FakeReader {
  read(): Promise<FakeReadResult>;
}

/** The shape the real library needs from a `Response`: `ok`, `status`,
 * `headers.get(name)`, and a `body.getReader()` yielding `Uint8Array`
 * chunks. Nothing else -- verified against the shipped 2.0.1 tarball's
 * `parse.js::getBytes`, which needs only `getReader()` -> `{done, value}`. */
export interface FakeSseResponse {
  ok: boolean;
  status: number;
  headers: { get(name: string): string | null };
  body: { getReader(): FakeReader };
}

/**
 * Per-connection imperative controller (D-06). `read()` on the connection's
 * reader never resolves until one of these methods is called -- a
 * pre-baked chunk array would drain in microtasks and break every
 * carried-over test that asserts state BETWEEN frames.
 *
 * Give each connection (each `fetch()` call) its own controller instance
 * and its own queue (SSEH-05): two overlapping connections never share
 * state -- a frame pushed to one controller never surfaces on another.
 */
export interface SseConnectionController {
  /** Emit one complete `progress` frame from a `ProgressSnapshot` payload. */
  emit(snapshot: ProgressSnapshot): void;
  /** Emit the same frame split across two `read()` resolutions, the break
   * falling mid-JSON inside the `data:` payload (D-02). */
  emitSplit(snapshot: ProgressSnapshot): void;
  /** Emit a `: ping` keepalive comment -- the parser discards it: no
   * callback fires, no snapshot, no ceiling reset (D-02/D-17). */
  ping(): void;
  /** End the stream cleanly (`read()` resolves `{done: true}`) -- call
   * AFTER a terminal frame. */
  endClean(): void;
  /** End the stream prematurely -- byte-identical to `endClean()` at this
   * layer (the distinction lives in the hook, not the double, per D-02);
   * kept as a separate name purely for test readability. */
  endPremature(): void;
  /** Fail at the network layer -- the fake `fetch()` itself rejects (if
   * this connection hasn't opened yet), modelling an unreachable API. If
   * the connection already opened, this instead rejects the NEXT `read()`,
   * modelling a mid-stream network drop -- the library routes both into
   * the same `onerror`/`catch` path. */
  failNetwork(reason?: unknown): void;
}

function encodeProgressFrame(snapshot: ProgressSnapshot): string {
  return `event: progress\ndata: ${JSON.stringify(snapshot)}\n\n`;
}

interface PendingRead {
  resolve: (result: FakeReadResult) => void;
  reject: (reason?: unknown) => void;
}

const DEFAULT_SHAPE: FakeResponseShape = { status: 200, contentType: "text/event-stream" };

/** One connection's byte queue + reader + (optionally) the pending
 * `fetch()` promise it belongs to. Implements `SseConnectionController`
 * directly -- there is no separate wiring layer. */
class Connection implements SseConnectionController {
  private readonly encoder = new TextEncoder();
  private readonly queue: Array<Uint8Array | "eof"> = [];
  private readonly pendingReads: PendingRead[] = [];
  private pendingReadFailure: { reason: unknown } | null = null;
  private fetchSettlers: { resolve: (response: FakeSseResponse) => void; reject: (reason?: unknown) => void } | null =
    null;
  private fetchSettled = false;
  private readonly openShape: FakeResponseShape;

  constructor(openShape: FakeResponseShape = DEFAULT_SHAPE) {
    this.openShape = openShape;
  }

  bindFetchSettlers(
    resolve: (response: FakeSseResponse) => void,
    reject: (reason?: unknown) => void,
  ): void {
    this.fetchSettlers = { resolve, reject };
  }

  buildResponse(shape: FakeResponseShape): FakeSseResponse {
    return {
      ok: shape.status >= 200 && shape.status < 300,
      status: shape.status,
      headers: {
        get: (name: string): string | null =>
          name.toLowerCase() === "content-type" ? shape.contentType : null,
      },
      body: { getReader: (): FakeReader => this.reader() },
    };
  }

  /** Lazily resolves a still-pending `fetch()` promise the first time any
   * streaming operation (emit/emitSplit/ping/endClean/endPremature) is
   * called, using this connection's configured open shape. A no-op if
   * there is no pending fetch (e.g. this connection was built standalone
   * via `sseResponse`, or was already settled). */
  private ensureOpened(): void {
    if (this.fetchSettlers && !this.fetchSettled) {
      this.fetchSettled = true;
      this.fetchSettlers.resolve(this.buildResponse(this.openShape));
    }
  }

  private deliver(chunk: Uint8Array | "eof"): void {
    const waiter = this.pendingReads.shift();
    if (!waiter) {
      this.queue.push(chunk);
      return;
    }
    if (chunk === "eof") {
      waiter.resolve({ done: true, value: undefined });
    } else {
      waiter.resolve({ done: false, value: chunk });
    }
  }

  private reader(): FakeReader {
    return {
      read: (): Promise<FakeReadResult> => {
        if (this.queue.length > 0) {
          const next = this.queue.shift();
          if (next === "eof" || next === undefined) {
            return Promise.resolve({ done: true, value: undefined });
          }
          return Promise.resolve({ done: false, value: next });
        }
        if (this.pendingReadFailure) {
          const { reason } = this.pendingReadFailure;
          this.pendingReadFailure = null; // one-shot
          return Promise.reject(reason);
        }
        // Deliberately NOT eager, and deliberately never inspects
        // `signal.aborted` anywhere in this file: a test that aborts and
        // then still pushes a frame must see that frame delivered here
        // regardless. This models the fetch-event-source upstream abort
        // bug (Azure/fetch-event-source#84, D-07) -- the only way SSEH-04's
        // "verified despite upstream abort bug" claim can be tested. Do
        // not "fix" this by checking abort state; it is intentional.
        return new Promise<FakeReadResult>((resolve, reject) => {
          this.pendingReads.push({ resolve, reject });
        });
      },
    };
  }

  emit(snapshot: ProgressSnapshot): void {
    this.ensureOpened();
    this.deliver(this.encoder.encode(encodeProgressFrame(snapshot)));
  }

  emitSplit(snapshot: ProgressSnapshot): void {
    this.ensureOpened();
    const full = encodeProgressFrame(snapshot);
    const dataLineStart = full.indexOf("data: ") + "data: ".length;
    const dataLineEnd = full.indexOf("\n", dataLineStart);
    const mid = dataLineStart + Math.floor((dataLineEnd - dataLineStart) / 2);
    this.deliver(this.encoder.encode(full.slice(0, mid)));
    this.deliver(this.encoder.encode(full.slice(mid)));
  }

  ping(): void {
    this.ensureOpened();
    this.deliver(this.encoder.encode(": ping\n\n"));
  }

  endClean(): void {
    this.ensureOpened();
    this.deliver("eof");
  }

  endPremature(): void {
    this.ensureOpened();
    this.deliver("eof");
  }

  failNetwork(reason: unknown = new TypeError("Failed to fetch")): void {
    if (this.fetchSettlers && !this.fetchSettled) {
      this.fetchSettled = true;
      this.fetchSettlers.reject(reason);
      return;
    }
    const waiter = this.pendingReads.shift();
    if (waiter) {
      waiter.reject(reason);
    } else {
      this.pendingReadFailure = { reason };
    }
  }
}

/**
 * Standalone response factory (no `installFakeFetch` involved). Builds one
 * of the four shapes plan 09-04's `onopen` sweep needs -- 200 +
 * `text/event-stream`, 401 + `application/json`, 500 + `text/html`, and
 * the 200 + `text/html` proxy-error trap -- plus the same imperative,
 * per-connection controller every other connection gets, for symmetry.
 * `ok` is always `status >= 200 && status < 300`, computed from `status`,
 * never asserted independently.
 *
 * This factory resolves eagerly: the returned `response` already reflects
 * `shape`, with no controller action required to "open" it. Most sweep
 * tests only need `response`; `controller` is available if a test also
 * wants to stream frames after a successful open.
 */
export function sseResponse(shape: FakeResponseShape): {
  response: FakeSseResponse;
  controller: SseConnectionController;
} {
  const connection = new Connection(shape);
  return { response: connection.buildResponse(shape), controller: connection };
}

export interface FakeFetchCall {
  /** The exact URL string the library passed to `fetch()`. */
  input: string;
  /** The exact `init` object the library passed, including `init.headers`
   * and `init.signal` -- never normalised, cloned-with-loss, or
   * stringified, so `init.signal.aborted` stays readable later. */
  init: RequestInit;
  controller: SseConnectionController;
}

export interface FakeFetchHandle {
  /** Every call the library made, in order, including reconnects. */
  calls: FakeFetchCall[];
  /** Hand this to `vi.stubGlobal("fetch", handle.fetch)`. */
  fetch: typeof fetch;
}

export interface InstallFakeFetchOptions {
  /**
   * Decides each connection's outcome (open shape, or an outright
   * network-layer failure) EAGERLY, at the moment `fetch()` is called --
   * no controller action needed. Use this for `onopen` sweep-style tests
   * (401/500/200+html/network-failure) where the connection never
   * legitimately streams a frame.
   *
   * Omit this option (the default) for the common case: each connection
   * opens LAZILY, resolving only once the test drives its controller.
   * `emit`/`emitSplit`/`ping`/`endClean`/`endPremature` open with 200 +
   * `text/event-stream`; `failNetwork()` rejects instead. This mirrors
   * D-06's read()-level imperative philosophy one level up, and is what
   * SSEH-01's per-connection URL/header assertions rely on: inspect
   * `calls[i]` before deciding how the connection resolves.
   */
  responder?: (call: { input: string; init: RequestInit; index: number }) => FakeFetchOutcome;
}

/**
 * Installs a fake `fetch` capturing every call the library makes. Give
 * each connection its own controller and its own queue (SSEH-05) -- a
 * frame pushed to one connection's controller never surfaces on another,
 * confirmed by construction: `fetchImpl` allocates a fresh `Connection`
 * per invocation, sharing no state across calls.
 */
export function installFakeFetch(options: InstallFakeFetchOptions = {}): FakeFetchHandle {
  const calls: FakeFetchCall[] = [];
  const { responder } = options;

  const fetchImpl = (input: RequestInfo | URL, init: RequestInit = {}): Promise<FakeSseResponse> => {
    const index = calls.length;
    const inputStr = typeof input === "string" ? input : input.toString();

    if (responder) {
      const outcome = responder({ input: inputStr, init, index });
      if ("networkFailure" in outcome) {
        const connection = new Connection();
        calls.push({ input: inputStr, init, controller: connection });
        return Promise.reject(outcome.reason ?? new TypeError("Failed to fetch"));
      }
      const connection = new Connection(outcome);
      calls.push({ input: inputStr, init, controller: connection });
      return Promise.resolve(connection.buildResponse(outcome));
    }

    const connection = new Connection();
    calls.push({ input: inputStr, init, controller: connection });
    return new Promise<FakeSseResponse>((resolve, reject) => {
      connection.bindFetchSettlers(resolve, reject);
    });
  };

  return { calls, fetch: fetchImpl as unknown as typeof fetch };
}
