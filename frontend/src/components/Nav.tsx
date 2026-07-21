import { NavLink } from "react-router";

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
    </nav>
  );
}
