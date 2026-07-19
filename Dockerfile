# Minimal Phase 3 worker/reaper image (QUEUE-05/QUEUE-03). Deliberately lean:
# only [project] dependencies are installed (httpx/bs4/lxml/tenacity/psycopg/
# redis) -- never [project.optional-dependencies].dev, so Playwright never
# ships in this image (OPS-06 keeps the browser-driven benchmark leg out of
# the production/demo container entirely). Hardening (multi-stage build,
# non-root user, healthcheck-gated migrations, nginx) is explicitly Phase 6
# (OPS) -- this Dockerfile exists only to make the docker-kill durability
# demo (03-08-PLAN.md) runnable.
FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
COPY migrations ./migrations

RUN pip install --no-cache-dir .

# PYTHONIOENCODING=utf-8: the legacy dev environment's cp1252 console
# UnicodeEncodeError gotcha (STATE.md) never applies inside this image, but
# setting it here means the same image behaves identically regardless of
# host OS. PYTHONPATH=/app: src.* is importable as `python -m src.queue.*`
# without an editable install. PYTHONUNBUFFERED=1: log lines reach
# `docker compose logs`/`docker logs` immediately, not buffered until exit --
# needed to observe the reaper's "reaped stale claim" log during the
# docker-kill demo.
ENV PYTHONPATH=/app \
    PYTHONIOENCODING=utf-8 \
    PYTHONUNBUFFERED=1

# No default CMD -- docker-compose.yml's worker/reaper services (and any
# `docker compose run --rm worker python -m src.queue.<dispatch|consumer|worker>`
# override, per this plan's demo) each set their own command against this
# one image.
