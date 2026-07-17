-- `job_runs` records one row per ingest run: engine, duration, and the
-- found/new/changed/unchanged counts the per-row upsert RETURNING values
-- feed (D-09, DATA-10).

CREATE TABLE job_runs (
    id                  BIGSERIAL PRIMARY KEY,
    engine              TEXT NOT NULL,
    started_at          TIMESTAMPTZ NOT NULL,
    finished_at         TIMESTAMPTZ,
    duration_seconds    NUMERIC(10,3),
    cases_found         INT NOT NULL DEFAULT 0,
    cases_new           INT NOT NULL DEFAULT 0,
    cases_changed       INT NOT NULL DEFAULT 0,
    cases_unchanged     INT NOT NULL DEFAULT 0,
    parse_failures      INT NOT NULL DEFAULT 0,
    parse_failure_rate  NUMERIC(6,4)
);
