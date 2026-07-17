-- Normalized `parties` table -- the singular-to-plural transition (DATA-01).
--
-- Legacy stored parties in fixed `applicant_*`/`decedent_*` columns and
-- silently dropped any third party ("Other/Unknown"). This table stores
-- ALL N parties per case, one row each, keyed for per-party upsert on
-- (case_number, party_ordinal) (D-11). `role` is stored verbatim -- no
-- role-to-column mapping lives in this table; that pivot is the
-- `crm_export` materialized view's job (0004, DATA-06).
--
-- `party_ordinal` is 0-based to match Python's `enumerate(parties)` with
-- zero translation.
--
-- `address` is three-valued per D-16: NULL (genuinely absent), the literal
-- "** Confidential Address **" (court withheld it), or a real address.

CREATE TABLE parties (
    case_number     TEXT NOT NULL REFERENCES cases(case_number)
                         ON UPDATE CASCADE ON DELETE CASCADE,
    party_ordinal   INT NOT NULL CHECK (party_ordinal >= 0),
    role            TEXT NOT NULL,
    name            TEXT NOT NULL,
    address         TEXT,
    is_confidential BOOLEAN NOT NULL DEFAULT FALSE,
    gender          TEXT,
    dod             TEXT,
    attorney        TEXT,
    attorney_phone  TEXT,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (case_number, party_ordinal)
);
