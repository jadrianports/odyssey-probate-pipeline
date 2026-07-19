-- `jobs` records one live/mutable row per submitted discovery job (D-14):
-- the lifecycle status a job moves through (queued -> running ->
-- completed/degraded), independent of `job_runs`' frozen point-in-time
-- snapshot (see 0007_alter_job_runs.sql).

CREATE TABLE jobs (
    id              BIGSERIAL PRIMARY KEY,
    source          TEXT NOT NULL,
    date_from       TEXT NOT NULL,
    date_to         TEXT NOT NULL,
    overlap_days    INT NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'running', 'completed', 'degraded')),
    submitted_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    reported_count  INT,
    degraded        BOOLEAN NOT NULL DEFAULT false
);
