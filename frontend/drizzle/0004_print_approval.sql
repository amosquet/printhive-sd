ALTER TABLE `print_submissions` ADD `approval_status` text DEFAULT 'pending' NOT NULL;--> statement-breakpoint
ALTER TABLE `print_submissions` ADD `reviewed_by` text;--> statement-breakpoint
ALTER TABLE `print_submissions` ADD `reviewed_at` text;--> statement-breakpoint
ALTER TABLE `print_submissions` ADD `rejection_message` text;--> statement-breakpoint
ALTER TABLE `print_submissions` ADD `operator_note` text;--> statement-breakpoint
CREATE INDEX `print_submissions_approval_status_idx` ON `print_submissions` (`approval_status`,`created_at`);