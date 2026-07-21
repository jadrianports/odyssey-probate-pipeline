// UI-03/UI-04 (D-11/D-12/D-13/D-14): CaseTable's own logic (server-side
// sort/filter round-trip, null-name/empty backstops) plus Cases.tsx's
// Download CSV wiring, which shares CaseTable's active filter state (D-13).
// Both live in this one file per the plan's declared artifact list (no
// separate Cases.test.tsx).
//
// The shadcn Select is mocked to a native <select> -- same "heavy Radix
// widget, stub for pure-logic assertions" convention JobSubmitForm.test.tsx
// established for Popover/Calendar. Production code still renders the real
// Select (05-UI-SPEC Registry Safety); only the test drives a native
// <select> so userEvent.selectOptions works deterministically under jsdom.

import { Children, type ReactElement, type ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("../api/cases", () => ({
  listCases: vi.fn(),
  downloadCasesCsv: vi.fn(),
}));

vi.mock("./ui/select", () => {
  function MockSelectTrigger({ children }: { children?: ReactNode }) {
    return <>{children}</>;
  }
  function MockSelectContent({ children }: { children?: ReactNode }) {
    return <>{children}</>;
  }
  function MockSelectItem({ children }: { value: string; children?: ReactNode }) {
    return <>{children}</>;
  }
  function MockSelectValue() {
    return null;
  }
  function MockSelect({
    value,
    onValueChange,
    children,
  }: {
    value?: string;
    onValueChange?: (value: string) => void;
    children?: ReactNode;
  }) {
    let ariaLabel: string | undefined;
    const options: { value: string; label: ReactNode }[] = [];

    Children.forEach(children, (child) => {
      const el = child as ReactElement<Record<string, unknown>> | null;
      if (!el || typeof el !== "object") return;
      if (el.type === MockSelectTrigger) {
        ariaLabel = el.props["aria-label"] as string | undefined;
      }
      if (el.type === MockSelectContent) {
        Children.forEach(el.props.children as ReactNode, (item) => {
          const itemEl = item as ReactElement<{ value: string; children?: ReactNode }> | null;
          if (itemEl && itemEl.type === MockSelectItem) {
            options.push({ value: itemEl.props.value, label: itemEl.props.children });
          }
        });
      }
    });

    return (
      <select
        aria-label={ariaLabel}
        value={value}
        onChange={(e) => onValueChange?.(e.target.value)}
      >
        {options.map((opt) => (
          <option key={opt.value} value={opt.value}>
            {opt.label}
          </option>
        ))}
      </select>
    );
  }

  return {
    Select: MockSelect,
    SelectTrigger: MockSelectTrigger,
    SelectContent: MockSelectContent,
    SelectItem: MockSelectItem,
    SelectValue: MockSelectValue,
  };
});

import { downloadCasesCsv, listCases } from "../api/cases";
import { CaseTable } from "./CaseTable";
import Cases from "../routes/Cases";

function renderWithClient(ui: ReactElement) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
}

const SAMPLE_ITEM = {
  id: 1,
  case_number: "CASE-001",
  filing_date: "01/15/2026",
  case_type: "Probate",
  case_status: "Open",
  decedent_name: "Mary Decedent",
};

describe("CaseTable", () => {
  beforeEach(() => {
    vi.mocked(listCases).mockReset();
    vi.mocked(downloadCasesCsv).mockReset();
  });

  it("shows 'No cases yet' on an empty result", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [], total: 0, limit: 25, offset: 0 });
    renderWithClient(<CaseTable />);

    expect(await screen.findByText("No cases yet")).toBeInTheDocument();
    expect(screen.getByText("Run a scrape job to populate this table.")).toBeInTheDocument();
  });

  it("renders one row per case: decedent name, case number (font-mono), filing date, status badge", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [SAMPLE_ITEM], total: 1, limit: 25, offset: 0 });
    renderWithClient(<CaseTable />);

    expect(await screen.findByText("Mary Decedent")).toBeInTheDocument();
    const caseNumberCells = screen.getAllByText("CASE-001");
    expect(caseNumberCells.length).toBeGreaterThan(0);
    expect(caseNumberCells.some((el) => el.className.includes("font-mono"))).toBe(true);
    expect(screen.getByText("01/15/2026")).toBeInTheDocument();
    expect(document.querySelector('[data-slot="badge"][data-status="open"]')).toHaveTextContent("Open");
  });

  it("falls back to case-number-only when decedent_name is null, not a blank cell (partial backstop)", async () => {
    vi.mocked(listCases).mockResolvedValue({
      items: [{ ...SAMPLE_ITEM, id: 2, case_number: "CASE-002", decedent_name: null }],
      total: 1,
      limit: 25,
      offset: 0,
    });
    renderWithClient(<CaseTable />);

    // Two cells show CASE-002: the case-number column, and the decedent-
    // name cell's fallback -- never a blank name cell.
    const matches = await screen.findAllByText("CASE-002");
    expect(matches).toHaveLength(2);
  });

  it("clicking a sortable header sets ?sort=&order= and triggers a server refetch, never a client re-sort (D-12)", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [SAMPLE_ITEM], total: 1, limit: 25, offset: 0 });
    const user = userEvent.setup();
    renderWithClient(<CaseTable />);

    await screen.findByText("Mary Decedent");
    vi.mocked(listCases).mockClear();

    await user.click(screen.getByRole("button", { name: /Filing Date/ }));

    await waitFor(() => {
      expect(listCases).toHaveBeenCalledWith(
        expect.objectContaining({ sort: "filing_date", order: "asc" }),
      );
    });
  });

  it("re-clicking the active sort header reverses direction, still server-side", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [SAMPLE_ITEM], total: 1, limit: 25, offset: 0 });
    const user = userEvent.setup();
    renderWithClient(<CaseTable />);

    await screen.findByText("Mary Decedent");
    await user.click(screen.getByRole("button", { name: /Filing Date/ }));
    await waitFor(() =>
      expect(listCases).toHaveBeenCalledWith(
        expect.objectContaining({ sort: "filing_date", order: "asc" }),
      ),
    );
    vi.mocked(listCases).mockClear();

    await user.click(screen.getByRole("button", { name: /Filing Date/ }));
    await waitFor(() =>
      expect(listCases).toHaveBeenCalledWith(
        expect.objectContaining({ sort: "filing_date", order: "desc" }),
      ),
    );
  });

  it("a status filter change re-queries the server with the new filter", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [SAMPLE_ITEM], total: 1, limit: 25, offset: 0 });
    const user = userEvent.setup();
    renderWithClient(<CaseTable />);

    await screen.findByText("Mary Decedent");
    vi.mocked(listCases).mockClear();

    await user.selectOptions(screen.getByRole("combobox", { name: "Filter by status" }), "Closed");

    await waitFor(() => {
      expect(listCases).toHaveBeenCalledWith(expect.objectContaining({ status: "Closed" }));
    });
  });

  it("a degraded filter change re-queries the server with the new filter", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [SAMPLE_ITEM], total: 1, limit: 25, offset: 0 });
    const user = userEvent.setup();
    renderWithClient(<CaseTable />);

    await screen.findByText("Mary Decedent");
    vi.mocked(listCases).mockClear();

    await user.selectOptions(screen.getByRole("combobox", { name: "Filter by degraded" }), "true");

    await waitFor(() => {
      expect(listCases).toHaveBeenCalledWith(expect.objectContaining({ degraded: true }));
    });
  });

  it("a name search re-queries the server with the q param", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [SAMPLE_ITEM], total: 1, limit: 25, offset: 0 });
    const user = userEvent.setup();
    renderWithClient(<CaseTable />);

    await screen.findByText("Mary Decedent");
    vi.mocked(listCases).mockClear();

    await user.type(screen.getByPlaceholderText("Search decedent name..."), "smith");

    await waitFor(() => {
      expect(listCases).toHaveBeenCalledWith(expect.objectContaining({ q: "smith" }));
    });
  });

  it("reports the active filters up to the parent for CSV download parity (D-13)", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [SAMPLE_ITEM], total: 1, limit: 25, offset: 0 });
    const onFiltersChange = vi.fn();
    renderWithClient(<CaseTable onFiltersChange={onFiltersChange} />);

    await waitFor(() => {
      expect(onFiltersChange).toHaveBeenCalledWith({
        status: undefined,
        degraded: undefined,
        q: undefined,
      });
    });
  });

  it("shows the 'Couldn't load cases.' message with Retry on a fetch error", async () => {
    vi.mocked(listCases).mockRejectedValueOnce(new Error("network down"));
    renderWithClient(<CaseTable />);

    expect(await screen.findByText("Couldn't load cases.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});

describe("Cases (Download CSV, D-13/D-14)", () => {
  beforeEach(() => {
    vi.mocked(listCases).mockReset();
    vi.mocked(downloadCasesCsv).mockReset();
  });

  it("renders the verbatim 'As of last completed run' staleness note beside Download CSV (D-14)", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [], total: 0, limit: 25, offset: 0 });
    renderWithClient(<Cases />);

    expect(screen.getByText("As of last completed run")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download CSV" })).toBeInTheDocument();
  });

  it("Download CSV calls downloadCasesCsv with the SAME active filters the table is showing (D-13)", async () => {
    vi.mocked(listCases).mockResolvedValue({ items: [SAMPLE_ITEM], total: 1, limit: 25, offset: 0 });
    const user = userEvent.setup();
    renderWithClient(<Cases />);

    await screen.findByText("Mary Decedent");
    await user.selectOptions(screen.getByRole("combobox", { name: "Filter by status" }), "Closed");

    await user.click(screen.getByRole("button", { name: "Download CSV" }));

    await waitFor(() => {
      expect(downloadCasesCsv).toHaveBeenCalledWith({
        status: "Closed",
        degraded: undefined,
        q: undefined,
      });
    });
  });
});
