// CNRY-06/D-24: covers every bullet in 11-07-PLAN.md's Behavior block for
// FieldCompletenessPanel -- the three mutually-exclusive states, the
// locked copy verbatim (11-UI-SPEC.md's Copywriting Contract), the
// null-vs-zero em-dash rule, and the zero-cases-vs-all-zero backstop.

import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { COMPLETENESS_FIELD_LABELS, FieldCompletenessPanel } from "./FieldCompletenessPanel";
import type { JobCompleteness } from "../api/jobs";

const POPULATED: JobCompleteness = {
  cases: 12,
  case_number: 0.8333,
  filing_date: 1,
  name: 0,
  role: 0.5,
  address: 0.25,
};

function row(fieldKey: string): HTMLElement {
  const el = document.querySelector(`[data-field="${fieldKey}"]`);
  if (!el) {
    throw new Error(`no row rendered for field "${fieldKey}"`);
  }
  return el as HTMLElement;
}

function fillFor(fieldKey: string): HTMLElement {
  const fill = row(fieldKey).querySelector(".bg-zinc-900");
  if (!fill) {
    throw new Error(`no fill bar rendered for field "${fieldKey}"`);
  }
  return fill as HTMLElement;
}

describe("FieldCompletenessPanel", () => {
  it("renders the pending state with zero bars and zero percentages when completeness is null", () => {
    render(<FieldCompletenessPanel completeness={null} />);

    expect(screen.getByText("Completeness pending")).toBeInTheDocument();
    expect(
      screen.getByText("Field completeness is calculated when this run finishes."),
    ).toBeInTheDocument();
    expect(document.querySelectorAll("[data-field]")).toHaveLength(0);
    expect(document.querySelectorAll(".bg-zinc-900")).toHaveLength(0);
    expect(screen.queryByText(/%/)).not.toBeInTheDocument();
  });

  it("renders the zero-cases state with zero bars when completeness.cases is 0", () => {
    render(
      <FieldCompletenessPanel
        completeness={{
          cases: 0,
          case_number: null,
          filing_date: null,
          name: null,
          role: null,
          address: null,
        }}
      />,
    );

    expect(screen.getByText("No cases to measure")).toBeInTheDocument();
    expect(
      screen.getByText(
        "This run finished with no parsed cases, so field completeness could not be calculated.",
      ),
    ).toBeInTheDocument();
    expect(document.querySelectorAll("[data-field]")).toHaveLength(0);
    expect(document.querySelectorAll(".bg-zinc-900")).toHaveLength(0);
  });

  it("renders exactly five rows in CRM_LOAD_BEARING_FIELDS order for a populated completeness object", () => {
    render(<FieldCompletenessPanel completeness={POPULATED} />);

    const fields = Array.from(document.querySelectorAll("[data-field]")).map((el) =>
      el.getAttribute("data-field"),
    );
    expect(fields).toEqual(["case_number", "filing_date", "name", "role", "address"]);

    expect(COMPLETENESS_FIELD_LABELS.map((f) => f.key)).toEqual([
      "case_number",
      "filing_date",
      "name",
      "role",
      "address",
    ]);
    expect(screen.getByText("Case Number")).toBeInTheDocument();
    expect(screen.getByText("Filing Date")).toBeInTheDocument();
    expect(screen.getByText("Name")).toBeInTheDocument();
    expect(screen.getByText("Role")).toBeInTheDocument();
    expect(screen.getByText("Address")).toBeInTheDocument();
  });

  it("formats a 0.8333 ratio as 83.3%", () => {
    render(<FieldCompletenessPanel completeness={POPULATED} />);
    expect(screen.getByText("83.3%")).toBeInTheDocument();
  });

  it("formats a ratio of 1 as 100.0%", () => {
    render(<FieldCompletenessPanel completeness={POPULATED} />);
    expect(screen.getByText("100.0%")).toBeInTheDocument();
    expect(fillFor("filing_date").style.width).toBe("100%");
  });

  it("formats a ratio of 0 as 0.0% with a zero-width fill", () => {
    render(<FieldCompletenessPanel completeness={POPULATED} />);
    expect(row("name")).toHaveTextContent("0.0%");
    expect(fillFor("name").style.width).toBe("0%");
  });

  it("renders an em dash and a zero-width fill for a null individual ratio with non-zero cases -- never 0.0%", () => {
    render(
      <FieldCompletenessPanel
        completeness={{
          cases: 5,
          case_number: null,
          filing_date: 0.5,
          name: 0.5,
          role: 0.5,
          address: 0.5,
        }}
      />,
    );

    expect(row("case_number")).toHaveTextContent("—");
    expect(row("case_number")).not.toHaveTextContent("0.0%");
    expect(fillFor("case_number").style.width).toBe("0%");
  });

  it("clamps a ratio above 1 to a 100% bar width while still showing the raw formatted percentage", () => {
    render(
      <FieldCompletenessPanel
        completeness={{
          cases: 5,
          case_number: 1.4,
          filing_date: 0.5,
          name: 0.5,
          role: 0.5,
          address: 0.5,
        }}
      />,
    );

    expect(screen.getByText("140.0%")).toBeInTheDocument();
    expect(fillFor("case_number").style.width).toBe("100%");
  });

  it("clamps a ratio below 0 to a 0% bar width while still showing the raw formatted percentage", () => {
    render(
      <FieldCompletenessPanel
        completeness={{
          cases: 5,
          case_number: -0.2,
          filing_date: 0.5,
          name: 0.5,
          role: 0.5,
          address: 0.5,
        }}
      />,
    );

    expect(screen.getByText("-20.0%")).toBeInTheDocument();
    expect(fillFor("case_number").style.width).toBe("0%");
  });

  it("renders zero-cases state distinguishably from an all-zero populated state", () => {
    const { unmount } = render(
      <FieldCompletenessPanel
        completeness={{
          cases: 0,
          case_number: null,
          filing_date: null,
          name: null,
          role: null,
          address: null,
        }}
      />,
    );
    expect(screen.getByText("No cases to measure")).toBeInTheDocument();
    expect(screen.queryByText("0.0%")).not.toBeInTheDocument();
    unmount();

    render(
      <FieldCompletenessPanel
        completeness={{
          cases: 12,
          case_number: 0,
          filing_date: 0,
          name: 0,
          role: 0,
          address: 0,
        }}
      />,
    );
    expect(screen.queryByText("No cases to measure")).not.toBeInTheDocument();
    expect(screen.getAllByText("0.0%")).toHaveLength(5);
  });

  it("renders no button, no link and no accent-colored element", () => {
    const { container } = render(<FieldCompletenessPanel completeness={POPULATED} />);

    expect(container.querySelector("button")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(container.querySelector('[class*="indigo-"]')).toBeNull();
  });
});
