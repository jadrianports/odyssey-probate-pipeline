// UI-05/UI-06: JobDetail's own logic -- WR-05 (05-REVIEW.md) in particular:
// before this fix, JobDetail only ever fetched GET /jobs/{id} once (no SSE
// hook mounted, no refetchInterval), so an in-progress job's pending/
// claimed/done/failed counts and status badge never updated on their own.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import JobDetail from "./JobDetail";

vi.mock("../hooks/useAuth", () => ({
  useAuth: vi.fn(),
}));
vi.mock("../api/jobs", () => ({
  getJob: vi.fn(),
}));
vi.mock("../hooks/useJobEvents", () => ({
  useJobEvents: vi.fn(),
}));
// FailedItemDrawer has its own full test suite (FailedItemDrawer.test.tsx)
// -- stubbed here to a lightweight marker so this file's tests stay scoped
// to JobDetail's own logic.
vi.mock("../components/FailedItemDrawer", () => ({
  FailedItemDrawer: ({ jobId }: { jobId: number }) => (
    <div data-testid="failed-item-drawer">drawer for job {jobId}</div>
  ),
}));

import { useAuth } from "../hooks/useAuth";
import { getJob } from "../api/jobs";
import { useJobEvents } from "../hooks/useJobEvents";

function renderJobDetail(jobId = "42") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[`/jobs/${jobId}`]}>
        <Routes>
          <Route path="/jobs/:jobId" element={<JobDetail />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const RUNNING_JOB = {
  job_id: 42,
  status: "running",
  submitted_at: "2026-07-21T00:00:00Z",
  reported_count: 10,
  degraded: null,
  counts: { pending: 5, claimed: 2, done: 3, failed: 0 },
  completeness: null,
};

describe("JobDetail", () => {
  beforeEach(() => {
    vi.mocked(useAuth).mockReset();
    vi.mocked(getJob).mockReset();
    vi.mocked(useJobEvents).mockReset();

    vi.mocked(useAuth).mockReturnValue({
      token: "t",
      login: vi.fn(),
      logout: vi.fn(),
      isAuthenticated: true,
      decodeExp: vi.fn(),
      role: "admin",
    });
    vi.mocked(useJobEvents).mockReturnValue({ snapshot: null, reconnecting: false, giveUp: false });
  });

  it("mounts useJobEvents for the job's own id (WR-05: drives live query invalidation)", async () => {
    vi.mocked(getJob).mockResolvedValue(RUNNING_JOB);

    renderJobDetail("42");

    await screen.findByText("Job #42");
    expect(useJobEvents).toHaveBeenCalledWith(42);
  });

  it("shows a reconnecting indicator when useJobEvents reports reconnecting, same UX as ProgressBar", async () => {
    vi.mocked(getJob).mockResolvedValue(RUNNING_JOB);
    vi.mocked(useJobEvents).mockReturnValue({ snapshot: null, reconnecting: true, giveUp: false });

    renderJobDetail("42");

    await screen.findByText("Job #42");
    expect(screen.getByRole("status")).toHaveTextContent("reconnecting...");
  });

  it("D-16: renders neither indicator when reconnecting and giveUp are both false", async () => {
    vi.mocked(getJob).mockResolvedValue(RUNNING_JOB);
    vi.mocked(useJobEvents).mockReturnValue({ snapshot: null, reconnecting: false, giveUp: false });

    renderJobDetail("42");

    await screen.findByText("Job #42");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("D-16: renders the terminal indicator (not the reconnecting one) when giveUp is true", async () => {
    vi.mocked(getJob).mockResolvedValue(RUNNING_JOB);
    vi.mocked(useJobEvents).mockReturnValue({ snapshot: null, reconnecting: false, giveUp: true });

    renderJobDetail("42");

    await screen.findByText("Job #42");
    expect(screen.getByRole("status")).toHaveTextContent("live updates stopped");
    expect(screen.queryByText("reconnecting...")).not.toBeInTheDocument();
  });

  it("D-16: giveUp overrides reconnecting -- only the terminal indicator renders when both are true", async () => {
    vi.mocked(getJob).mockResolvedValue(RUNNING_JOB);
    vi.mocked(useJobEvents).mockReturnValue({ snapshot: null, reconnecting: true, giveUp: true });

    renderJobDetail("42");

    await screen.findByText("Job #42");
    expect(screen.getByRole("status")).toHaveTextContent("live updates stopped");
    expect(screen.queryByText("reconnecting...")).not.toBeInTheDocument();
  });

  it("renders the job's counts and status badge from the query snapshot", async () => {
    vi.mocked(getJob).mockResolvedValue(RUNNING_JOB);

    renderJobDetail("42");

    await screen.findByText("Job #42");
    expect(screen.getByText("5")).toBeInTheDocument(); // pending
    expect(screen.getByText("2")).toBeInTheDocument(); // claimed
    expect(screen.getByText("3")).toBeInTheDocument(); // done
    expect(screen.getByTestId("failed-item-drawer")).toHaveTextContent("drawer for job 42");
  });

  it("shows Couldn't load job on a fetch error", async () => {
    vi.mocked(getJob).mockRejectedValue(new Error("network down"));

    renderJobDetail("42");

    expect(await screen.findByText("Couldn't load job.")).toBeInTheDocument();
  });
});
