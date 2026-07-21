// IN-01 (05-REVIEW.md): `toQueryString` was duplicated verbatim between
// cases.ts and jobs.ts. Moved here as the single shared implementation --
// this file proves both its own behavior and that neither module still
// defines its own copy.

import { describe, expect, it } from "vitest";
import { toQueryString } from "./client";
import casesSource from "./cases.ts?raw";
import jobsSource from "./jobs.ts?raw";

describe("toQueryString", () => {
  it("omits undefined, null, and empty-string values, but keeps falsy-but-set values like 0", () => {
    expect(toQueryString({ a: undefined, b: null, c: "", d: 0 })).toBe("?d=0");
  });

  it("returns an empty string when every value is omitted", () => {
    expect(toQueryString({ a: undefined, b: null, c: "" })).toBe("");
  });

  it("coerces every included value to a string", () => {
    expect(toQueryString({ limit: 50, degraded: true })).toBe("?limit=50&degraded=true");
  });

  // IN-01: the exact same helper was copy-pasted between the two API
  // modules -- neither should define its own copy anymore, both should
  // import the single shared implementation instead.
  it("is imported from client.ts by both cases.ts and jobs.ts, not redefined in either", () => {
    expect(casesSource).not.toMatch(/function toQueryString/);
    expect(jobsSource).not.toMatch(/function toQueryString/);
    expect(casesSource).toMatch(/toQueryString/);
    expect(jobsSource).toMatch(/toQueryString/);
  });
});
