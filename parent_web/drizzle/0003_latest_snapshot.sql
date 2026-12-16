CREATE TABLE `latest_snapshot` (
	`id` integer PRIMARY KEY NOT NULL,
	`snapshot_json` text NOT NULL,
	`generated_at` integer NOT NULL
);
