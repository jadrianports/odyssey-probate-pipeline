import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { AdminGate } from "./AdminGate";
import { TooltipProvider } from "./ui/tooltip";

function renderGate(role: string | null) {
  return render(
    <TooltipProvider>
      <AdminGate role={role}>
        <button>Requeue Item</button>
      </AdminGate>
    </TooltipProvider>,
  );
}

describe("AdminGate", () => {
  it("renders the control enabled for an admin role", () => {
    renderGate("admin");
    expect(screen.getByRole("button", { name: "Requeue Item" })).toBeEnabled();
  });

  it("renders the control visible-but-disabled with a stated reason for a viewer (D-26)", () => {
    renderGate("viewer");
    const button = screen.getByRole("button", { name: "Requeue Item" });
    // Visible-but-disabled, never removed from the DOM.
    expect(button).toBeInTheDocument();
    expect(button).toBeDisabled();
    expect(screen.getByLabelText("Requires admin role")).toBeInTheDocument();
  });

  it("renders the control visible-but-disabled when role is unknown (null)", () => {
    renderGate(null);
    const button = screen.getByRole("button", { name: "Requeue Item" });
    expect(button).toBeInTheDocument();
    expect(button).toBeDisabled();
    expect(screen.getByLabelText("Requires admin role")).toBeInTheDocument();
  });
});
