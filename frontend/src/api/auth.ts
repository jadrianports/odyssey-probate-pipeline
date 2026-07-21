// POST /token (OAuth2 password flow, src/api/auth.py). Form-encoded
// credentials, matching FastAPI's OAuth2PasswordRequestForm contract
// exactly -- not a JSON body.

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
