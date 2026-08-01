import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ProgressBar } from "./ProgressBar";
// Vite raw-import: the component's own source text, for the D-19 source
// assertion below (no per-item route, no per-item grid).
import progressBarSource from "./ProgressBar.tsx?raw";

vi.mock("../hooks/useJobEvents", () => ({
  useJobEvents: vi.fn(),
}));
vi.mock("../api/jobs", () => ({
  getJob: vi.fn(),
}));

import { useJobEvents } from "../hooks/useJobEvents";
import { getJob } from "../api/jobs";

function renderBar(jobId = 1) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ProgressBar jobId={jobId} />
    </QueryClientProvider>,
  );
}

function segment(status: string): HTMLElement {
  const el = document.querySelector(`[data-status="${status}"]`);
  if (!el) {
    throw new Error(`no segment rendered for status "${status}"`);
  }
  return el as HTMLElement;
}

describe("ProgressBar", () => {
  beforeEach(() => {
    vi.mocked(useJobEvents).mockReset();
    vi.mocked(getJob).mockReset();
  });

  it("renders an indeterminate 'Starting...' track before discovery reports a total (UAT G-05-3)", async () => {
    // reported_count is null until the consumer finishes seeding work_items.
    // The component used to return null here, leaving an empty gap where the
    // bar belongs -- the one thing the UI-SPEC loading state forbids.
    vi.mocked(getJob).mockResolvedValue({
      job_id: 1,
      status: "queued",
      submitted_at: "2026-07-21T00:00:00Z",
      reported_count: null,
      degraded: null,
      counts: { pending: 0, claimed: 0, done: 0, failed: 0 },
      completeness: null,
    });
    vi.mocked(useJobEvents).mockReturnValue({
      snapshot: { pending: 0, claimed: 0, done: 0, failed: 0, terminal: false },
      reconnecting: false,
      giveUp: false,
    });

    const { container } = renderBar();

    expect(await screen.findByText("Starting...")).toBeInTheDocument();
    expect(container.querySelector('[data-state="discovering"]')).toBeInTheDocument();
    // Still indeterminate: no status segment may claim a width yet.
    expect(container.querySelector("[data-status]")).toBeNull();
  });

  it("sizes segments proportionally to the snapshot against the reported total, with the Display total (D-19)", async () => {
    vi.mocked(getJob).mockResolvedValue({
      job_id: 1,
      status: "running",
      submitted_at: "2026-07-21T00:00:00Z",
      reported_count: 100,
      degraded: null,
      counts: { pending: 0, claimed: 0, done: 0, failed: 0 },
      completeness: null,
    });
    vi.mocked(useJobEvents).mockReturnValue({
      snapshot: { pending: 20, claimed: 30, done: 40, failed: 10, terminal: false },
      reconnecting: false,
      giveUp: false,
    });

    renderBar();

    expect(await screen.findByText("100")).toBeInTheDocument();
    expect(segment("done").style.width).toBe("40%");
    expect(segment("claimed").style.width).toBe("30%");
    expect(segment("pending").style.width).toBe("20%");
    expect(segment("failed").style.width).toBe("10%");
  });

  it("replaces (never accumulates) counts when a second snapshot arrives (QUEUE-09)", async () => {
    vi.mocked(getJob).mockResolvedValue({
      job_id: 1,
      status: "running",
      submitted_at: "2026-07-21T00:00:00Z",
      reported_count: 10,
      degraded: null,
      counts: { pending: 10, claimed: 0, done: 0, failed: 0 },
      completeness: null,
    });
    vi.mocked(useJobEvents).mockReturnValue({
      snapshot: { pending: 0, claimed: 0, done: 10, failed: 0, terminal: true },
      reconnecting: false,
      giveUp: false,
    });

    renderBar();

    await screen.findByText("10");
    expect(segment("done").style.width).toBe("100%");
    expect(document.querySelector('[data-status="pending"]')).toBeNull();
  });

  it("shows 'No items in this run' when the job reports zero items", async () => {
    vi.mocked(getJob).mockResolvedValue({
      job_id: 1,
      status: "done",
      submitted_at: "2026-07-21T00:00:00Z",
      reported_count: 0,
      degraded: null,
      counts: { pending: 0, claimed: 0, done: 0, failed: 0 },
      completeness: null,
    });
    vi.mocked(useJobEvents).mockReturnValue({ snapshot: null, reconnecting: false, giveUp: false });

    renderBar();

    expect(await screen.findByText("No items in this run")).toBeInTheDocument();
  });

  it("leaves the shortfall as unfilled track when counts don't sum to the reported total -- no normalisation to 100% (backstop)", async () => {
    vi.mocked(getJob).mockResolvedValue({
      job_id: 1,
      status: "running",
      submitted_at: "2026-07-21T00:00:00Z",
      reported_count: 100,
      degraded: null,
      counts: { pending: 0, claimed: 0, done: 0, failed: 0 },
      completeness: null,
    });
    vi.mocked(useJobEvents).mockReturnValue({
      snapshot: { pending: 10, claimed: 0, done: 20, failed: 0, terminal: false },
      reconnecting: false,
      giveUp: false,
    });

    renderBar();

    await screen.findByText("100");
    expect(segment("pending").style.width).toBe("10%");
    expect(segment("done").style.width).toBe("20%");
    const track = segment("done").parentElement as HTMLElement;
    const filled = Array.from(track.children).reduce(
      (sum, el) => sum + parseFloat((el as HTMLElement).style.width),
      0,
    );
    expect(filled).toBe(30); // 70% left as unfilled track, not normalised to 100%.
  });

  it("seeds from the initial GET /jobs/{id} snapshot before the first SSE event arrives", async () => {
    vi.mocked(getJob).mockResolvedValue({
      job_id: 1,
      status: "running",
      submitted_at: "2026-07-21T00:00:00Z",
      reported_count: 5,
      degraded: null,
      counts: { pending: 5, claimed: 0, done: 0, failed: 0 },
      completeness: null,
    });
    vi.mocked(useJobEvents).mockReturnValue({ snapshot: null, reconnecting: false, giveUp: false });

    renderBar();

    await screen.findByText("5");
    expect(segment("pending").style.width).toBe("100%");
  });

  it("never imports the per-item items route or renders a per-item grid (D-19 source assertion)", () => {
    expect(progressBarSource).not.toMatch(/listJobItems/);
    expect(progressBarSource).not.toMatch(/grid-cols/);
  });

  it("D-16: renders the terminal indicator (not the reconnecting one) when giveUp is true", async () => {
    vi.mocked(getJob).mockResolvedValue({
      job_id: 1,
      status: "running",
      submitted_at: "2026-07-21T00:00:00Z",
      reported_count: 100,
      degraded: null,
      counts: { pending: 20, claimed: 30, done: 40, failed: 10 },
      completeness: null,
    });
    vi.mocked(useJobEvents).mockReturnValue({
      snapshot: { pending: 20, claimed: 30, done: 40, failed: 10, terminal: false },
      reconnecting: false,
      giveUp: true,
    });

    renderBar();

    await screen.findByText("100");
    expect(screen.getByRole("status")).toHaveTextContent("live updates stopped");
    expect(screen.queryByText("reconnecting...")).not.toBeInTheDocument();
  });

  it("D-16: giveUp overrides reconnecting -- only the terminal indicator renders when both are true", async () => {
    vi.mocked(getJob).mockResolvedValue({
      job_id: 1,
      status: "running",
      submitted_at: "2026-07-21T00:00:00Z",
      reported_count: 100,
      degraded: null,
      counts: { pending: 20, claimed: 30, done: 40, failed: 10 },
      completeness: null,
    });
    vi.mocked(useJobEvents).mockReturnValue({
      snapshot: { pending: 20, claimed: 30, done: 40, failed: 10, terminal: false },
      reconnecting: true,
      giveUp: true,
    });

    renderBar();

    await screen.findByText("100");
    expect(screen.getByRole("status")).toHaveTextContent("live updates stopped");
    expect(screen.queryByText("reconnecting...")).not.toBeInTheDocument();
  });

  it("D-16: renders neither indicator when reconnecting and giveUp are both false", async () => {
    vi.mocked(getJob).mockResolvedValue({
      job_id: 1,
      status: "running",
      submitted_at: "2026-07-21T00:00:00Z",
      reported_count: 100,
      degraded: null,
      counts: { pending: 20, claimed: 30, done: 40, failed: 10 },
      completeness: null,
    });
    vi.mocked(useJobEvents).mockReturnValue({
      snapshot: { pending: 20, claimed: 30, done: 40, failed: 10, terminal: false },
      reconnecting: false,
      giveUp: false,
    });

    renderBar();

    await screen.findByText("100");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});
