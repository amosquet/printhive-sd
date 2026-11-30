BEGIN;

CREATE TABLE IF NOT EXISTS print_submissions (
    id UUID PRIMARY KEY,
    title TEXT NOT NULL,
    email TEXT NOT NULL,
    notes TEXT NOT NULL,
    request_hash BYTEA NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS print_submission_parts (
    id UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    submission_id UUID NOT NULL REFERENCES print_submissions (id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    filename TEXT NOT NULL,
    settings JSONB NOT NULL,
    model BYTEA NOT NULL,
    model_sha256 BYTEA NOT NULL,
    lifecycle_status TEXT NOT NULL DEFAULT 'submitted' CHECK (
        lifecycle_status IN (
            'submitted', 'slicing', 'queued', 'assigned', 'printing',
            'ready_for_pickup', 'picked_up', 'requeued',
            'needs_student_action', 'canceled'
        )
    ),
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    current_cubby_code TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    PRIMARY KEY (submission_id, position)
);

COMMIT;
