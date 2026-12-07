CREATE TABLE `material_colors` (
	`id` integer PRIMARY KEY AUTOINCREMENT NOT NULL,
	`material_id` integer NOT NULL,
	`name` text NOT NULL,
	`code` text DEFAULT '' NOT NULL,
	`is_default` integer DEFAULT false NOT NULL,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	FOREIGN KEY (`material_id`) REFERENCES `materials`(`id`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE UNIQUE INDEX `material_colors_material_name_idx` ON `material_colors` (`material_id`,`name`);--> statement-breakpoint
CREATE INDEX `material_colors_material_idx` ON `material_colors` (`material_id`);--> statement-breakpoint
CREATE UNIQUE INDEX `material_colors_single_default_idx` ON `material_colors` (`material_id`,`is_default`) WHERE "material_colors"."is_default" = 1;--> statement-breakpoint
CREATE TABLE `materials` (
	`id` integer PRIMARY KEY AUTOINCREMENT NOT NULL,
	`name` text NOT NULL,
	`is_default` integer DEFAULT false NOT NULL,
	`created_at` text DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL
);
--> statement-breakpoint
CREATE UNIQUE INDEX `materials_name_unique` ON `materials` (`name`);--> statement-breakpoint
CREATE UNIQUE INDEX `materials_single_default_idx` ON `materials` (`is_default`) WHERE "materials"."is_default" = 1;