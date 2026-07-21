// sessionStorage token read/write (D-24), client-side exp decode, and
// logout -- the auth/session hook used across the app shell (login form,
// route guards, RBAC-disabled controls, D-25/D-26). The token's signature
// is never verified here; verification is 100% server-side
// (src/api/deps.py::decode_access_token) -- this only decodes the exp
// claim for UX, per 05-RESEARCH.md's Pattern 1 and D-25.

import { useCallback, useState } from "react";
import { clearToken, getToken, setToken } from "../api/client";

interface DecodedPayload {
  exp?: unknown;
  role?: unknown;
}

// WR-01 (05-REVIEW.md): a JWT payload segment is base64URL-encoded (RFC
// 7519) -- '+'/'/' are replaced with '-'/'_', and there is no '=' padding --
// NOT standard base64. `atob()` only understands standard base64 and throws
// `InvalidCharacterError` on '-'/'_'. Converts back to standard base64
// (re-adding the padding `atob` requires) before decoding.
function base64UrlDecode(segment: string): string {
  const base64 = segment.replace(/-/g, "+").replace(/_/g, "/");
  const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), "=");
  return atob(padded);
}

// Base64url-decodes the JWT's middle (payload) segment for its `exp` claim.
// No signature verification is performed or needed here -- this is a
// client-side UX helper only (D-25). Returns null on any malformed/
// missing-exp token so callers can treat "can't tell" the same as "not
// authenticated" rather than throwing mid-render.
export function decodeExp(token: string): number | null {
  try {
    const [, payloadSegment] = token.split(".");
    if (!payloadSegment) {
      return null;
    }
    const payload = JSON.parse(base64UrlDecode(payloadSegment)) as DecodedPayload;
    return typeof payload.exp === "number" ? payload.exp * 1000 : null;
  } catch {
    return null;
  }
}

// Decodes the JWT's `role` claim the same no-signature-verification way
// decodeExp does (D-26): the browser only ever reads this to decide whether
// to render an admin control disabled -- the server's own require_role
// dependency (src/api/deps.py) is the actual security boundary, proven by a
// viewer-token test at that layer, not by this client-side read.
export function decodeRole(token: string): string | null {
  try {
    const [, payloadSegment] = token.split(".");
    if (!payloadSegment) {
      return null;
    }
    const payload = JSON.parse(base64UrlDecode(payloadSegment)) as DecodedPayload;
    return typeof payload.role === "string" ? payload.role : null;
  } catch {
    return null;
  }
}

export function useAuth() {
  const [token, setTokenState] = useState<string | null>(() => getToken());

  const login = useCallback((accessToken: string) => {
    setToken(accessToken);
    setTokenState(accessToken);
  }, []);

  const logout = useCallback(() => {
    clearToken();
    setTokenState(null);
  }, []);

  const exp = token ? decodeExp(token) : null;
  const isAuthenticated = exp !== null && Date.now() < exp;
  const role = token ? decodeRole(token) : null;

  return { token, login, logout, isAuthenticated, decodeExp, role };
}
