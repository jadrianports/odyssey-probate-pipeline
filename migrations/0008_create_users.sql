-- `users` credential store (D-01/D-02, API-06/API-07): a small lookup
-- table -- username, bcrypt password_hash, role -- backing the JWT
-- OAuth2-password-flow login. Seeded from ADMIN_PASSWORD/VIEWER_PASSWORD
-- at API lifespan startup (src/data/seed_users.py::seed_users), not by
-- this migration itself. No plaintext password column exists.

CREATE TABLE users (
    id              BIGSERIAL PRIMARY KEY,
    username        TEXT NOT NULL,
    password_hash   TEXT NOT NULL,
    role            TEXT NOT NULL
                        CHECK (role IN ('admin','viewer')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (username)
);
