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
}

// Base64-decodes the JWT's middle (payload) segment for its `exp` claim.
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
    const payload = JSON.parse(atob(payloadSegment)) as DecodedPayload;
    return typeof payload.exp === "number" ? payload.exp * 1000 : null;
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

  return { token, login, logout, isAuthenticated, decodeExp };
}
