CREATE TABLE `setup_enrollment` (
	`id` integer PRIMARY KEY NOT NULL,
	`token_hash` text NOT NULL,
	`expires_at` integer NOT NULL,
	`public_key` text NOT NULL,
	`ciphertext` text,
	`attempts` integer DEFAULT 0 NOT NULL,
	`status` text DEFAULT 'waiting' NOT NULL,
	`status_changed_at` integer NOT NULL
);
