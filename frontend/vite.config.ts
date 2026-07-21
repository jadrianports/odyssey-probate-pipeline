import path from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    proxy: {
      // Dev-only convenience: lets the Vite dev server reach the FastAPI
      // backend without needing CORS at all. The production `frontend`
      // compose service (docker-compose.yml, D-28) is a separate static
      // container and relies on the api service's CORS_ALLOW_ORIGINS
      // instead -- both paths are valid, this proxy is the local-dev one.
      "/api": {
        target: "http://localhost:8000",
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/api/, ""),
      },
    },
  },
});
