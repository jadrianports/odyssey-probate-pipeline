import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import Login from "./Login";
import { ApiError } from "../api/client";

vi.mock("../api/auth", () => ({
  login: vi.fn(),
}));

import { login } from "../api/auth";

function renderLogin(initialEntry = "/login") {
  const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Login />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Login", () => {
  beforeEach(() => {
    sessionStorage.clear();
    vi.mocked(login).mockReset();
  });

  it("always shows the demo-credential hint (D-23)", () => {
    renderLogin();
    expect(
      screen.getByText("Demo: admin/admin (admin) or viewer/viewer (read-only)"),
    ).toBeInTheDocument();
  });

  it("disables Log In until both fields are non-empty (partial-state coverage)", async () => {
    const user = userEvent.setup();
    renderLogin();
    const submitButton = screen.getByRole("button", { name: /log in/i });
    expect(submitButton).toBeDisabled();

    await user.type(screen.getByLabelText(/username/i), "admin");
    expect(submitButton).toBeDisabled();

    await user.type(screen.getByLabelText(/password/i), "admin");
    expect(submitButton).toBeEnabled();
  });

  it("renders the server detail inline in Destructive red on a failed login (D-27)", async () => {
    vi.mocked(login).mockRejectedValueOnce(
      new ApiError("Incorrect username or password", 401),
    );
    const user = userEvent.setup();
    renderLogin();

    await user.type(screen.getByLabelText(/username/i), "admin");
    await user.type(screen.getByLabelText(/password/i), "wrong");
    await user.click(screen.getByRole("button", { name: /log in/i }));

    const error = await screen.findByText("Couldn't log in: Incorrect username or password");
    expect(error).toBeInTheDocument();
    expect(error).toHaveClass("text-red-600");
  });

  it("shows the session-expired banner when arriving at ?reason=expired (D-25)", () => {
    renderLogin("/login?reason=expired");
    expect(screen.getByText("Your session expired. Log in again.")).toBeInTheDocument();
  });
});
