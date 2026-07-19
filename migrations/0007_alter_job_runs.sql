-- `job_runs` gains a link back to the live `jobs` row plus its own frozen
-- snapshot of the reported/degraded outcome (D-13/Q6): `job_runs` stays the
-- point-in-time record of one run, while `jobs` remains the mutable
-- lifecycle row these columns now reference.

ALTER TABLE job_runs
    ADD COLUMN job_id         BIGINT REFERENCES jobs(id),
    ADD COLUMN reported_count INT,
    ADD COLUMN degraded       BOOLEAN NOT NULL DEFAULT false;
