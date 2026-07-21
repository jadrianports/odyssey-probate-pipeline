import { NavLink } from "react-router";
import { useAuth } from "../hooks/useAuth";
import { Button } from "./ui/button";

// 05-UI-SPEC Nav considerations: exactly three hard-coded routes, always all
// three regardless of role -- a viewer sees every nav item and finds the
// per-view controls disabled instead of a hidden nav item (D-26). No
// responsive collapse: desktop-only, >=1024px (05-UI-SPEC Viewport
// Constraint).
const NAV_ITEMS = [
  { to: "/", label: "Dashboard" },
  { to: "/cases", label: "Cases" },
  { to: "/runs", label: "Runs" },
] as const;

export function Nav() {
  // UAT G-05-6: useAuth already exposed a working logout(), but nothing ever
  // called it -- there was no way to end a session short of closing the tab,
  // which also made the phase's own "log out, log in as viewer" walkthrough
  // step unperformable.
  //
  // useAuth holds its token in per-instance useState with no shared store, so
  // clearing it here does NOT re-render AuthenticatedLayout's own useAuth
  // instance -- a state-only logout wipes sessionStorage but leaves the user
  // sitting on an authenticated-looking view until something else remounts.
  // Hard-navigate instead, exactly as the dead-token path already does
  // (useJobEvents), which also drops the React Query cache so the next user
  // never sees the previous session's data.
  const { role, logout } = useAuth();

  const handleLogout = () => {
    logout();
    window.location.assign("/login");
  };

  return (
    <nav className="flex h-14 items-center gap-6 border-b border-zinc-200 bg-zinc-100 px-8">
      {NAV_ITEMS.map((item) => (
        <NavLink
          key={item.to}
          to={item.to}
          end={item.to === "/"}
          className={({ isActive }) =>
            [
              "-mb-px border-b-2 pb-1 text-sm transition-colors",
              isActive
                ? "border-indigo-600 font-semibold text-indigo-600"
                : "border-transparent font-normal text-zinc-500 hover:text-zinc-900",
            ].join(" ")
          }
        >
          {item.label}
        </NavLink>
      ))}

      {/* Right-aligned session controls. The role is Label 12/600 per the
          typography scale; Log out is a ghost button because Accent is
          reserved for each view's primary action (05-UI-SPEC Color). */}
      <div className="ml-auto flex items-center gap-3">
        {role ? (
          <span className="text-xs font-semibold text-zinc-500">
            Signed in as {role}
          </span>
        ) : null}
        <Button variant="ghost" size="sm" onClick={handleLogout}>
          Log out
        </Button>
      </div>
    </nav>
  );
}
