import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import "./index.css";
import App from "./App.tsx";

// D-18: TanStack Query is the sole data layer for every view this phase
// builds. The route tree / auth wiring / SSE hook land in 05-06/05-07 --
// this scaffold task only proves the provider mounts and the app builds.
const queryClient = new QueryClient();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>
  </StrictMode>,
);
