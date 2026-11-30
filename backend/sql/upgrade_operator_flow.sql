-- Upgrade databases created by the earlier submission-level schema.
BEGIN;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
ALTER TABLE print_submission_parts ADD COLUMN IF NOT EXISTS id UUID DEFAULT gen_random_uuid();
UPDATE print_submission_parts SET id = gen_random_uuid() WHERE id IS NULL;
ALTER TABLE print_submission_parts ALTER COLUMN id SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS print_submission_parts_id_idx ON print_submission_parts(id);

ALTER TABLE print_submission_parts ADD COLUMN IF NOT EXISTS model_sha256 BYTEA;
UPDATE print_submission_parts SET model_sha256 = digest(model, 'sha256') WHERE model_sha256 IS NULL;
ALTER TABLE print_submission_parts ALTER COLUMN model_sha256 SET NOT NULL;
ALTER TABLE print_submission_parts ADD COLUMN IF NOT EXISTS lifecycle_status TEXT NOT NULL DEFAULT 'submitted';
ALTER TABLE print_submission_parts ADD COLUMN IF NOT EXISTS retry_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE print_submission_parts ADD COLUMN IF NOT EXISTS current_cubby_code TEXT;
ALTER TABLE print_submission_parts ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE print_submission_parts ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;

-- Convert the earlier one-job-per-submission queue without discarding completed work.
DROP TRIGGER IF EXISTS queue_print_submission ON print_submissions;
DROP FUNCTION IF EXISTS queue_print_submission();
DO $$
BEGIN
    IF to_regclass('slice_jobs') IS NOT NULL
       AND EXISTS (
           SELECT 1 FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = 'slice_jobs'
             AND column_name = 'submission_id'
       ) THEN
        EXECUTE 'ALTER TABLE slice_jobs ADD COLUMN IF NOT EXISTS part_id UUID';
        EXECUTE 'UPDATE slice_jobs j SET part_id = (
            SELECT p.id FROM print_submission_parts p
            WHERE p.submission_id = j.submission_id ORDER BY p.position LIMIT 1
        ) WHERE part_id IS NULL';
        EXECUTE 'ALTER TABLE slice_jobs ALTER COLUMN part_id SET NOT NULL';
        EXECUTE 'ALTER TABLE slice_jobs DROP CONSTRAINT IF EXISTS slice_jobs_pkey';
        EXECUTE 'ALTER TABLE slice_jobs DROP CONSTRAINT IF EXISTS slice_jobs_submission_id_fkey';
        EXECUTE 'ALTER TABLE slice_jobs ADD PRIMARY KEY (part_id)';
        EXECUTE 'ALTER TABLE slice_jobs ADD CONSTRAINT slice_jobs_part_id_fkey
                 FOREIGN KEY (part_id) REFERENCES print_submission_parts(id) ON DELETE CASCADE';
        EXECUTE 'ALTER TABLE slice_jobs DROP COLUMN submission_id';
    END IF;
END $$;
COMMIT;
