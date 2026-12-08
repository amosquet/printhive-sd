CREATE TABLE `printer_connections` (
	`printer_id` text PRIMARY KEY NOT NULL,
	`provider` text NOT NULL,
	`transport` text DEFAULT 'direct' NOT NULL,
	`config` text DEFAULT '{}' NOT NULL,
	`credentials` text DEFAULT '{}' NOT NULL,
	`enabled` integer DEFAULT true NOT NULL,
	`updated_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`printer_id`) REFERENCES `printers`(`id`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE INDEX `printer_connections_provider_idx` ON `printer_connections` (`provider`);