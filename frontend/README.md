# Odyssey Probate Pipeline -- Dashboard

React 19 + TypeScript + Vite 7 + Tailwind 4 operator dashboard, consuming the
FastAPI/SSE backend built in Phase 4. See `.planning/phases/05-dashboard-the-operator-ui/`
for the design contract (`05-UI-SPEC.md`) and implementation decisions
(`05-CONTEXT.md`).

## Scripts

- `npm run dev` -- Vite dev server (proxies `/api` to `http://localhost:8000`)
- `npm run build` -- type-check (`tsc -b`) then production build
- `npm run test` -- Vitest + React Testing Library
- `npm run preview` -- preview the production build locally

## Stack

Pinned per `.claude/CLAUDE.md` (Vite 7.x, `@vitejs/plugin-react` 5.x --
**not** the 6.x/Vite-8 pair -- React 19.2.x, Tailwind 4.x via
`@tailwindcss/vite`, TypeScript 5.9.x, `react-router` 7.x, TanStack Query
5.x, Vitest 3.x). Components are `shadcn`-generated Radix primitives under
`src/components/ui/`.
