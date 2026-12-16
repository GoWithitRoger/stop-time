CREATE TABLE `viewer_access` (
	`id` integer PRIMARY KEY NOT NULL,
	`code_hash` text,
	`reset_token_hash` text,
	`reset_expires_at` integer,
	`updated_at` integer NOT NULL
);
