// UI-05: RunHistory's own logic -- populated row content (engine, duration,
// counts, parse-failure rate), the still-running em-dash backstop, the
// verbatim empty state, and the newest-first ordering the API already
// guarantees (this component never re-sorts client-side).

import { beforeEach, describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { vi } from "vitest";

vi.mock("../api/jobs", () => ({
  listJobs: vi.fn(),
}));

import { listJobs } from "../api/jobs";
import { RunHistory } from "./RunHistory";

function renderWithProviders() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <RunHistory offset={0} onOffsetChange={() => {}} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const COMPLETED_RUN = {
  job_id: 42,
  source: "odyssey",
  status: "completed",
  submitted_at: "2026-07-20T10:00:00Z",
  engine: "httpx",
  duration_seconds: 332,
  cases_found: 138,
  cases_new: 12,
  cases_changed: 4,
  parse_failure_rate: 0.02,
};

const RUNNING_RUN = {
  job_id: 43,
  source: "odyssey",
  status: "running",
  submitted_at: "2026-07-21T09:00:00Z",
  engine: null,
  duration_seconds: null,
  cases_found: null,
  cases_new: null,
  cases_changed: null,
  parse_failure_rate: null,
};

describe("RunHistory", () => {
  beforeEach(() => {
    vi.mocked(listJobs).mockReset();
  });

  it("shows 'No runs yet' on an empty result", async () => {
    vi.mocked(listJobs).mockResolvedValue({ items: [], total: 0, limit: 25, offset: 0 });
    renderWithProviders();

    expect(await screen.findByText("No runs yet")).toBeInTheDocument();
    expect(screen.getByText("Submit a date range above to start one.")).toBeInTheDocument();
  });

  it("renders a run row with engine, duration, counts, parse-failure rate, and a link into its job view (D-21)", async () => {
    vi.mocked(listJobs).mockResolvedValue({ items: [COMPLETED_RUN], total: 1, limit: 25, offset: 0 });
    renderWithProviders();

    const link = await screen.findByRole("link", { name: "httpx" });
    expect(link).toHaveAttribute("href", "/jobs/42");
    expect(screen.getByText("5m 32s")).toBeInTheDocument();
    expect(screen.getByText("138")).toBeInTheDocument();
    expect(screen.getByText("12")).toBeInTheDocument();
    expect(screen.getByText("4")).toBeInTheDocument();
    expect(screen.getByText("2.0%")).toBeInTheDocument();
  });

  it("renders newest-first as returned by the API, without re-sorting client-side", async () => {
    vi.mocked(listJobs).mockResolvedValue({
      items: [RUNNING_RUN, COMPLETED_RUN],
      total: 2,
      limit: 25,
      offset: 0,
    });
    renderWithProviders();

    const links = await screen.findAllByRole("link");
    // RUNNING_RUN (job_id 43, submitted later) is listed first, exactly as
    // the API returned it (submitted_at DESC, id DESC) -- never reordered.
    expect(links[0]).toHaveAttribute("href", "/jobs/43");
    expect(links[1]).toHaveAttribute("href", "/jobs/42");
  });

  it("a still-running job (null job_runs columns) shows em-dash placeholders, never 0 (backstop)", async () => {
    vi.mocked(listJobs).mockResolvedValue({ items: [RUNNING_RUN], total: 1, limit: 25, offset: 0 });
    renderWithProviders();

    await screen.findByRole("link", { name: "odyssey" });
    const dashes = screen.getAllByText("—");
    // duration, found, new, changed, parse-failure-rate -- 5 em-dash cells.
    expect(dashes).toHaveLength(5);
    expect(screen.queryByText("0")).not.toBeInTheDocument();
  });

  it("shows the 'Couldn't load run history.' message with Retry on a fetch error", async () => {
    vi.mocked(listJobs).mockRejectedValueOnce(new Error("network down"));
    renderWithProviders();

    expect(await screen.findByText("Couldn't load run history.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});
