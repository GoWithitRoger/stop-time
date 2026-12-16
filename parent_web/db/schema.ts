import { integer, primaryKey, sqliteTable, text, index } from "drizzle-orm/sqlite-core";

// Private server-only tables. Never expose a table browser or endpoint list.
export const viewerAccess = sqliteTable("viewer_access", {
  id: integer("id").primaryKey(),
  codeHash: text("code_hash"),
  resetTokenHash: text("reset_token_hash"),
  resetExpiresAt: integer("reset_expires_at"),
  updatedAt: integer("updated_at").notNull(),
});
export const pushKeys = sqliteTable("push_keys", {
  id: integer("id").primaryKey(),
  publicKey: text("public_key").notNull(),
  privateKey: text("private_key").notNull(),
  createdAt: integer("created_at").notNull(),
});
export const pushSubscriptions = sqliteTable("push_subscriptions", {
  endpointHash: text("endpoint_hash").primaryKey(),
  endpoint: text("endpoint").notNull(),
  p256dh: text("p256dh").notNull(),
  auth: text("auth").notNull(),
  generation: text("generation").notNull(),
  subscribedAt: integer("subscribed_at").notNull(),
  updatedAt: integer("updated_at").notNull(),
  expiresAt: integer("expires_at"),
  afternoonSchoolDeparture: integer("afternoon_school_departure").notNull().default(0),
  morningPreviousStopArrival: integer("morning_previous_stop_arrival").notNull().default(0),
  morningPreviousStopDeparture: integer("morning_previous_stop_departure").notNull().default(0),
  morningScheduledReminder: integer("morning_scheduled_reminder").notNull().default(0),
  afternoonScheduledReminder: integer("afternoon_scheduled_reminder").notNull().default(0),
  lastTestAt: integer("last_test_at").notNull().default(0),
});
export const pushEvents = sqliteTable("push_events", {
  id: text("id").primaryKey(),
  kind: text("kind").notNull(),
  observedAt: integer("observed_at").notNull(),
  expiresAt: integer("expires_at").notNull(),
  etaJson: text("eta_json"),
}, (table) => [index("idx_push_events_expiry").on(table.expiresAt)]);
export const pushDeliveries = sqliteTable("push_deliveries", {
  eventId: text("event_id").notNull().references(() => pushEvents.id, { onDelete: "cascade" }),
  endpointHash: text("endpoint_hash").notNull().references(() => pushSubscriptions.endpointHash, { onDelete: "cascade" }),
  state: integer("state").notNull().default(0),
  attempts: integer("attempts").notNull().default(0),
  nextAttemptAt: integer("next_attempt_at").notNull().default(0),
  leaseUntil: integer("lease_until").notNull().default(0),
}, (table) => [
  primaryKey({ columns: [table.eventId, table.endpointHash] }),
  index("idx_push_deliveries_pending").on(table.state, table.nextAttemptAt, table.leaseUntil),
]);

// Optional D1 snapshot backend; the default Sites path continues using R2.
export const latestSnapshot = sqliteTable("latest_snapshot", {
  id: integer("id").primaryKey(),
  snapshotJson: text("snapshot_json").notNull(),
  generatedAt: integer("generated_at").notNull(),
});

// One-time credential enrollment. Holds only a token hash, a public key and
// transient ciphertext that only the collector computer can decrypt.
export const setupEnrollment = sqliteTable("setup_enrollment", {
  id: integer("id").primaryKey(),
  tokenHash: text("token_hash").notNull(),
  expiresAt: integer("expires_at").notNull(),
  publicKey: text("public_key").notNull(),
  ciphertext: text("ciphertext"),
  attempts: integer("attempts").notNull().default(0),
  status: text("status").notNull().default("waiting"),
  statusChangedAt: integer("status_changed_at").notNull(),
});
