// Base fetch wrapper for the FastAPI backend. Attaches the sessionStorage
// Bearer token (D-24) to every request and, on a non-2xx response, throws
// an ApiError carrying the server's own `detail` message (D-27) -- FastAPI's
// default error envelope is `{"detail": "..."}` for both its own
// HTTPException raises and the OdysseyError handler (src/api/errors.py).
//
// Requests are prefixed with /api and are always RELATIVE to the current
// origin, so a same-origin proxy must strip that prefix and forward to the
// FastAPI backend. Both deployment paths now do exactly that: the Vite dev
// proxy (vite.config.ts) for `npm run dev`, and nginx (frontend/nginx.conf)
// in the `frontend` compose container. CORS is therefore never exercised on
// either path -- the browser only ever talks to one origin.

const API_BASE = "/api";
const TOKEN_KEY = "token";

// The JWT lives in sessionStorage, never localStorage (D-24): it survives
// an F5 mid-screenshare but is gone when the tab closes. The XSS tradeoff
// this implies is deliberate and documented, not hidden -- see 05-CONTEXT.md
// D-24.
export function getToken(): string | null {
  return sessionStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string): void {
  sessionStorage.setItem(TOKEN_KEY, token);
}

export function clearToken(): void {
  sessionStorage.removeItem(TOKEN_KEY);
}

// IN-01 (05-REVIEW.md): the exact same helper was copy-pasted verbatim
// between cases.ts and jobs.ts -- moved here as the single shared
// implementation both import instead. Omits any param whose value is
// undefined, null, or an empty string; every included value is coerced to
// a string via URLSearchParams.
export function toQueryString(params: object): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") {
      search.set(key, String(value));
    }
  }
  const qs = search.toString();
  return qs ? `?${qs}` : "";
}

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

// Reads the server's `{detail}` envelope off a non-ok response, falling
// back to statusText when the body isn't JSON or has no `detail` field
// (e.g. a bare 502 from an upstream proxy). Never throws itself.
async function parseErrorDetail(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json();
    if (body && typeof body === "object" && "detail" in body) {
      const detail = (body as { detail: unknown }).detail;
      if (typeof detail === "string") {
        return detail;
      }
    }
  } catch {
    // Body wasn't JSON (or was empty) -- fall back to statusText below.
  }
  return response.statusText || `Request failed with status ${response.status}`;
}

export async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = getToken();
  const headers = new Headers(init.headers);
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const response = await fetch(`${API_BASE}${path}`, { ...init, headers });

  if (!response.ok) {
    const detail = await parseErrorDetail(response);
    throw new ApiError(detail, response.status);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return (await response.json()) as T;
}

// Shared by downloadCasesCsv (src/api/cases.ts), which needs the same
// Bearer header and {detail} error surfacing but returns a Blob on success
// rather than JSON.
export async function fetchWithAuth(path: string, init: RequestInit = {}): Promise<Response> {
  const token = getToken();
  const headers = new Headers(init.headers);
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const response = await fetch(`${API_BASE}${path}`, { ...init, headers });
  if (!response.ok) {
    const detail = await parseErrorDetail(response);
    throw new ApiError(detail, response.status);
  }
  return response;
}
