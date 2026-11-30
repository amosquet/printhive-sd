-- Operator workflow, printer state, persisted plates and durable side effects.
-- Apply after print_submissions.sql and slice_jobs.sql.
BEGIN;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS operators (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    password_hash TEXT,
    role TEXT NOT NULL DEFAULT 'operator' CHECK (role IN ('operator', 'admin')),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS operator_sessions (
    token_hash BYTEA PRIMARY KEY,
    operator_id UUID NOT NULL REFERENCES operators(id) ON DELETE CASCADE,
    csrf_hash BYTEA NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS operator_sessions_expiry_idx ON operator_sessions(expires_at);

CREATE TABLE IF NOT EXISTS staff_shifts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    operator_id UUID REFERENCES operators(id) ON DELETE SET NULL,
    starts_at TIMESTAMPTZ NOT NULL,
    ends_at TIMESTAMPTZ NOT NULL,
    CHECK (ends_at > starts_at)
);
CREATE INDEX IF NOT EXISTS staff_shifts_window_idx ON staff_shifts(starts_at, ends_at);

CREATE TABLE IF NOT EXISTS printers (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    manufacturer TEXT NOT NULL,
    build_width_mm DOUBLE PRECISION NOT NULL,
    build_depth_mm DOUBLE PRECISION NOT NULL,
    build_height_mm DOUBLE PRECISION NOT NULL,
    state TEXT NOT NULL DEFAULT 'available' CHECK (
        state IN ('offline', 'available', 'dispatch_pending', 'printing',
                  'finished_needs_clearing', 'error', 'maintenance', 'held')
    ),
    held BOOLEAN NOT NULL DEFAULT FALSE,
    bed_cleared BOOLEAN NOT NULL DEFAULT FALSE,
    current_plate_id UUID,
    relay_connected BOOLEAN NOT NULL DEFAULT FALSE,
    telemetry JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_telemetry_at TIMESTAMPTZ,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0)
);

CREATE TABLE IF NOT EXISTS print_plates (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    printer_id TEXT NOT NULL REFERENCES printers(id),
    title TEXT NOT NULL,
    material TEXT NOT NULL,
    color TEXT NOT NULL,
    profile TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'planned' CHECK (
        status IN ('planned', 'dispatch_pending', 'printing',
                   'awaiting_clearance', 'cleared', 'completed', 'failed')
    ),
    duration_s DOUBLE PRECISION CHECK (duration_s > 0),
    gcode BYTEA,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    cleared_at TIMESTAMPTZ,
    cleared_by UUID REFERENCES operators(id),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS print_plates_dispatch_idx
    ON print_plates(printer_id, status, created_at);

CREATE TABLE IF NOT EXISTS print_plate_parts (
    plate_id UUID NOT NULL REFERENCES print_plates(id) ON DELETE CASCADE,
    part_id UUID NOT NULL REFERENCES print_submission_parts(id) ON DELETE RESTRICT,
    x_mm DOUBLE PRECISION NOT NULL DEFAULT 0,
    y_mm DOUBLE PRECISION NOT NULL DEFAULT 0,
    width_mm DOUBLE PRECISION NOT NULL DEFAULT 0,
    height_mm DOUBLE PRECISION NOT NULL DEFAULT 0,
    rotated BOOLEAN NOT NULL DEFAULT FALSE,
    outcome TEXT CHECK (outcome IN ('success', 'bed_adhesion', 'filament', 'model', 'other')),
    failure_note TEXT,
    cubby_code TEXT,
    removed_at TIMESTAMPTZ,
    PRIMARY KEY (plate_id, part_id)
);

CREATE TABLE IF NOT EXISTS cubbies (
    code TEXT PRIMARY KEY,
    active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS printer_commands (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    printer_id TEXT NOT NULL REFERENCES printers(id),
    plate_id UUID REFERENCES print_plates(id),
    command_type TEXT NOT NULL CHECK (command_type IN ('dispatch', 'hold', 'offline', 'resume')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'acknowledged', 'failed')),
    idempotency_key TEXT NOT NULL UNIQUE,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    acknowledged_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS edge_events (
    event_id TEXT PRIMARY KEY,
    printer_id TEXT NOT NULL REFERENCES printers(id),
    payload JSONB NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS operator_actions (
    idempotency_key TEXT PRIMARY KEY,
    operator_id UUID NOT NULL REFERENCES operators(id),
    action_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    response JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS notification_outbox (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    part_id UUID REFERENCES print_submission_parts(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    payload JSONB NOT NULL,
    sent_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS audit_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    operator_id UUID REFERENCES operators(id) ON DELETE SET NULL,
    event_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO printers
    (id, display_name, manufacturer, build_width_mm, build_depth_mm, build_height_mm)
VALUES
    ('bambu-h2d-pro', 'Bambu H2D Pro', 'Bambu Lab', 350, 320, 325),
    ('prusa-core-one+', 'Prusa Core ONE+', 'Prusa Research', 250, 220, 270)
ON CONFLICT (id) DO NOTHING;

INSERT INTO cubbies(code)
SELECT prefix || '-' || lpad(number::text, 2, '0')
FROM unnest(ARRAY['A', 'B']) AS prefix
CROSS JOIN generate_series(1, 10) AS number
ON CONFLICT (code) DO NOTHING;

COMMIT;
