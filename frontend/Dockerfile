# Phase 5 frontend image (D-28): multi-stage Node build -> static serve, so
# `docker compose up` reaches a working dashboard this phase. Deliberately
# minimal -- nginx same-origin fronting, non-root user, healthcheck-gated
# startup ordering, and restart policies are all explicitly Phase 6 (OPS),
# same "hardening deferred" posture as the repo's root Dockerfile.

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
# A minimal static file server (the `serve` package) stands in for nginx
# this phase -- Phase 6 replaces this entire stage with nginx same-origin
# fronting + the /api proxy (D-28).
FROM node:22-alpine AS serve-stage

WORKDIR /app

RUN npm install --global serve@^14

COPY --from=build /app/dist ./dist

EXPOSE 4173

CMD ["serve", "-s", "dist", "-l", "4173"]
