import { sql } from 'drizzle-orm';
import {
  blob,
  foreignKey,
  index,
  integer,
  primaryKey,
  real,
  sqliteTable,
  text,
  uniqueIndex,
} from 'drizzle-orm/sqlite-core';

const utcNow = sql`(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))`;

export const members = sqliteTable('members', {
  id: text('id').primaryKey(),
  contactEmail: text('contact_email'),
  createdAt: text('created_at').notNull().default(utcNow),
  updatedAt: text('updated_at').notNull().default(utcNow),
});

export const memberIdentities = sqliteTable(
  'member_identities',
  {
    provider: text('provider', { enum: ['hive', 'purduehackers'] }).notNull(),
    subject: text('subject').notNull(),
    memberId: text('member_id')
      .notNull()
      .references(() => members.id, { onDelete: 'cascade' }),
    displayName: text('display_name'),
    verifiedEmail: text('verified_email'),
    passwordHash: text('password_hash'),
    role: text('role', { enum: ['operator', 'admin'] }),
    organizer: integer('organizer', { mode: 'boolean' }).notNull().default(false),
    active: integer('active', { mode: 'boolean' }).notNull().default(true),
  },
  (table) => [
    primaryKey({ columns: [table.provider, table.subject] }),
    index('member_identities_member_idx').on(table.memberId),
  ],
);

export const memberEmails = sqliteTable(
  'member_emails',
  {
    email: text('email').primaryKey(),
    memberId: text('member_id')
      .notNull()
      .references(() => members.id, { onDelete: 'cascade' }),
  },
  (table) => [index('member_emails_member_idx').on(table.memberId)],
);

export const hiveWhitelist = sqliteTable('hive_whitelist', {
  email: text('email').primaryKey(),
  addedAt: text('added_at').notNull().default(utcNow),
});

export const memberLinks = sqliteTable(
  'member_links',
  {
    tokenHash: text('token_hash').primaryKey(),
    email: text('email').notNull(),
    memberId: text('member_id').references(() => members.id, { onDelete: 'cascade' }),
    expiresAt: text('expires_at').notNull(),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [index('member_links_expiry_idx').on(table.expiresAt)],
);

export const memberSessions = sqliteTable(
  'member_sessions',
  {
    tokenHash: text('token_hash').primaryKey(),
    provider: text('provider', { enum: ['hive', 'purduehackers'] }).notNull(),
    subject: text('subject').notNull(),
    organizer: integer('organizer', { mode: 'boolean' }).notNull().default(false),
    csrfHash: text('csrf_hash'),
    expiresAt: text('expires_at').notNull(),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [
    foreignKey({
      columns: [table.provider, table.subject],
      foreignColumns: [memberIdentities.provider, memberIdentities.subject],
      name: 'member_sessions_identity_fk',
    }).onDelete('cascade'),
    index('member_sessions_expiry_idx').on(table.expiresAt),
    index('member_sessions_identity_idx').on(table.provider, table.subject),
  ],
);

export const printSubmissions = sqliteTable(
  'print_submissions',
  {
    id: text('id').primaryKey(),
    memberId: text('member_id').references(() => members.id, { onDelete: 'set null' }),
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
    approvalStatus: text('approval_status', {
      enum: ['pending', 'approved', 'rejected'],
    })
      .notNull()
      .default('pending'),
    reviewedBy: text('reviewed_by'),
    reviewedAt: text('reviewed_at'),
    rejectionMessage: text('rejection_message'),
    operatorNote: text('operator_note'),
    createdAt: text('created_at').notNull().default(utcNow),
    updatedAt: text('updated_at').notNull().default(utcNow),
  },
  (table) => [
    index('print_submissions_member_id_idx').on(table.memberId, table.createdAt),
    index('print_submissions_email_idx').on(table.email),
    index('print_submissions_status_idx').on(table.status),
    index('print_submissions_approval_status_idx').on(table.approvalStatus, table.createdAt),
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
    infillPercent: integer('infill_percent'),
    units: text('units', { enum: ['mm', 'm', 'in'] }).notNull(),
    scalePercent: real('scale_percent').notNull(),
    copies: integer('copies').notNull().default(1),
    mirror: integer('mirror', { mode: 'boolean' }).notNull().default(false),
    rotation: text('rotation', { mode: 'json' }).$type<number[]>().notNull(),
    bboxXMm: real('bbox_x_mm'),
    bboxYMm: real('bbox_y_mm'),
    bboxZMm: real('bbox_z_mm'),
    lifecycleStatus: text('lifecycle_status', {
      enum: [
        'submitted',
        'slicing',
        'queued',
        'printing',
        'awaiting_clearance',
        'ready_for_pickup',
        'picked_up',
        'requeued',
        'needs_student_action',
        'failed',
        'canceled',
      ],
    })
      .notNull()
      .default('submitted'),
    currentCubbyCode: text('current_cubby_code'),
    retryCount: integer('retry_count').notNull().default(0),
    version: integer('version').notNull().default(1),
    createdAt: text('created_at').notNull().default(utcNow),
    updatedAt: text('updated_at'),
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
      enum: [
        'offline',
        'available',
        'dispatch_pending',
        'printing',
        'finished_needs_clearing',
        'error',
        'maintenance',
        'held',
      ],
    })
      .notNull()
      .default('available'),
    held: integer('held', { mode: 'boolean' }).notNull().default(false),
    bedClear: integer('bed_clear', { mode: 'boolean' }).notNull().default(false),
    bedClearedBy: text('bed_cleared_by').references(() => members.id, { onDelete: 'set null' }),
    bedClearedAt: text('bed_cleared_at'),
    activeBatchId: text('active_batch_id'),
    relayConnected: integer('relay_connected', { mode: 'boolean' }).notNull().default(false),
    telemetry: text('telemetry', { mode: 'json' })
      .$type<Record<string, unknown>>()
      .notNull()
      .default(sql`'{}'`),
    nozzleTempC: real('nozzle_temp_c'),
    bedTempC: real('bed_temp_c'),
    progressPct: real('progress_pct'),
    lastTelemetryAt: text('last_telemetry_at'),
    cameraStreamUrl: text('camera_stream_url'),
    version: integer('version').notNull().default(1),
    updatedAt: text('updated_at').notNull().default(utcNow),
  },
  (table) => [
    index('printers_model_key_idx').on(table.modelKey),
    index('printers_status_idx').on(table.status),
    index('printers_active_batch_idx').on(table.activeBatchId),
  ],
);

export const printerConnections = sqliteTable(
  'printer_connections',
  {
    printerId: text('printer_id')
      .primaryKey()
      .references(() => printers.id, { onDelete: 'cascade' }),
    provider: text('provider', {
      enum: ['prusa_link', 'prusa_connect', 'klipper', 'bambu'],
    }).notNull(),
    transport: text('transport', {
      enum: ['direct', 'edge_tunnel'],
    })
      .notNull()
      .default('direct'),
    config: text('config', { mode: 'json' })
      .$type<Record<string, unknown>>()
      .notNull()
      .default(sql`'{}'`),
    credentials: text('credentials', { mode: 'json' })
      .$type<Record<string, unknown>>()
      .notNull()
      .default(sql`'{}'`),
    enabled: integer('enabled', { mode: 'boolean' }).notNull().default(true),
    updatedAt: text('updated_at').notNull().default(utcNow),
  },
  (table) => [index('printer_connections_provider_idx').on(table.provider)],
);

export const dispatchBatches = sqliteTable(
  'dispatch_batches',
  {
    id: text('id').primaryKey(),
    printerId: text('printer_id').references(() => printers.id, { onDelete: 'set null' }),
    printerModelKey: text('printer_model_key').notNull(),
    title: text('title').notNull().default(''),
    material: text('material').notNull(),
    color: text('color').notNull(),
    profile: text('profile', { enum: ['draft', 'standard', 'high_strength'] }).notNull(),
    state: text('state', {
      enum: [
        'ready',
        'claimed',
        'dispatch_pending',
        'printing',
        'awaiting_clearance',
        'cleared',
        'completed',
        'failed',
        'canceled',
      ],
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
    clearedAt: text('cleared_at'),
    clearedBy: text('cleared_by').references(() => members.id, { onDelete: 'set null' }),
    failureReason: text('failure_reason'),
    requeueCount: integer('requeue_count').notNull().default(0),
    version: integer('version').notNull().default(1),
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
    widthMm: real('width_mm').notNull().default(0),
    heightMm: real('height_mm').notNull().default(0),
    rotated90: integer('rotated_90', { mode: 'boolean' }).notNull().default(false),
    outcome: text('outcome', {
      enum: ['success', 'bed_adhesion', 'filament', 'model', 'other'],
    }),
    failureNote: text('failure_note'),
    cubbyCode: text('cubby_code'),
    removedAt: text('removed_at'),
  },
  (table) => [primaryKey({ columns: [table.batchId, table.partId, table.copyIndex] })],
);

export const staffShifts = sqliteTable(
  'staff_shifts',
  {
    id: text('id').primaryKey(),
    staffMemberId: text('staff_member_id').references(() => members.id, { onDelete: 'set null' }),
    staffName: text('staff_name'),
    startsAt: text('starts_at').notNull(),
    endsAt: text('ends_at').notNull(),
    notes: text('notes').notNull().default(''),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [index('staff_shifts_window_idx').on(table.startsAt, table.endsAt)],
);

export const cubbies = sqliteTable('cubbies', {
  code: text('code').primaryKey(),
  active: integer('active', { mode: 'boolean' }).notNull().default(true),
});

export const printerCommands = sqliteTable(
  'printer_commands',
  {
    id: text('id').primaryKey(),
    printerId: text('printer_id')
      .notNull()
      .references(() => printers.id, { onDelete: 'cascade' }),
    batchId: text('batch_id').references(() => dispatchBatches.id, { onDelete: 'set null' }),
    commandType: text('command_type', {
      enum: ['dispatch', 'hold', 'offline', 'resume', 'start', 'start_next', 'cancel', 'pause'],
    }).notNull(),
    status: text('status', { enum: ['pending', 'sending', 'acknowledged', 'failed'] })
      .notNull()
      .default('pending'),
    idempotencyKey: text('idempotency_key').notNull().unique(),
    payload: text('payload', { mode: 'json' })
      .$type<Record<string, unknown>>()
      .notNull()
      .default(sql`'{}'`),
    createdAt: text('created_at').notNull().default(utcNow),
    acknowledgedAt: text('acknowledged_at'),
  },
  (table) => [index('printer_commands_printer_status_idx').on(table.printerId, table.status)],
);

export const edgeEvents = sqliteTable(
  'edge_events',
  {
    eventId: text('event_id').primaryKey(),
    printerId: text('printer_id')
      .notNull()
      .references(() => printers.id, { onDelete: 'cascade' }),
    payload: text('payload', { mode: 'json' }).$type<Record<string, unknown>>().notNull(),
    receivedAt: text('received_at').notNull().default(utcNow),
  },
  (table) => [index('edge_events_printer_idx').on(table.printerId, table.receivedAt)],
);

export const operatorActions = sqliteTable('operator_actions', {
  idempotencyKey: text('idempotency_key').primaryKey(),
  memberId: text('member_id')
    .notNull()
    .references(() => members.id, { onDelete: 'cascade' }),
  actionType: text('action_type').notNull(),
  entityId: text('entity_id').notNull(),
  response: text('response', { mode: 'json' }).$type<Record<string, unknown>>().notNull(),
  createdAt: text('created_at').notNull().default(utcNow),
});

export const notificationOutbox = sqliteTable(
  'notification_outbox',
  {
    id: text('id').primaryKey(),
    partId: text('part_id').references(() => printSubmissionParts.id, { onDelete: 'cascade' }),
    eventType: text('event_type').notNull(),
    payload: text('payload', { mode: 'json' })
      .$type<Record<string, unknown>>()
      .notNull()
      .default(sql`'{}'`),
    sentAt: text('sent_at'),
    attempts: integer('attempts').notNull().default(0),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [index('notification_outbox_part_idx').on(table.partId)],
);

export const auditEvents = sqliteTable(
  'audit_events',
  {
    id: integer('id').primaryKey({ autoIncrement: true }),
    memberId: text('member_id').references(() => members.id, { onDelete: 'set null' }),
    eventType: text('event_type').notNull(),
    entityType: text('entity_type').notNull(),
    entityId: text('entity_id').notNull(),
    details: text('details', { mode: 'json' })
      .$type<Record<string, unknown>>()
      .notNull()
      .default(sql`'{}'`),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [index('audit_events_entity_idx').on(table.entityType, table.entityId)],
);

export interface FilamentProfile {
  preset: string;
  bed_type: 'Hot Plate' | 'Cool Plate' | 'Textured PEI Plate' | 'Engineering Plate';
  nozzle_temp_c: number;
  nozzle_temp_initial_c: number;
  bed_temp_c: number;
  bed_temp_initial_c: number;
  fan_min_speed: number;
  fan_max_speed: number;
  max_volumetric_speed: number;
  flow_ratio: number;
}

export const materials = sqliteTable(
  'materials',
  {
    id: integer('id').primaryKey({ autoIncrement: true }),
    name: text('name').notNull().unique(),
    isDefault: integer('is_default', { mode: 'boolean' }).notNull().default(false),
    filamentProfile: text('filament_profile', { mode: 'json' }).$type<FilamentProfile | null>(),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [uniqueIndex('materials_single_default_idx').on(table.isDefault).where(sql`${table.isDefault} = 1`)],
);

export const materialColors = sqliteTable(
  'material_colors',
  {
    id: integer('id').primaryKey({ autoIncrement: true }),
    materialId: integer('material_id')
      .notNull()
      .references(() => materials.id, { onDelete: 'cascade' }),
    name: text('name').notNull(),
    code: text('code').notNull().default(''),
    isDefault: integer('is_default', { mode: 'boolean' }).notNull().default(false),
    createdAt: text('created_at').notNull().default(utcNow),
  },
  (table) => [
    uniqueIndex('material_colors_material_name_idx').on(table.materialId, table.name),
    index('material_colors_material_idx').on(table.materialId),
    uniqueIndex('material_colors_single_default_idx')
      .on(table.materialId, table.isDefault)
      .where(sql`${table.isDefault} = 1`),
  ],
);

export type Member = typeof members.$inferSelect;
export type NewMember = typeof members.$inferInsert;
export type MemberIdentity = typeof memberIdentities.$inferSelect;
export type NewMemberIdentity = typeof memberIdentities.$inferInsert;
export type MemberEmail = typeof memberEmails.$inferSelect;
export type NewMemberEmail = typeof memberEmails.$inferInsert;
export type HiveWhitelistEntry = typeof hiveWhitelist.$inferSelect;
export type NewHiveWhitelistEntry = typeof hiveWhitelist.$inferInsert;
export type MemberLink = typeof memberLinks.$inferSelect;
export type NewMemberLink = typeof memberLinks.$inferInsert;
export type MemberSession = typeof memberSessions.$inferSelect;
export type NewMemberSession = typeof memberSessions.$inferInsert;
export type PrintSubmission = typeof printSubmissions.$inferSelect;
export type NewPrintSubmission = typeof printSubmissions.$inferInsert;
export type PrintSubmissionPart = typeof printSubmissionParts.$inferSelect;
export type NewPrintSubmissionPart = typeof printSubmissionParts.$inferInsert;
export type PartSlice = typeof partSlices.$inferSelect;
export type NewPartSlice = typeof partSlices.$inferInsert;
export type Printer = typeof printers.$inferSelect;
export type NewPrinter = typeof printers.$inferInsert;
export type PrinterConnection = typeof printerConnections.$inferSelect;
export type NewPrinterConnection = typeof printerConnections.$inferInsert;
export type DispatchBatch = typeof dispatchBatches.$inferSelect;
export type NewDispatchBatch = typeof dispatchBatches.$inferInsert;
export type DispatchBatchItem = typeof dispatchBatchItems.$inferSelect;
export type NewDispatchBatchItem = typeof dispatchBatchItems.$inferInsert;
export type StaffShift = typeof staffShifts.$inferSelect;
export type NewStaffShift = typeof staffShifts.$inferInsert;
export type Cubby = typeof cubbies.$inferSelect;
export type NewCubby = typeof cubbies.$inferInsert;
export type PrinterCommand = typeof printerCommands.$inferSelect;
export type NewPrinterCommand = typeof printerCommands.$inferInsert;
export type EdgeEvent = typeof edgeEvents.$inferSelect;
export type NewEdgeEvent = typeof edgeEvents.$inferInsert;
export type OperatorAction = typeof operatorActions.$inferSelect;
export type NewOperatorAction = typeof operatorActions.$inferInsert;
export type NotificationOutboxEntry = typeof notificationOutbox.$inferSelect;
export type NewNotificationOutboxEntry = typeof notificationOutbox.$inferInsert;
export type AuditEvent = typeof auditEvents.$inferSelect;
export type NewAuditEvent = typeof auditEvents.$inferInsert;
export type MaterialRow = typeof materials.$inferSelect;
export type NewMaterialRow = typeof materials.$inferInsert;
export type MaterialColorRow = typeof materialColors.$inferSelect;
export type NewMaterialColorRow = typeof materialColors.$inferInsert;
