CREATE TABLE `printer_connections` (
	`printer_id` text PRIMARY KEY NOT NULL,
	`mode` text NOT NULL,
	`base_url` text,
	`auth_type` text,
	`api_key` text,
	`username` text,
	`password` text,
	`connect_printer_id` text,
	`connect_client_id` text,
	`connect_client_secret` text,
	`connect_token_url` text,
	`updated_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`printer_id`) REFERENCES `printers`(`id`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE INDEX `printer_connections_mode_idx` ON `printer_connections` (`mode`);
