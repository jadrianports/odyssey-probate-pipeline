import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { Nav } from "./Nav";
import { setToken } from "../api/client";

// UAT G-05-6: useAuth exported a working logout() that nothing ever called, so
// there was no way to end a session from the UI. These cover the control that
// now wires it up.

function seedToken(role: string) {
  // Minimal unsigned JWT shape -- useAuth only base64url-decodes the payload
  // for exp/role; signature verification is the server's job.
  const payload = { sub: role, role, exp: Math.floor(Date.now() / 1000) + 3600 };
  const b64url = (o: object) =>
    btoa(JSON.stringify(o)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  setToken(`${b64url({ alg: "HS256", typ: "JWT" })}.${b64url(payload)}.sig`);
}

function renderNav() {
  return render(
    <MemoryRouter>
      <Nav />
    </MemoryRouter>,
  );
}

describe("Nav", () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it("shows the signed-in role and a Log out control", () => {
    seedToken("viewer");
    renderNav();

    expect(screen.getByText(/signed in as viewer/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Log out" })).toBeInTheDocument();
  });

  it("clears the stored token AND leaves the authenticated view when Log out is clicked", async () => {
    const user = userEvent.setup();
    const assign = vi.fn();
    Object.defineProperty(window, "location", {
      value: { ...window.location, assign },
      writable: true,
      configurable: true,
    });

    seedToken("admin");
    renderNav();

    expect(sessionStorage.getItem("token")).not.toBeNull();

    await user.click(screen.getByRole("button", { name: "Log out" }));

    expect(sessionStorage.getItem("token")).toBeNull();
    // Clearing state alone is not enough: useAuth keeps the token in
    // per-instance useState, so AuthenticatedLayout's own instance would still
    // read isAuthenticated=true and keep rendering the app shell. The hard
    // navigate is what actually ends the session for the whole tree.
    expect(assign).toHaveBeenCalledWith("/login");
  });

  it("still renders all three nav items regardless of role (D-26)", () => {
    seedToken("viewer");
    renderNav();

    expect(screen.getByRole("link", { name: "Dashboard" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Cases" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Runs" })).toBeInTheDocument();
  });
});
