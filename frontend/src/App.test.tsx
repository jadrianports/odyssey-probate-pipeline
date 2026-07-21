import { beforeEach, describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import App from "./App";

// Smoke tests for the app shell's route tree (05-07-PLAN.md Task 1). The
// original scaffold placeholder test (05-05-PLAN.md) no longer applies now
// that App.tsx owns the real route tree instead of a placeholder <div>.
function renderApp(initialEntry: string) {
  const queryClient = new QueryClient();
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("App", () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it("redirects an unauthenticated visit to the Dashboard to /login", () => {
    renderApp("/");
    expect(screen.getByText("Demo: admin/admin (admin) or viewer/viewer (read-only)")).toBeInTheDocument();
  });

  it("renders a minimal 404 with a link back to Dashboard for an unknown route", () => {
    renderApp("/does-not-exist");
    expect(screen.getByText(/page not found/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /back to dashboard/i })).toBeInTheDocument();
  });
});
