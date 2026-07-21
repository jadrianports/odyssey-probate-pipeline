// UI-06: FailedItemDrawer's own logic -- verbatim last_error rendering
// (never dangerouslySetInnerHTML, D-04/D-24), the null-last_error backstop,
// admin-gated Requeue Item (D-26), a successful requeue invalidating the
// items query, and the 404/409 safe no-op surfacing as an informational
// message rather than a hard error (D-06).
//
// The shadcn Sheet (Radix Dialog under the hood) is mocked to a lightweight
// open-state-driven pass-through -- same "heavy Radix widget, stub for pure-
// logic assertions" convention JobSubmitForm.test.tsx and CaseTable.test.tsx
// established for Popover/Calendar/Select. Production code still renders
// the real Sheet (05-UI-SPEC Registry Safety); the mock preserves the real
// open/close contract (SheetTrigger opens it, content only renders while
// open) so the enabled-while-open query gating is still exercised.

import type { ReactElement, ReactNode } from "react";
import { createContext, useContext } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TooltipProvider } from "./ui/tooltip";
import { ApiError } from "../api/client";

vi.mock("../api/jobs", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/jobs")>();
  return {
    ...actual,
    listJobItems: vi.fn(),
    requeueItem: vi.fn(),
  };
});

interface SheetCtxValue {
  open: boolean;
  onOpenChange?: (open: boolean) => void;
}

const SheetContext = createContext<SheetCtxValue>({ open: false });

vi.mock("./ui/sheet", () => {
  function Sheet({
    open,
    onOpenChange,
    children,
  }: {
    open: boolean;
    onOpenChange?: (open: boolean) => void;
    children: ReactNode;
  }) {
    return <SheetContext.Provider value={{ open, onOpenChange }}>{children}</SheetContext.Provider>;
  }
  function SheetTrigger({ children }: { asChild?: boolean; children: ReactElement<{ onClick?: () => void }> }) {
    const ctx = useContext(SheetContext);
    return (
      <span onClick={() => ctx.onOpenChange?.(true)} role="presentation">
        {children}
      </span>
    );
  }
  function SheetContent({ children, className }: { children: ReactNode; className?: string }) {
    const ctx = useContext(SheetContext);
    if (!ctx.open) return null;
    return <div className={className}>{children}</div>;
  }
  function SheetHeader({ children }: { children: ReactNode }) {
    return <div>{children}</div>;
  }
  function SheetTitle({ children }: { children: ReactNode }) {
    return <h2>{children}</h2>;
  }
  return { Sheet, SheetTrigger, SheetContent, SheetHeader, SheetTitle };
});

import { listJobItems, requeueItem } from "../api/jobs";
import { FailedItemDrawer } from "./FailedItemDrawer";

function renderDrawer(role: string | null = "admin") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <FailedItemDrawer jobId={7} role={role} />
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

async function openDrawer() {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "View Failed Items" }));
  return user;
}

const FAILED_ITEM = {
  id: 101,
  case_id: "ODY-9001",
  case_number: "CASE-101",
  status: "failed",
  claimed_by: "worker-1",
  claimed_at: "2026-07-20T10:00:00Z",
  retry_count: 3,
  requeue_count: 0,
  last_error: "TimeoutError: portal did not respond",
  completed_at: "2026-07-20T10:05:00Z",
  created_at: "2026-07-20T09:00:00Z",
};

describe("FailedItemDrawer", () => {
  beforeEach(() => {
    vi.mocked(listJobItems).mockReset();
    vi.mocked(requeueItem).mockReset();
  });

  it("shows 'No failed items' on an empty result", async () => {
    vi.mocked(listJobItems).mockResolvedValue({ items: [], total: 0, limit: 25, offset: 0 });
    renderDrawer();
    await openDrawer();

    expect(await screen.findByText("No failed items")).toBeInTheDocument();
    expect(screen.getByText("Every item in this run completed successfully.")).toBeInTheDocument();
  });

  it("renders last_error verbatim in a mono block (D-04)", async () => {
    vi.mocked(listJobItems).mockResolvedValue({ items: [FAILED_ITEM], total: 1, limit: 25, offset: 0 });
    renderDrawer();
    await openDrawer();

    const errorBlock = await screen.findByText("TimeoutError: portal did not respond");
    expect(errorBlock.tagName).toBe("PRE");
    expect(errorBlock.className).toContain("font-mono");
    expect(screen.getByText("CASE-101").className).toContain("font-mono");
  });

  it("renders 'No error recorded' when last_error is null (partial backstop)", async () => {
    vi.mocked(listJobItems).mockResolvedValue({
      items: [{ ...FAILED_ITEM, last_error: null }],
      total: 1,
      limit: 25,
      offset: 0,
    });
    renderDrawer();
    await openDrawer();

    expect(await screen.findByText("No error recorded")).toBeInTheDocument();
  });

  it("never renders last_error via dangerouslySetInnerHTML -- an HTML-looking error stays a literal text node (D-24)", async () => {
    const htmlLookingError = "<b>portal returned malformed HTML</b>";
    vi.mocked(listJobItems).mockResolvedValue({
      items: [{ ...FAILED_ITEM, last_error: htmlLookingError }],
      total: 1,
      limit: 25,
      offset: 0,
    });
    renderDrawer();
    await openDrawer();

    expect(await screen.findByText(htmlLookingError)).toBeInTheDocument();
    // If this were ever rendered via dangerouslySetInnerHTML, "<b>" would
    // become a real, bold DOM element instead of literal text.
    expect(document.querySelector("b")).toBeNull();
  });

  it("Requeue Item shows disabled with 'Requires admin role' for a viewer (D-26)", async () => {
    vi.mocked(listJobItems).mockResolvedValue({ items: [FAILED_ITEM], total: 1, limit: 25, offset: 0 });
    renderDrawer("viewer");
    await openDrawer();

    await screen.findByText("CASE-101");
    const button = screen.getByRole("button", { name: "Requeue Item" });
    expect(button).toBeDisabled();
    expect(screen.getByLabelText("Requires admin role")).toBeInTheDocument();
  });

  it("Requeue Item is enabled for an admin", async () => {
    vi.mocked(listJobItems).mockResolvedValue({ items: [FAILED_ITEM], total: 1, limit: 25, offset: 0 });
    renderDrawer("admin");
    await openDrawer();

    await screen.findByText("CASE-101");
    expect(screen.getByRole("button", { name: "Requeue Item" })).toBeEnabled();
  });

  it("a successful requeue invalidates the items query (refetches the list)", async () => {
    vi.mocked(listJobItems).mockResolvedValue({ items: [FAILED_ITEM], total: 1, limit: 25, offset: 0 });
    vi.mocked(requeueItem).mockResolvedValue({ item_id: 101, status: "requeued" });
    renderDrawer("admin");
    const user = await openDrawer();

    await screen.findByText("CASE-101");
    const callsBefore = vi.mocked(listJobItems).mock.calls.length;

    await user.click(screen.getByRole("button", { name: "Requeue Item" }));

    await waitFor(() => {
      expect(vi.mocked(listJobItems).mock.calls.length).toBeGreaterThan(callsBefore);
    });
  });

  it("a 409 (already reworked/in progress) shows the informational no-op message, not a hard error (D-06)", async () => {
    vi.mocked(listJobItems).mockResolvedValue({ items: [FAILED_ITEM], total: 1, limit: 25, offset: 0 });
    vi.mocked(requeueItem).mockRejectedValueOnce(
      new ApiError("Item already reworked or in progress", 409),
    );
    renderDrawer("admin");
    const user = await openDrawer();

    await screen.findByText("CASE-101");
    await user.click(screen.getByRole("button", { name: "Requeue Item" }));

    const info = await screen.findByText("This item was already reworked or is in progress.");
    expect(info).toBeInTheDocument();
    // Informational, not a hard error -- never role="alert" (InlineError).
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("a non-409/404 requeue failure surfaces as a hard error with the server detail (D-27)", async () => {
    vi.mocked(listJobItems).mockResolvedValue({ items: [FAILED_ITEM], total: 1, limit: 25, offset: 0 });
    vi.mocked(requeueItem).mockRejectedValueOnce(new ApiError("Rate limited by portal", 429));
    renderDrawer("admin");
    const user = await openDrawer();

    await screen.findByText("CASE-101");
    await user.click(screen.getByRole("button", { name: "Requeue Item" }));

    const error = await screen.findByText("Couldn't requeue item: Rate limited by portal");
    expect(error).toBeInTheDocument();
    expect(error.getAttribute("role")).toBe("alert");
  });

  it("shows the 'Couldn't load failed items.' message with Retry on a fetch error", async () => {
    vi.mocked(listJobItems).mockRejectedValueOnce(new Error("network down"));
    renderDrawer();
    await openDrawer();

    expect(await screen.findByText("Couldn't load failed items.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});
