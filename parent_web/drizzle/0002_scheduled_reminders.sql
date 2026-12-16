ALTER TABLE `push_events` ADD `eta_json` text;--> statement-breakpoint
ALTER TABLE `push_subscriptions` ADD `morning_scheduled_reminder` integer DEFAULT 0 NOT NULL;--> statement-breakpoint
ALTER TABLE `push_subscriptions` ADD `afternoon_scheduled_reminder` integer DEFAULT 0 NOT NULL;