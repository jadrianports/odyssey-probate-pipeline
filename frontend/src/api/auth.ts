// POST /token (OAuth2 password flow, src/api/auth.py). Form-encoded
// credentials, matching FastAPI's OAuth2PasswordRequestForm contract
// exactly -- not a JSON body.
//
// POST /sse-token (SEC-01/SEC-03, Phase 07). Mints a short-TTL
// scope=="sse" ticket for the CURRENT session, gated by the existing
// general bearer request() already attaches from sessionStorage -- this
// is the ONE place that bearer is used in the SSE flow. The returned
// ticket (never the general bearer) is what useJobEvents.ts places in the
// `Authorization` header of the fetchEventSource request (D-25, Phase 09)
// -- never in a URL. mintSseTicket() accepts an optional AbortSignal
// (D-21) so a caller can bound the mint with its own timeout; client.ts
// needs no change, since request()'s existing `{ ...init, headers }`
// spread already forwards whatever `init.signal` is supplied.

import { request } from "./client";

export interface LoginResult {
  access_token: string;
  token_type: string;
}

export function login(username: string, password: string): Promise<LoginResult> {
  const body = new URLSearchParams();
  body.set("username", username);
  body.set("password", password);

  return request<LoginResult>("/token", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: body.toString(),
  });
}

// No request body -- identity comes from the general bearer request()
// already attaches (src/api/auth.py::mint_sse_ticket reads it via
// Depends(get_current_user)). Mirrors POST /token's envelope shape
// exactly (LoginResult), per the shipped src/api/auth.py contract.
//
// signal is optional and forwarded verbatim into request()'s init object
// -- useJobEvents.ts arms a connect()-owned timeout so a hung (not down)
// /sse-token call can't stall the reconnect state machine forever (D-21).
export function mintSseTicket(signal?: AbortSignal): Promise<LoginResult> {
  return request<LoginResult>("/sse-token", { method: "POST", signal });
}
