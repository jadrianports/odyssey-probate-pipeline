import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TooltipProvider } from "./ui/tooltip";
import { JobSubmitForm } from "./JobSubmitForm";
import { ApiError } from "../api/client";

// The Calendar/Popover pairing is Radix + react-day-picker -- heavy to
// drive through jsdom for pure logic assertions. Stubbed here so tests
// exercise JobSubmitForm's own wiring (pre-fill, bounds-derived
// disclosure, validation, submit) rather than the calendar widget's own
// day-grid rendering, which react-day-picker's own test suite already
// covers.
vi.mock("./ui/popover", () => ({
  Popover: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  PopoverTrigger: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  PopoverContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));

vi.mock("./ui/calendar", () => ({
  Calendar: (props: { onSelect: (range: { from: Date; to: Date }) => void }) => (
    <div>
      <button type="button" onClick={() => props.onSelect({ from: new Date(2026, 5, 10), to: new Date(2026, 5, 5) })}>
        pick-invalid-range
      </button>
      <button type="button" onClick={() => props.onSelect({ from: new Date(2026, 5, 1), to: new Date(2026, 5, 30) })}>
        pick-valid-range
      </button>
    </div>
  ),
}));

vi.mock("../hooks/useReplayInfo", () => ({
  useReplayInfo: vi.fn(),
}));

vi.mock("../api/jobs", () => ({
  createJob: vi.fn(),
}));

import { useReplayInfo } from "../hooks/useReplayInfo";
import { createJob } from "../api/jobs";

function renderForm(role: string | null = "admin", jobInFlight = false) {
  const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  const onJobSubmitted = vi.fn();
  render(
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <JobSubmitForm role={role} jobInFlight={jobInFlight} onJobSubmitted={onJobSubmitted} />
      </TooltipProvider>
    </QueryClientProvider>,
  );
  return { onJobSubmitted };
}

describe("JobSubmitForm", () => {
  beforeEach(() => {
    vi.mocked(useReplayInfo).mockReset();
    vi.mocked(createJob).mockReset();
  });

  it("pre-fills the picker to the replay range and shows the verbatim disclosure (D-15)", () => {
    vi.mocked(useReplayInfo).mockReturnValue({
      replayRange: { date_from: "06/01/2026", date_to: "06/30/2026" },
      isLoading: false,
    });
    renderForm();

    expect(
      screen.getByText("Replay mode — fixtures cover 06/01/2026–06/30/2026. Live mode accepts any range."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "06/01/2026 - 06/30/2026" })).toBeInTheDocument();
  });

  it("omits the disclosure and starts unfilled in live mode (no replay range)", () => {
    vi.mocked(useReplayInfo).mockReturnValue({ replayRange: null, isLoading: false });
    renderForm();

    expect(screen.queryByText(/Replay mode/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Select date range" })).toBeInTheDocument();
  });

  it("disables Start Scrape when date_from > date_to (adjacency edge)", async () => {
    vi.mocked(useReplayInfo).mockReturnValue({
      replayRange: { date_from: "06/01/2026", date_to: "06/30/2026" },
      isLoading: false,
    });
    const user = userEvent.setup();
    renderForm();

    await user.click(screen.getByText("pick-invalid-range"));

    expect(screen.getByRole("button", { name: "Start Scrape" })).toBeDisabled();
  });

  it("enables Start Scrape once a valid date_from <= date_to is picked", async () => {
    vi.mocked(useReplayInfo).mockReturnValue({ replayRange: null, isLoading: false });
    const user = userEvent.setup();
    renderForm();

    await user.click(screen.getByText("pick-valid-range"));

    expect(screen.getByRole("button", { name: "Start Scrape" })).toBeEnabled();
  });

  it("shows Start Scrape disabled with the admin-required reason for a viewer (D-26)", () => {
    vi.mocked(useReplayInfo).mockReturnValue({
      replayRange: { date_from: "06/01/2026", date_to: "06/30/2026" },
      isLoading: false,
    });
    renderForm("viewer");

    const button = screen.getByRole("button", { name: "Start Scrape" });
    expect(button).toBeDisabled();
    expect(screen.getByLabelText("Requires admin role")).toBeInTheDocument();
  });

  it("renders the server detail inline on a failed submit (D-27)", async () => {
    vi.mocked(useReplayInfo).mockReturnValue({
      replayRange: { date_from: "06/01/2026", date_to: "06/30/2026" },
      isLoading: false,
    });
    vi.mocked(createJob).mockRejectedValueOnce(new ApiError("Rate limited by portal", 429));
    const user = userEvent.setup();
    renderForm();

    await user.click(screen.getByRole("button", { name: "Start Scrape" }));

    const error = await screen.findByText("Couldn't start scrape: Rate limited by portal");
    expect(error).toBeInTheDocument();
  });

  it("disables Start Scrape while a job is already in flight (Visual Hierarchy)", () => {
    vi.mocked(useReplayInfo).mockReturnValue({
      replayRange: { date_from: "06/01/2026", date_to: "06/30/2026" },
      isLoading: false,
    });
    renderForm("admin", true);

    expect(screen.getByRole("button", { name: "Start Scrape" })).toBeDisabled();
  });
});
