BEGIN;

CREATE TABLE IF NOT EXISTS operator_prototype_state (
    id TEXT PRIMARY KEY,
    payload JSONB NOT NULL,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMIT;
