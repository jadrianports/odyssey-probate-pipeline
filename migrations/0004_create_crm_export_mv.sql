-- `crm_export` materialized view: the role->slot pivot that reproduces
-- legacy's flat CRM CSV shape from the normalized `parties` table
-- (DATA-06, D-03, D-06).
--
-- `role_slots` assigns each party a slot via case-insensitive substring
-- match: "applicant"/"petitioner" -> applicant, "decedent"/"deceased" ->
-- decedent, anything else -> NULL (dropped from the projection, though it
-- remains stored in `parties`). `slot_winners` then picks the LAST match
-- in document order per (case_number, slot) -- `ORDER BY ... party_ordinal
-- DESC` is what makes DISTINCT ON keep the last, not first, row -- exactly
-- reproducing legacy's "last match wins" rule (_extract_parties).
--
-- The final SELECT exposes RAW fields only -- no title-casing, no address
-- splitting, no fallback chain. That formatting stays in the verbatim
-- Python exporter (D-06/D-07); pushing it into SQL would risk `initcap`
-- silently diverging from Python's `.title()`.
--
-- The plain UNIQUE index on `case_number` (no WHERE, no expression) is
-- required by `REFRESH MATERIALIZED VIEW CONCURRENTLY` (Plan 05, DATA-07).

CREATE MATERIALIZED VIEW crm_export AS
WITH role_slots AS (
    SELECT
        p.case_number,
        p.party_ordinal,
        p.name,
        p.address,
        p.is_confidential,
        p.dod,
        CASE
            WHEN p.role ILIKE '%applicant%' OR p.role ILIKE '%petitioner%' THEN 'applicant'
            WHEN p.role ILIKE '%decedent%'  OR p.role ILIKE '%deceased%'   THEN 'decedent'
        END AS slot
    FROM parties p
),
slot_winners AS (
    -- last match in document order wins (D-03) -- party_ordinal DESC
    -- breaks the tie so DISTINCT ON keeps the LAST row per slot.
    SELECT DISTINCT ON (case_number, slot)
        case_number, slot, name, address, is_confidential, dod
    FROM role_slots
    WHERE slot IS NOT NULL
    ORDER BY case_number, slot, party_ordinal DESC
)
SELECT
    c.id,
    c.case_number,
    c.case_id,
    c.filing_date,
    c.case_status,
    dec.name     AS decedent_name,
    dec.address  AS decedent_address,
    dec.dod      AS decedent_dod,
    app.name     AS applicant_name,
    app.address  AS applicant_address,
    c.prop_street, c.prop_city, c.prop_state, c.prop_zip,
    c.mailing_street, c.mailing_city, c.mailing_state, c.mailing_zip
FROM cases c
LEFT JOIN slot_winners dec ON dec.case_number = c.case_number AND dec.slot = 'decedent'
LEFT JOIN slot_winners app ON app.case_number = c.case_number AND app.slot = 'applicant'
WITH DATA;

-- Required for REFRESH ... CONCURRENTLY (DATA-07) -- plain columns, no
-- WHERE/expression.
CREATE UNIQUE INDEX crm_export_case_number_idx ON crm_export (case_number);
