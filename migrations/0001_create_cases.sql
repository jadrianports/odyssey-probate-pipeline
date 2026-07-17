-- Normalized `cases` table (DATA-01, DATA-10).
--
-- `case_number` is the ON CONFLICT key / upsert conflict target (D-10) --
-- it defines "the same case". `case_id` is also stored, UNIQUE and NOT
-- NULL, as the join key for detail re-fetch / MCAD lookups, but is never
-- the conflict target itself.
--
-- All date-shaped fields (`filing_date`) are stored TEXT, verbatim --
-- legacy never reformats these (`_proper_case`'s own pass-through list),
-- so reformatting into DATE + to_char() would introduce a byte-parity
-- risk this phase does not need to take (RESEARCH Pitfall 1).
--
-- The eight MCAD columns are nullable and populated only in Phase 3 (D-08).

CREATE TABLE cases (
    id              BIGSERIAL PRIMARY KEY,
    case_number     TEXT NOT NULL,
    case_id         TEXT NOT NULL,
    filing_date     TEXT,
    case_type       TEXT,
    case_status     TEXT,
    prop_street     TEXT,
    prop_city       TEXT,
    prop_state      TEXT,
    prop_zip        TEXT,
    mailing_street  TEXT,
    mailing_city    TEXT,
    mailing_state   TEXT,
    mailing_zip     TEXT,
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (case_number),
    UNIQUE (case_id)
);
