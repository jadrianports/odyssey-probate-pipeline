-- `work_items` is the Postgres claim/complete/fail state machine (QUEUE-02,
-- QUEUE-03, QUEUE-04, QUEUE-07) under one discovered `jobs` row. `lease_token`
-- is the fencing token (D-06) minted from `work_item_lease_seq` on claim;
-- `lease_expires_at` is the D-05 lease TTL the reaper sweeps against.
-- `retry_count` is bumped on both the worker-failure requeue path and the
-- reaper's stale-lease requeue path (RESEARCH.md Postgres Claim/Complete/Fail
-- State Machine) so a crash-looping item still hits its `max_attempts`
-- budget instead of being reaped forever. UNIQUE (job_id, case_id) is the
-- D-15 per-job dedup guard.

CREATE SEQUENCE work_item_lease_seq;

CREATE TABLE work_items (
    id                BIGSERIAL PRIMARY KEY,
    job_id            BIGINT NOT NULL REFERENCES jobs(id),
    case_id           TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'claimed', 'done', 'failed')),
    claimed_by        TEXT,
    claimed_at        TIMESTAMPTZ,
    lease_token       BIGINT,
    lease_expires_at  TIMESTAMPTZ,
    available_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    retry_count       INT NOT NULL DEFAULT 0,
    requeue_count     INT NOT NULL DEFAULT 0,
    last_error        TEXT,
    completed_at      TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (job_id, case_id)
);

-- Cheap claim lookups: only pending, ready-to-run rows.
CREATE INDEX work_items_claim_idx ON work_items (job_id, available_at)
    WHERE status = 'pending';

-- Cheap reaper sweep: only claimed rows, ordered by expiry.
CREATE INDEX work_items_reaper_idx ON work_items (lease_expires_at)
    WHERE status = 'claimed';
