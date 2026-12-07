import { sql } from 'drizzle-orm';
import {
  blob,
  index,
  integer,
  primaryKey,
  real,
  sqliteTable,
  text,
  uniqueIndex,
} from 'drizzle-orm/sqlite-core';

const utcNow = sql`(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))`;

export const users = sqliteTable('users', {
  id: text('id').primaryKey(),
  email: text('email').unique(),
  phIdUuid: text('ph_id_uuid').unique(),
  displayName: text('display_name'),
  role: text('role', { enum: ['student', 'staff', 'admin'] })
    .notNull()
    .default('student'),
  emailVerifiedAt: text('email_verified_at'),
  createdAt: text('created_at').notNull().default(utcNow),
  updatedAt: text('updated_at').notNull().default(utcNow),
});

export const emailVerificationCodes = sqliteTable(
  'email_verification_codes',
  {
    id: text('id').primaryKey(),
    email: text('email').notNull(),
    codeHash: text('code_hash').notNull(),
    expiresAt: text('expires_at').notNull(),
    consumedAt: text('consumed_at'),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [
    index('email_verification_codes_email_expires_idx').on(table.email, table.expiresAt),
  ],
);

export const sessions = sqliteTable(
  'sessions',
  {
    id: text('id').primaryKey(),
    userId: text('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    authMethod: text('auth_method', { enum: ['email', 'purdue_hackers_id'] }).notNull(),
    tokenHash: text('token_hash').notNull().unique(),
    expiresAt: text('expires_at').notNull(),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [index('sessions_user_id_idx').on(table.userId)],
);

export const printSubmissions = sqliteTable(
  'print_submissions',
  {
    id: text('id').primaryKey(),
    userId: text('user_id').references(() => users.id, { onDelete: 'set null' }),
    title: text('title').notNull(),
    email: text('email').notNull(),
    notes: text('notes').notNull().default(''),
    requestHash: text('request_hash').notNull(),
    status: text('status', {
      enum: ['submitted', 'slicing', 'queued', 'printing', 'ready', 'picked_up', 'failed', 'canceled'],
    })
      .notNull()
      .default('submitted'),
    priority: real('priority').notNull().default(0),
    cubby: text('cubby'),
    createdAt: text('created_at').notNull().default(utcNow),
    updatedAt: text('updated_at').notNull().default(utcNow),
  },
  (table) => [
    index('print_submissions_user_id_idx').on(table.userId),
    index('print_submissions_email_idx').on(table.email),
    index('print_submissions_status_idx').on(table.status),
    index('print_submissions_created_at_idx').on(table.createdAt),
  ],
);

export const printSubmissionParts = sqliteTable(
  'print_submission_parts',
  {
    id: text('id').primaryKey(),
    submissionId: text('submission_id')
      .notNull()
      .references(() => printSubmissions.id, { onDelete: 'cascade' }),
    position: integer('position').notNull(),
    filename: text('filename').notNull(),
    fileSizeBytes: integer('file_size_bytes').notNull(),
    fileSha256: text('file_sha256').notNull(),
    model: blob('model', { mode: 'buffer' }).notNull(),
    profile: text('profile', { enum: ['draft', 'standard', 'high_strength'] }).notNull(),
    material: text('material').notNull(),
    color: text('color').notNull(),
    supports: text('supports', { enum: ['operator', 'none', 'tree', 'normal'] }).notNull(),
    supportAngle: integer('support_angle'),
    units: text('units', { enum: ['mm', 'm', 'in'] }).notNull(),
    scalePercent: real('scale_percent').notNull(),
    copies: integer('copies').notNull().default(1),
    mirror: integer('mirror', { mode: 'boolean' }).notNull().default(false),
    rotation: text('rotation', { mode: 'json' }).$type<number[]>().notNull(),
    bboxXMm: real('bbox_x_mm'),
    bboxYMm: real('bbox_y_mm'),
    bboxZMm: real('bbox_z_mm'),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [
    uniqueIndex('print_submission_parts_submission_pos_uidx').on(
      table.submissionId,
      table.position,
    ),
    index('print_submission_parts_batch_group_idx').on(
      table.material,
      table.color,
      table.profile,
    ),
  ],
);

export const partSlices = sqliteTable(
  'part_slices',
  {
    id: text('id').primaryKey(),
    partId: text('part_id')
      .notNull()
      .references(() => printSubmissionParts.id, { onDelete: 'cascade' }),
    printerModelKey: text('printer_model_key').notNull(),
    status: text('status', { enum: ['pending', 'processing', 'completed', 'failed'] })
      .notNull()
      .default('pending'),
    claimToken: text('claim_token'),
    leaseUntil: text('lease_until'),
    attempts: integer('attempts').notNull().default(0),
    gcode: blob('gcode', { mode: 'buffer' }),
    gcodeSha256: text('gcode_sha256'),
    durationS: real('duration_s'),
    filamentMm: real('filament_mm'),
    footprintMinX: real('footprint_min_x'),
    footprintMinY: real('footprint_min_y'),
    footprintMaxX: real('footprint_max_x'),
    footprintMaxY: real('footprint_max_y'),
    layerCount: integer('layer_count'),
    error: text('error'),
    createdAt: text('created_at').notNull().default(utcNow),
    updatedAt: text('updated_at').notNull().default(utcNow),
  },
  (table) => [
    uniqueIndex('part_slices_part_printer_uidx').on(table.partId, table.printerModelKey),
    index('part_slices_claim_idx').on(table.status, table.leaseUntil),
  ],
);

export const printers = sqliteTable(
  'printers',
  {
    id: text('id').primaryKey(),
    name: text('name').notNull(),
    modelKey: text('model_key').notNull(),
    manufacturer: text('manufacturer').notNull(),
    bedXMm: real('bed_x_mm').notNull(),
    bedYMm: real('bed_y_mm').notNull(),
    bedZMm: real('bed_z_mm').notNull(),
    loadedMaterial: text('loaded_material'),
    loadedColor: text('loaded_color'),
    status: text('status', {
      enum: ['available', 'printing', 'offline', 'error', 'maintenance'],
    })
      .notNull()
      .default('available'),
    bedClear: integer('bed_clear', { mode: 'boolean' }).notNull().default(false),
    bedClearedBy: text('bed_cleared_by').references(() => users.id, { onDelete: 'set null' }),
    bedClearedAt: text('bed_cleared_at'),
    activeBatchId: text('active_batch_id'),
    nozzleTempC: real('nozzle_temp_c'),
    bedTempC: real('bed_temp_c'),
    progressPct: real('progress_pct'),
    lastTelemetryAt: text('last_telemetry_at'),
    cameraStreamUrl: text('camera_stream_url'),
    updatedAt: text('updated_at').notNull().default(utcNow),
  },
  (table) => [
    index('printers_model_key_idx').on(table.modelKey),
    index('printers_status_idx').on(table.status),
    index('printers_active_batch_idx').on(table.activeBatchId),
  ],
);

export const dispatchBatches = sqliteTable(
  'dispatch_batches',
  {
    id: text('id').primaryKey(),
    printerId: text('printer_id').references(() => printers.id, { onDelete: 'set null' }),
    printerModelKey: text('printer_model_key').notNull(),
    material: text('material').notNull(),
    color: text('color').notNull(),
    profile: text('profile', { enum: ['draft', 'standard', 'high_strength'] }).notNull(),
    state: text('state', {
      enum: ['ready', 'claimed', 'printing', 'completed', 'failed', 'canceled'],
    })
      .notNull()
      .default('ready'),
    initialPriority: real('initial_priority').notNull().default(0),
    durationS: real('duration_s'),
    mergedGcode: blob('merged_gcode', { mode: 'buffer' }),
    mergedGcodeSha256: text('merged_gcode_sha256'),
    submittedAt: text('submitted_at').notNull(),
    startedAt: text('started_at'),
    finishedAt: text('finished_at'),
    failureReason: text('failure_reason'),
    requeueCount: integer('requeue_count').notNull().default(0),
    createdAt: text('created_at').notNull().default(utcNow),
    updatedAt: text('updated_at').notNull().default(utcNow),
  },
  (table) => [
    index('dispatch_batches_state_model_idx').on(table.state, table.printerModelKey),
    index('dispatch_batches_printer_id_idx').on(table.printerId),
  ],
);

export const dispatchBatchItems = sqliteTable(
  'dispatch_batch_items',
  {
    batchId: text('batch_id')
      .notNull()
      .references(() => dispatchBatches.id, { onDelete: 'cascade' }),
    partId: text('part_id')
      .notNull()
      .references(() => printSubmissionParts.id, { onDelete: 'cascade' }),
    copyIndex: integer('copy_index').notNull().default(0),
    partSliceId: text('part_slice_id').references(() => partSlices.id, { onDelete: 'set null' }),
    placementXMm: real('placement_x_mm'),
    placementYMm: real('placement_y_mm'),
    rotated90: integer('rotated_90', { mode: 'boolean' }).notNull().default(false),
  },
  (table) => [primaryKey({ columns: [table.batchId, table.partId, table.copyIndex] })],
);

export const staffShifts = sqliteTable(
  'staff_shifts',
  {
    id: text('id').primaryKey(),
    staffUserId: text('staff_user_id').references(() => users.id, { onDelete: 'set null' }),
    staffName: text('staff_name'),
    startsAt: text('starts_at').notNull(),
    endsAt: text('ends_at').notNull(),
    notes: text('notes').notNull().default(''),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [index('staff_shifts_window_idx').on(table.startsAt, table.endsAt)],
);

export type User = typeof users.$inferSelect;
export type NewUser = typeof users.$inferInsert;
export type EmailVerificationCode = typeof emailVerificationCodes.$inferSelect;
export type NewEmailVerificationCode = typeof emailVerificationCodes.$inferInsert;
export type Session = typeof sessions.$inferSelect;
export type NewSession = typeof sessions.$inferInsert;
export type PrintSubmission = typeof printSubmissions.$inferSelect;
export type NewPrintSubmission = typeof printSubmissions.$inferInsert;
export type PrintSubmissionPart = typeof printSubmissionParts.$inferSelect;
export type NewPrintSubmissionPart = typeof printSubmissionParts.$inferInsert;
export type PartSlice = typeof partSlices.$inferSelect;
export type NewPartSlice = typeof partSlices.$inferInsert;
export type Printer = typeof printers.$inferSelect;
export type NewPrinter = typeof printers.$inferInsert;
export type DispatchBatch = typeof dispatchBatches.$inferSelect;
export type NewDispatchBatch = typeof dispatchBatches.$inferInsert;
export type DispatchBatchItem = typeof dispatchBatchItems.$inferSelect;
export type NewDispatchBatchItem = typeof dispatchBatchItems.$inferInsert;
export type StaffShift = typeof staffShifts.$inferSelect;
export type NewStaffShift = typeof staffShifts.$inferInsert;
