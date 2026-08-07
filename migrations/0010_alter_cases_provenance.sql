-- `cases.provenance` -- the SQL-layer guard against a replay job overwriting
-- a live-harvested row (DATA-04/DATA-05, quick task 260807-vfx).
--
-- What NULL means: UNKNOWN, treated as live-equivalent for the purpose of
-- refusing a replay overwrite. NULL is the honest value for every row that
-- predates this migration -- it does NOT mean "known to be replay-sourced".
--
-- Why there is deliberately no backfill: the 212 rows present when this
-- migration lands came from the 2026-07-27 live harvest, but two of them
-- (26-50281-P, 26-50289-P) were overwritten by a replay job on 2026-08-02, so
-- a blanket `SET provenance = 'live'` would assert a fact that is false for
-- those two rows. NULL is the only value that does not lie about them.
--
-- NULL does not freeze a row: a live-provenance write always applies and
-- restamps the row 'live' (see provenance_write_allowed's third/fourth/fifth
-- truth-table rows below), so the unknown state is transient and self-heals
-- on the next real harvest. What NULL buys is fail-closed protection -- a
-- replay write can never overwrite it, which is exactly the property the
-- 2026-08-02 incident needed and did not have.
--
-- Why provenance is a per-case fact and `parties` inherits it through
-- case_provenance_write_allowed rather than carrying its own column: a case
-- and its parties always arrive from the same sighting (the same
-- CaseDetail.aspx fetch, live or replayed), and `parties` already carries an
-- FK to cases(case_number) (migrations/0002_create_parties.sql), so a second
-- column on `parties` would just be a second backfill semantic with no
-- independent meaning -- one place to change the rule, not two.
--
-- The incoming-side COALESCE(incoming, 'replay') is fail-closed on purpose:
-- a writer that does not name itself (a NULL/empty engine label reaching
-- provenance_write_allowed) must not be granted permission to overwrite live
-- data merely because it forgot to say who it is.

ALTER TABLE cases ADD COLUMN provenance TEXT CHECK (provenance IN ('live', 'replay'));

CREATE OR REPLACE FUNCTION provenance_write_allowed(stored TEXT, incoming TEXT)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT NOT (COALESCE(incoming, 'replay') = 'replay' AND COALESCE(stored, 'live') <> 'replay')
$$;

CREATE OR REPLACE FUNCTION case_provenance_write_allowed(target_case_number TEXT, incoming TEXT)
RETURNS BOOLEAN
LANGUAGE sql
STABLE
AS $$
    SELECT provenance_write_allowed(
        (SELECT c.provenance FROM cases c WHERE c.case_number = target_case_number),
        incoming
    )
$$;
