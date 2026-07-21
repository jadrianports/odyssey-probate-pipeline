// The app's single QueryClient instance (D-18) plus the global 401
// interceptor (D-25): there is no refresh token (Phase 4 D-04), so a 401
// from any query or mutation always means the session died mid-use --
// clear it and send the user back to login with a "session expired"
// message. Wired into both QueryCache and MutationCache's onError so every
// call site is covered without each one re-checking for it.

import { MutationCache, QueryCache, QueryClient } from "@tanstack/react-query";
import { ApiError, clearToken } from "../api/client";

export function handleApiError(error: unknown): void {
  if (error instanceof ApiError && error.status === 401) {
    clearToken();
    window.location.assign("/login?reason=expired");
  }
}

export const queryClient = new QueryClient({
  queryCache: new QueryCache({ onError: handleApiError }),
  mutationCache: new MutationCache({ onError: handleApiError }),
});
