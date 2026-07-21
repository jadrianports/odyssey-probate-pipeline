import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { clearToken, getToken, setToken } from "../api/client";
import { decodeExp, decodeRole } from "./useAuth";

function makeToken(payloadJson: string): string {
  const header = btoa(JSON.stringify({ alg: "HS256", typ: "JWT" }));
  const payload = btoa(payloadJson);
  return `${header}.${payload}.signature`;
}

describe("decodeExp", () => {
  it("returns the exp claim in milliseconds for a well-formed token", () => {
    const token = makeToken(JSON.stringify({ sub: "admin", role: "admin", exp: 1_800_000_000 }));
    expect(decodeExp(token)).toBe(1_800_000_000 * 1000);
  });

  it("returns null when the token has no third segment / is not a JWT shape", () => {
    expect(decodeExp("not-a-jwt")).toBeNull();
  });

  it("returns null when the payload segment isn't valid JSON", () => {
    const token = makeToken("not json");
    expect(decodeExp(token)).toBeNull();
  });

  it("returns null when the payload segment isn't valid base64", () => {
    expect(decodeExp("header.###not-base64###.sig")).toBeNull();
  });

  it("returns null when the decoded payload has no numeric exp claim", () => {
    const token = makeToken(JSON.stringify({ sub: "admin", role: "admin" }));
    expect(decodeExp(token)).toBeNull();
  });

  // D-25: the browser never verifies a JWT signature -- it only decodes exp
  // for UX. A garbage signature segment must not affect the decoded exp.
  it("ignores the signature segment entirely (no verification performed)", () => {
    const header = btoa(JSON.stringify({ alg: "HS256" }));
    const payload = btoa(JSON.stringify({ exp: 42 }));
    expect(decodeExp(`${header}.${payload}.this-is-not-a-real-signature`)).toBe(42_000);
  });

  // WR-01 (05-REVIEW.md): a real JWT payload segment is base64URL (RFC 7519)
  // -- '+'/'/' replaced with '-'/'_', no '=' padding -- not standard base64.
  // `atob()` alone throws InvalidCharacterError on '-'/'_'. Standard base64
  // of {"sub":"admin","role":"\x80\xfb\xf0","exp":1800000000} is
  // "eyJzdWIiOiJhZG1pbiIsInJvbGUiOiKA+/AiLCJleHAiOjE4MDAwMDAwMDB9" --
  // contains both '+' and '/'; converted here to its base64URL form.
  it("decodes a base64url payload containing '-' and '_' substitution characters", () => {
    const header = btoa(JSON.stringify({ alg: "HS256" }));
    const base64UrlPayload = "eyJzdWIiOiJhZG1pbiIsInJvbGUiOiKA+/AiLCJleHAiOjE4MDAwMDAwMDB9"
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");
    const token = `${header}.${base64UrlPayload}.signature`;

    // Sanity: this specific payload segment must actually exercise both
    // substitutions, or this test would pass vacuously.
    expect(base64UrlPayload).toMatch(/-/);
    expect(base64UrlPayload).toMatch(/_/);

    expect(decodeExp(token)).toBe(1_800_000_000 * 1000);
    expect(decodeRole(token)).toBe("\x80ûð");
  });
});

describe("decodeRole", () => {
  it("returns the role claim for a well-formed token", () => {
    const token = makeToken(JSON.stringify({ sub: "admin", role: "admin", exp: 1_800_000_000 }));
    expect(decodeRole(token)).toBe("admin");
  });

  it("returns null when the decoded payload has no string role claim", () => {
    const token = makeToken(JSON.stringify({ sub: "admin", exp: 1_800_000_000 }));
    expect(decodeRole(token)).toBeNull();
  });
});

describe("sessionStorage token round-trip (D-24 -- never localStorage)", () => {
  beforeEach(() => {
    sessionStorage.clear();
    localStorage.clear();
  });

  afterEach(() => {
    sessionStorage.clear();
    localStorage.clear();
  });

  it("returns null before any token is set", () => {
    expect(getToken()).toBeNull();
  });

  it("set/get round-trips through sessionStorage, not localStorage", () => {
    setToken("abc.def.ghi");
    expect(getToken()).toBe("abc.def.ghi");
    expect(sessionStorage.getItem("token")).toBe("abc.def.ghi");
    expect(localStorage.getItem("token")).toBeNull();
  });

  it("clear removes the token", () => {
    setToken("abc.def.ghi");
    clearToken();
    expect(getToken()).toBeNull();
  });
});
