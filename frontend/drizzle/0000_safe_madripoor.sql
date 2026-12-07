CREATE TABLE `dispatch_batch_items` (
	`batch_id` text NOT NULL,
	`part_id` text NOT NULL,
	`copy_index` integer DEFAULT 0 NOT NULL,
	`part_slice_id` text,
	`placement_x_mm` real,
	`placement_y_mm` real,
	`rotated_90` integer DEFAULT false NOT NULL,
	PRIMARY KEY(`batch_id`, `part_id`, `copy_index`),
	FOREIGN KEY (`batch_id`) REFERENCES `dispatch_batches`(`id`) ON UPDATE no action ON DELETE cascade,
	FOREIGN KEY (`part_id`) REFERENCES `print_submission_parts`(`id`) ON UPDATE no action ON DELETE cascade,
	FOREIGN KEY (`part_slice_id`) REFERENCES `part_slices`(`id`) ON UPDATE no action ON DELETE set null
);
--> statement-breakpoint
CREATE TABLE `dispatch_batches` (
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
	FOREIGN KEY (`printer_id`) REFERENCES `printers`(`id`) ON UPDATE no action ON DELETE set null
);
--> statement-breakpoint
CREATE INDEX `dispatch_batches_state_model_idx` ON `dispatch_batches` (`state`,`printer_model_key`);--> statement-breakpoint
CREATE INDEX `dispatch_batches_printer_id_idx` ON `dispatch_batches` (`printer_id`);--> statement-breakpoint
CREATE TABLE `email_verification_codes` (
	`id` text PRIMARY KEY NOT NULL,
	`email` text NOT NULL,
	`code_hash` text NOT NULL,
	`expires_at` text NOT NULL,
	`consumed_at` text,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL
);
--> statement-breakpoint
CREATE INDEX `email_verification_codes_email_expires_idx` ON `email_verification_codes` (`email`,`expires_at`);--> statement-breakpoint
CREATE TABLE `part_slices` (
	`id` text PRIMARY KEY NOT NULL,
	`part_id` text NOT NULL,
	`printer_model_key` text NOT NULL,
	`status` text DEFAULT 'pending' NOT NULL,
	`claim_token` text,
	`lease_until` text,
	`attempts` integer DEFAULT 0 NOT NULL,
	`gcode` blob,
	`gcode_sha256` text,
	`duration_s` real,
	`filament_mm` real,
	`footprint_min_x` real,
	`footprint_min_y` real,
	`footprint_max_x` real,
	`footprint_max_y` real,
	`layer_count` integer,
	`error` text,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	`updated_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`part_id`) REFERENCES `print_submission_parts`(`id`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE UNIQUE INDEX `part_slices_part_printer_uidx` ON `part_slices` (`part_id`,`printer_model_key`);--> statement-breakpoint
CREATE INDEX `part_slices_claim_idx` ON `part_slices` (`status`,`lease_until`);--> statement-breakpoint
CREATE TABLE `print_submission_parts` (
	`id` text PRIMARY KEY NOT NULL,
	`submission_id` text NOT NULL,
	`position` integer NOT NULL,
	`filename` text NOT NULL,
	`file_size_bytes` integer NOT NULL,
	`file_sha256` text NOT NULL,
	`model` blob NOT NULL,
	`profile` text NOT NULL,
	`material` text NOT NULL,
	`color` text NOT NULL,
	`supports` text NOT NULL,
	`support_angle` integer,
	`units` text NOT NULL,
	`scale_percent` real NOT NULL,
	`copies` integer DEFAULT 1 NOT NULL,
	`mirror` integer DEFAULT false NOT NULL,
	`rotation` text NOT NULL,
	`bbox_x_mm` real,
	`bbox_y_mm` real,
	`bbox_z_mm` real,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`submission_id`) REFERENCES `print_submissions`(`id`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE UNIQUE INDEX `print_submission_parts_submission_pos_uidx` ON `print_submission_parts` (`submission_id`,`position`);--> statement-breakpoint
CREATE INDEX `print_submission_parts_batch_group_idx` ON `print_submission_parts` (`material`,`color`,`profile`);--> statement-breakpoint
CREATE TABLE `print_submissions` (
	`id` text PRIMARY KEY NOT NULL,
	`user_id` text,
	`title` text NOT NULL,
	`email` text NOT NULL,
	`notes` text DEFAULT '' NOT NULL,
	`request_hash` text NOT NULL,
	`status` text DEFAULT 'submitted' NOT NULL,
	`priority` real DEFAULT 0 NOT NULL,
	`cubby` text,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	`updated_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON UPDATE no action ON DELETE set null
);
--> statement-breakpoint
CREATE INDEX `print_submissions_user_id_idx` ON `print_submissions` (`user_id`);--> statement-breakpoint
CREATE INDEX `print_submissions_email_idx` ON `print_submissions` (`email`);--> statement-breakpoint
CREATE INDEX `print_submissions_status_idx` ON `print_submissions` (`status`);--> statement-breakpoint
CREATE INDEX `print_submissions_created_at_idx` ON `print_submissions` (`created_at`);--> statement-breakpoint
CREATE TABLE `printers` (
	`id` text PRIMARY KEY NOT NULL,
	`name` text NOT NULL,
	`model_key` text NOT NULL,
	`manufacturer` text NOT NULL,
	`bed_x_mm` real NOT NULL,
	`bed_y_mm` real NOT NULL,
	`bed_z_mm` real NOT NULL,
	`loaded_material` text,
	`loaded_color` text,
	`status` text DEFAULT 'available' NOT NULL,
	`bed_clear` integer DEFAULT false NOT NULL,
	`bed_cleared_by` text,
	`bed_cleared_at` text,
	`active_batch_id` text,
	`nozzle_temp_c` real,
	`bed_temp_c` real,
	`progress_pct` real,
	`last_telemetry_at` text,
	`camera_stream_url` text,
	`updated_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`bed_cleared_by`) REFERENCES `users`(`id`) ON UPDATE no action ON DELETE set null
);
--> statement-breakpoint
CREATE INDEX `printers_model_key_idx` ON `printers` (`model_key`);--> statement-breakpoint
CREATE INDEX `printers_status_idx` ON `printers` (`status`);--> statement-breakpoint
CREATE INDEX `printers_active_batch_idx` ON `printers` (`active_batch_id`);--> statement-breakpoint
CREATE TABLE `sessions` (
	`id` text PRIMARY KEY NOT NULL,
	`user_id` text NOT NULL,
	`auth_method` text NOT NULL,
	`token_hash` text NOT NULL,
	`expires_at` text NOT NULL,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE UNIQUE INDEX `sessions_token_hash_unique` ON `sessions` (`token_hash`);--> statement-breakpoint
CREATE INDEX `sessions_user_id_idx` ON `sessions` (`user_id`);--> statement-breakpoint
CREATE TABLE `staff_shifts` (
	`id` text PRIMARY KEY NOT NULL,
	`staff_user_id` text,
	`staff_name` text,
	`starts_at` text NOT NULL,
	`ends_at` text NOT NULL,
	`notes` text DEFAULT '' NOT NULL,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`staff_user_id`) REFERENCES `users`(`id`) ON UPDATE no action ON DELETE set null
);
--> statement-breakpoint
CREATE INDEX `staff_shifts_window_idx` ON `staff_shifts` (`starts_at`,`ends_at`);--> statement-breakpoint
CREATE TABLE `users` (
	`id` text PRIMARY KEY NOT NULL,
	`email` text,
	`ph_id_uuid` text,
	`display_name` text,
	`role` text DEFAULT 'student' NOT NULL,
	`email_verified_at` text,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	`updated_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL
);
--> statement-breakpoint
CREATE UNIQUE INDEX `users_email_unique` ON `users` (`email`);--> statement-breakpoint
CREATE UNIQUE INDEX `users_ph_id_uuid_unique` ON `users` (`ph_id_uuid`);