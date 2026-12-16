CREATE TABLE `push_deliveries` (
	`event_id` text NOT NULL,
	`endpoint_hash` text NOT NULL,
	`state` integer DEFAULT 0 NOT NULL,
	`attempts` integer DEFAULT 0 NOT NULL,
	`next_attempt_at` integer DEFAULT 0 NOT NULL,
	`lease_until` integer DEFAULT 0 NOT NULL,
	PRIMARY KEY(`event_id`, `endpoint_hash`),
	FOREIGN KEY (`event_id`) REFERENCES `push_events`(`id`) ON UPDATE no action ON DELETE cascade,
	FOREIGN KEY (`endpoint_hash`) REFERENCES `push_subscriptions`(`endpoint_hash`) ON UPDATE no action ON DELETE cascade
);
--> statement-breakpoint
CREATE INDEX `idx_push_deliveries_pending` ON `push_deliveries` (`state`,`next_attempt_at`,`lease_until`);--> statement-breakpoint
CREATE TABLE `push_events` (
	`id` text PRIMARY KEY NOT NULL,
	`kind` text NOT NULL,
	`observed_at` integer NOT NULL,
	`expires_at` integer NOT NULL
);
--> statement-breakpoint
CREATE INDEX `idx_push_events_expiry` ON `push_events` (`expires_at`);--> statement-breakpoint
CREATE TABLE `push_keys` (
	`id` integer PRIMARY KEY NOT NULL,
	`public_key` text NOT NULL,
	`private_key` text NOT NULL,
	`created_at` integer NOT NULL
);
--> statement-breakpoint
CREATE TABLE `push_subscriptions` (
	`endpoint_hash` text PRIMARY KEY NOT NULL,
	`endpoint` text NOT NULL,
	`p256dh` text NOT NULL,
	`auth` text NOT NULL,
	`generation` text NOT NULL,
	`subscribed_at` integer NOT NULL,
	`updated_at` integer NOT NULL,
	`expires_at` integer,
	`afternoon_school_departure` integer DEFAULT 0 NOT NULL,
	`morning_previous_stop_arrival` integer DEFAULT 0 NOT NULL,
	`morning_previous_stop_departure` integer DEFAULT 0 NOT NULL,
	`last_test_at` integer DEFAULT 0 NOT NULL
);
