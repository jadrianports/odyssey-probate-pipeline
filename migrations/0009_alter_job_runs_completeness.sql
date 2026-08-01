-- `job_runs` gains six nullable columns holding the frozen per-run field-
-- completeness snapshot (D-21): computed exactly once, at finalize, from the
-- run's own `work_items` -> `cases` -> `parties` join chain
-- (`maybe_finalize`'s `_COMPLETENESS_SQL`) and never re-derived on a later
-- scrape or changed when a later job re-upserts the same case, so `/metrics`
-- keeps reading the one table it already reads and two scrapes of the same
-- run can never disagree. `completeness_cases` is the denominator -- the
-- count of this run's `done` work items that resolved to a `cases` row --
-- and the five ratio columns (suffixes matching
-- `src.sources.odyssey.contract.CRM_LOAD_BEARING_FIELDS` member-for-member,
-- in order: case_number, filing_date, name, role, address) are 0-1
-- fractions stored NUMERIC(6,4), matching `parse_failure_rate`'s existing
-- convention. All six columns are nullable with NO DEFAULT: pre-existing
-- `job_runs` rows -- including the two real Phase 10 harvest runs -- read
-- NULL for every one of them and are deliberately NOT backfilled, and both
-- consumers of these columns (`src/api/health.py`'s Prometheus collector
-- and the JobDetail completeness panel) must treat NULL as "not measured",
-- never as zero -- a DEFAULT of 0 would collapse "never measured" into
-- "measured as fully absent", turning a pre-migration row or a genuinely
-- zero-case run into false evidence of total selector drift. `case_number`
-- is the `cases` upsert conflict target (0001_create_cases.sql) and is
-- therefore present by construction on every row that reaches this join, so
-- `completeness_case_number` is expected to read 1.0000 on every healthy
-- run -- an honest, documented constant rather than a silently vacuous
-- series.

ALTER TABLE job_runs
    ADD COLUMN completeness_cases        INT,
    ADD COLUMN completeness_case_number  NUMERIC(6,4),
    ADD COLUMN completeness_filing_date  NUMERIC(6,4),
    ADD COLUMN completeness_name         NUMERIC(6,4),
    ADD COLUMN completeness_role         NUMERIC(6,4),
    ADD COLUMN completeness_address      NUMERIC(6,4);
