import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router";
import "./index.css";
import App from "./App.tsx";
import { queryClient } from "./lib/queryClient";
import { TooltipProvider } from "./components/ui/tooltip";

// D-18: the shared QueryClient instance from lib/queryClient.ts, not a
// locally-constructed one -- it carries the global 401 interceptor (D-25)
// that clears a dead token and redirects to /login on any query/mutation
// failure. TooltipProvider wraps the tree once here so AdminGate's
// visible-but-disabled tooltip (D-26) works anywhere it's used.
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <TooltipProvider>
          <App />
        </TooltipProvider>
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
);
