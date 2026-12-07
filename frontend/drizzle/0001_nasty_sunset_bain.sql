CREATE TABLE `audit_events` (
	`id` integer PRIMARY KEY AUTOINCREMENT NOT NULL,
	`member_id` text,
	`event_type` text NOT NULL,
	`entity_type` text NOT NULL,
	`entity_id` text NOT NULL,
	`details` text DEFAULT '{}' NOT NULL,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`member_id`) REFERENCES `members`(`id`) ON UPDATE no action ON DELETE set null
);
--> statement-breakpoint
CREATE INDEX `audit_events_entity_idx` ON `audit_events` (`entity_type`,`entity_id`);--> statement-breakpoint
CREATE TABLE `cubbies` (
	`code` text PRIMARY KEY NOT NULL,
	`active` integer DEFAULT true NOT NULL
);
--> statement-breakpoint
CREATE TABLE `edge_events` (
	`event_id` text PRIMARY KEY NOT NULL,
	`printer_id` text NOT NULL,
	`payload` text NOT NULL,
	`received_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`printer_id`) REFERENCES `printers`(`id`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE INDEX `edge_events_printer_idx` ON `edge_events` (`printer_id`,`received_at`);--> statement-breakpoint
CREATE TABLE `notification_outbox` (
	`id` text PRIMARY KEY NOT NULL,
	`part_id` text,
	`event_type` text NOT NULL,
	`payload` text DEFAULT '{}' NOT NULL,
	`sent_at` text,
	`attempts` integer DEFAULT 0 NOT NULL,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`part_id`) REFERENCES `print_submission_parts`(`id`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE INDEX `notification_outbox_part_idx` ON `notification_outbox` (`part_id`);--> statement-breakpoint
CREATE TABLE `operator_actions` (
	`idempotency_key` text PRIMARY KEY NOT NULL,
	`member_id` text NOT NULL,
	`action_type` text NOT NULL,
	`entity_id` text NOT NULL,
	`response` text NOT NULL,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`member_id`) REFERENCES `members`(`id`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE TABLE `printer_commands` (
	`id` text PRIMARY KEY NOT NULL,
	`printer_id` text NOT NULL,
	`batch_id` text,
	`command_type` text NOT NULL,
	`status` text DEFAULT 'pending' NOT NULL,
	`idempotency_key` text NOT NULL,
	`payload` text DEFAULT '{}' NOT NULL,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	`acknowledged_at` text,
	FOREIGN KEY (`printer_id`) REFERENCES `printers`(`id`) ON UPDATE no action ON DELETE cascade,
	FOREIGN KEY (`batch_id`) REFERENCES `dispatch_batches`(`id`) ON UPDATE no action ON DELETE set null
);
--> statement-breakpoint
CREATE UNIQUE INDEX `printer_commands_idempotency_key_unique` ON `printer_commands` (`idempotency_key`);--> statement-breakpoint
CREATE INDEX `printer_commands_printer_status_idx` ON `printer_commands` (`printer_id`,`status`);--> statement-breakpoint
ALTER TABLE `dispatch_batch_items` ADD `width_mm` real DEFAULT 0 NOT NULL;--> statement-breakpoint
ALTER TABLE `dispatch_batch_items` ADD `height_mm` real DEFAULT 0 NOT NULL;--> statement-breakpoint
ALTER TABLE `dispatch_batch_items` ADD `outcome` text;--> statement-breakpoint
ALTER TABLE `dispatch_batch_items` ADD `failure_note` text;--> statement-breakpoint
ALTER TABLE `dispatch_batch_items` ADD `cubby_code` text;--> statement-breakpoint
ALTER TABLE `dispatch_batch_items` ADD `removed_at` text;--> statement-breakpoint
ALTER TABLE `dispatch_batches` ADD `title` text DEFAULT '' NOT NULL;--> statement-breakpoint
ALTER TABLE `dispatch_batches` ADD `cleared_at` text;--> statement-breakpoint
ALTER TABLE `dispatch_batches` ADD `cleared_by` text REFERENCES members(id);--> statement-breakpoint
ALTER TABLE `dispatch_batches` ADD `version` integer DEFAULT 1 NOT NULL;--> statement-breakpoint
ALTER TABLE `member_identities` ADD `password_hash` text;--> statement-breakpoint
ALTER TABLE `member_identities` ADD `role` text;--> statement-breakpoint
ALTER TABLE `member_identities` ADD `organizer` integer DEFAULT false NOT NULL;--> statement-breakpoint
ALTER TABLE `member_identities` ADD `active` integer DEFAULT true NOT NULL;--> statement-breakpoint
ALTER TABLE `member_sessions` ADD `csrf_hash` text;--> statement-breakpoint
ALTER TABLE `print_submission_parts` ADD `lifecycle_status` text DEFAULT 'submitted' NOT NULL;--> statement-breakpoint
ALTER TABLE `print_submission_parts` ADD `current_cubby_code` text;--> statement-breakpoint
ALTER TABLE `print_submission_parts` ADD `retry_count` integer DEFAULT 0 NOT NULL;--> statement-breakpoint
ALTER TABLE `print_submission_parts` ADD `version` integer DEFAULT 1 NOT NULL;--> statement-breakpoint
ALTER TABLE `print_submission_parts` ADD `updated_at` text;--> statement-breakpoint
ALTER TABLE `printers` ADD `held` integer DEFAULT false NOT NULL;--> statement-breakpoint
ALTER TABLE `printers` ADD `relay_connected` integer DEFAULT false NOT NULL;--> statement-breakpoint
ALTER TABLE `printers` ADD `telemetry` text DEFAULT '{}' NOT NULL;--> statement-breakpoint
ALTER TABLE `printers` ADD `version` integer DEFAULT 1 NOT NULL;