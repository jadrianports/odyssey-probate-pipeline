# Phase 5 frontend image (D-28): multi-stage Node build -> nginx static serve
# + same-origin /api proxy, so `docker compose up` reaches a working dashboard
# this phase. Deliberately minimal -- non-root user, healthcheck-gated startup
# ordering, and restart policies are all explicitly Phase 6 (OPS), same
# "hardening deferred" posture as the repo's root Dockerfile.
#
# The /api proxy is NOT deferrable hardening: client.ts uses a relative
# `API_BASE = "/api"`, so without it the dashboard cannot reach FastAPI at all
# (UAT G-05-1 -- login returned the SPA index.html instead of a token).

# ---- build stage ---------------------------------------------------------
# node:22-alpine satisfies Vite 7's own >=20.19 / >=22.12 requirement
# (05-RESEARCH.md Environment Availability).
FROM node:22-alpine AS build

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run build

# ---- static-serve stage ---------------------------------------------------
# nginx serves the built SPA and reverse-proxies /api/* to the api service
# (see nginx.conf). This replaces the previous `serve -s dist`, which had no
# proxy capability and answered every /api/* call with index.html.
FROM nginx:1.27-alpine AS serve-stage

COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 4173

CMD ["nginx", "-g", "daemon off;"]
