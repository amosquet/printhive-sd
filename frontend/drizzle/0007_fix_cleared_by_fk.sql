PRAGMA defer_foreign_keys = ON;--> statement-breakpoint
PRAGMA foreign_keys = OFF;--> statement-breakpoint
CREATE TABLE `__new_dispatch_batches` (
	`id` text PRIMARY KEY NOT NULL,
	`printer_id` text,
	`printer_model_key` text NOT NULL,
	`material` text NOT NULL,
	`color` text NOT NULL,
	`profile` text NOT NULL,
	`state` text DEFAULT 'ready' NOT NULL,
	`initial_priority` real DEFAULT 0 NOT NULL,
	`duration_s` real,
	`merged_gcode` blob,
	`merged_gcode_sha256` text,
	`submitted_at` text NOT NULL,
	`started_at` text,
	`finished_at` text,
	`failure_reason` text,
	`requeue_count` integer DEFAULT 0 NOT NULL,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	`updated_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	`title` text DEFAULT '' NOT NULL,
	`cleared_at` text,
	`cleared_by` text,
	`version` integer DEFAULT 1 NOT NULL,
	FOREIGN KEY (`printer_id`) REFERENCES `printers`(`id`) ON UPDATE no action ON DELETE set null,
	FOREIGN KEY (`cleared_by`) REFERENCES `members`(`id`) ON UPDATE no action ON DELETE set null
);--> statement-breakpoint
INSERT INTO `__new_dispatch_batches` (`id`, `printer_id`, `printer_model_key`, `material`, `color`, `profile`, `state`, `initial_priority`, `duration_s`, `merged_gcode`, `merged_gcode_sha256`, `submitted_at`, `started_at`, `finished_at`, `failure_reason`, `requeue_count`, `created_at`, `updated_at`, `title`, `cleared_at`, `cleared_by`, `version`) SELECT `id`, `printer_id`, `printer_model_key`, `material`, `color`, `profile`, `state`, `initial_priority`, `duration_s`, `merged_gcode`, `merged_gcode_sha256`, `submitted_at`, `started_at`, `finished_at`, `failure_reason`, `requeue_count`, `created_at`, `updated_at`, `title`, `cleared_at`, `cleared_by`, `version` FROM `dispatch_batches`;--> statement-breakpoint
DROP TABLE `dispatch_batches`;--> statement-breakpoint
ALTER TABLE `__new_dispatch_batches` RENAME TO `dispatch_batches`;--> statement-breakpoint
CREATE INDEX `dispatch_batches_state_model_idx` ON `dispatch_batches` (`state`,`printer_model_key`);--> statement-breakpoint
CREATE INDEX `dispatch_batches_printer_id_idx` ON `dispatch_batches` (`printer_id`);--> statement-breakpoint
PRAGMA foreign_keys = ON;
