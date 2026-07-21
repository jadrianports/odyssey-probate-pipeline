import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import App from "./App";

// Trivial smoke test proving the pinned Vite + React + Vitest + RTL stack
// actually runs green end to end (05-05-PLAN.md Task 2 acceptance). The
// real component tests (SSE hook, 401 interceptor, etc., D-29) land in
// later plans once those modules exist.
describe("App", () => {
  it("renders the scaffold placeholder", () => {
    render(<App />);
    expect(
      screen.getByText(/odyssey probate pipeline/i),
    ).toBeInTheDocument();
  });
});
