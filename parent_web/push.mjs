// RFC 8291 aes128gcm + RFC 8292 VAPID, using only Worker Web Crypto APIs.
// Endpoints/keys stay server-side; no student, route, stop or location data.
import "./public/reminders.js";
export const REMINDER_KINDS = globalThis.BusArrivalReminders.kinds;
const { validEta: validReminderEta, body: reminderBody } = globalThis.BusArrivalReminders;
const SOURCE_ALERT_KINDS = Object.freeze([
  "afternoon_school_departure", "morning_previous_stop_arrival", "morning_previous_stop_departure",
]);
export const ALERT_KINDS = Object.freeze([
  ...SOURCE_ALERT_KINDS, ...REMINDER_KINDS,
]);
const PUSH_MESSAGES = Object.freeze({
  afternoon_school_departure: "The bus has left school.",
  morning_previous_stop_arrival: "The bus has reached the stop before yours.",
  morning_previous_stop_departure: "The bus has left the stop before yours.",
  test: "Notifications are enabled on this device.",
});
const pushEncoder = new TextEncoder();
const PUSH_DEVICE_LIMIT = 128;
const REMINDER_EVENT_MAX_LIFE_MS = 120_000;
const OBSERVED_EVENT_MAX_LIFE_MS = 300_000;
const PUSH_ATTEMPTS = 3;
// Keep Sites' existing default. A Free-plan deployment explicitly sets 4:
// at most 21 publication queries + (5 queries * 4 deliveries) = 41 D1 queries.
// D1 snapshot mode adds 2 queries (43 total); R2 mode uses 2 R2 operations.
// Four outbound fetches also fit a conservative 50-operation budget.
// This does not establish that Web Crypto fits the Free plan's CPU allowance.
function pushDeliveryBatchSize(env) {
  const configured = env.PUSH_DELIVERY_BATCH_SIZE;
  if (configured === undefined) return 64;
  if (typeof configured !== "string" || !/^[1-9]\d*$/.test(configured)) return 4;
  const value = Number(configured);
  return Number.isSafeInteger(value) && value <= 64 ? value : 4;
}

function pushB64(bytes) {
  let text = "";
  for (const byte of new Uint8Array(bytes)) text += String.fromCharCode(byte);
  return btoa(text).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
}
function pushUnb64(value) {
  if (typeof value !== "string" || !/^[A-Za-z0-9_-]+$/.test(value)) throw new Error("invalid_key");
  const text = atob(value.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((value.length + 3) % 4));
  const bytes = Uint8Array.from(text, (part) => part.charCodeAt(0));
  if (pushB64(bytes) !== value) throw new Error("invalid_key");
  return bytes;
}
function pushConcat(...parts) {
  const all = new Uint8Array(parts.reduce((sum, part) => sum + part.length, 0));
  let at = 0;
  for (const part of parts) { all.set(part, at); at += part.length; }
  return all;
}
async function pushHmac(keyBytes, content) {
  const key = await crypto.subtle.importKey("raw", keyBytes, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, content));
}
async function pushHash(text) {
  return [...new Uint8Array(await crypto.subtle.digest("SHA-256", pushEncoder.encode(text)))].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}
function pushDb(env) {
  if (!env.DB) throw new Error("push_unavailable");
  return env.DB;
}
function pushStatement(env, sql, ...values) { return pushDb(env).prepare(sql).bind(...values); }
function pushSubject(env) {
  try {
    const subject = new URL(env.PUSH_SUBJECT);
    return subject.protocol === "https:" && !subject.username && !subject.password && !subject.hash && subject.hostname !== "localhost" ? subject.href : null;
  } catch { return null; }
}
export function pushConfigured(env) {
  return env.PUSH_ENABLED === "true" && Boolean(env.DB) && Boolean(pushSubject(env)) && /^[a-f\d]{64}$/i.test(env.ACCESS_CODE_HASH || "");
}
function pushGeneration(env) { return env.ACCESS_CODE_HASH.toLowerCase(); }
// Read the authoritative generation inside each SQL operation. A publisher that
// began before a reset must not delete or deliver to newly re-enabled devices.
const PUSH_GENERATION_SQL = "COALESCE((SELECT code_hash FROM viewer_access WHERE id = 1), ?)";

export function validAlertAvailability(value) {
  return value && typeof value === "object" && !Array.isArray(value) && [3, 5].includes(Object.keys(value).length) && SOURCE_ALERT_KINDS.every((kind) => typeof value[kind] === "boolean") && Object.keys(value).every((kind) => ALERT_KINDS.includes(kind) && typeof value[kind] === "boolean");
}
export function alertAvailability(snapshot) {
  return Object.fromEntries(ALERT_KINDS.map((kind) => [kind, snapshot?.alertAvailability?.[kind] === true]));
}
function pushIso(value) {
  if (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3})?Z$/.test(value)) return false;
  const normalized = value.replace(/(?:\.(\d{1,3}))?Z$/, (_, fraction = "") => `.${fraction.padEnd(3, "0")}Z`);
  return Number.isFinite(Date.parse(value)) && new Date(value).toISOString() === normalized;
}
export function validateEvents(events, now, availability) {
  if (!Array.isArray(events) || events.length > 5) return false;
  const ids = new Set();
  return events.every((event) => {
    const reminder = REMINDER_KINDS.includes(event?.kind);
    const keys = reminder ? ["id", "kind", "observedAt", "expiresAt", "eta"] : ["id", "kind", "observedAt", "expiresAt"];
    if (!event || typeof event !== "object" || Array.isArray(event) || Object.keys(event).length !== keys.length || !keys.every((key) => Object.hasOwn(event, key)) || !/^[a-f\d]{64}$/.test(event.id || "") || !ALERT_KINDS.includes(event.kind) || !pushIso(event.observedAt) || !pushIso(event.expiresAt) || availability[event.kind] !== true || ids.has(event.id)) return false;
    ids.add(event.id);
    const observed = Date.parse(event.observedAt), expires = Date.parse(event.expiresAt);
    return observed <= now + 10_000 && expires > observed && expires <= observed + (reminder ? REMINDER_EVENT_MAX_LIFE_MS : OBSERVED_EVENT_MAX_LIFE_MS) && (!reminder || (validReminderEta(event.eta, event.observedAt) && (event.eta.updatedAt === null || Date.parse(event.eta.updatedAt) <= now + 10_000)));
  });
}

export function validPushEndpoint(value) {
  if (typeof value !== "string" || value.length > 2048) return false;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.port || url.username || url.password || url.search || url.hash || url.href !== value) return false;
    if (url.hostname === "fcm.googleapis.com") return /^\/(?:fcm\/send|wp)\/[A-Za-z0-9:_-]+$/.test(url.pathname);
    // WebKit explicitly documents *.push.apple.com. Require ordinary DNS labels.
    return /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+push\.apple\.com$/.test(url.hostname) && /^\/[A-Za-z0-9_\/=:-]+$/.test(url.pathname);
  } catch { return false; }
}
export async function validateSubscription(subscription, now) {
  if (!subscription || typeof subscription !== "object" || !validPushEndpoint(subscription.endpoint) || Object.keys(subscription).some((key) => !["endpoint", "expirationTime", "keys"].includes(key))) return false;
  if (subscription.expirationTime !== null && (!Number.isFinite(subscription.expirationTime) || subscription.expirationTime <= now)) return false;
  if (!subscription.keys || Object.keys(subscription.keys).length !== 2) return false;
  try {
    const publicKey = pushUnb64(subscription.keys.p256dh), auth = pushUnb64(subscription.keys.auth);
    if (publicKey.length !== 65 || publicKey[0] !== 4 || auth.length !== 16) return false;
    await crypto.subtle.importKey("raw", publicKey, { name: "ECDH", namedCurve: "P-256" }, false, []);
    return true;
  } catch { return false; }
}
export function validPreferences(preferences) { return validAlertAvailability(preferences); }

// Called ONLY after publisher authentication, never from a public/browser GET.
export async function ensurePushKey(env, now) {
  if (!pushConfigured(env)) return;
  if (await pushStatement(env, "SELECT public_key FROM push_keys WHERE id = 1").first()) return;
  const key = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  if (!("publicKey" in key) || !("privateKey" in key)) throw new Error("invalid_signing_key_pair");
  const publicKey = pushB64(await crypto.subtle.exportKey("raw", key.publicKey));
  const privateKey = pushB64(await crypto.subtle.exportKey("pkcs8", key.privateKey));
  await pushStatement(env, "INSERT OR IGNORE INTO push_keys (id, public_key, private_key, created_at) VALUES (1, ?, ?, ?)", publicKey, privateKey, now).run();
}
export async function pushPublicConfig(env, snapshot) {
  const key = pushConfigured(env) ? await pushStatement(env, "SELECT public_key FROM push_keys WHERE id = 1").first() : null;
  return { available: Boolean(key), publicKey: key?.public_key ?? null, alertAvailability: alertAvailability(snapshot) };
}
async function pushCleanup(env, now) {
  await pushDb(env).batch([
    pushStatement(env, `DELETE FROM push_subscriptions WHERE generation != ${PUSH_GENERATION_SQL} OR (expires_at IS NOT NULL AND expires_at <= ?)`, pushGeneration(env), now),
    pushStatement(env, "DELETE FROM push_events WHERE expires_at <= ?", now),
  ]);
}
export async function enrollPush(env, subscription, preferences, now) {
  await pushCleanup(env, now);
  const hash = await pushHash(subscription.endpoint);
  const result = await pushStatement(env, `INSERT INTO push_subscriptions
    (endpoint_hash, endpoint, p256dh, auth, generation, subscribed_at, updated_at, expires_at, afternoon_school_departure, morning_previous_stop_arrival, morning_previous_stop_departure, morning_scheduled_reminder, afternoon_scheduled_reminder)
    SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
    WHERE (EXISTS (SELECT 1 FROM push_subscriptions WHERE endpoint_hash = ?) OR (SELECT COUNT(*) FROM push_subscriptions) < ?)
    AND ${PUSH_GENERATION_SQL} = ?
    ON CONFLICT(endpoint_hash) DO UPDATE SET p256dh = excluded.p256dh, auth = excluded.auth,
    generation = excluded.generation,
    subscribed_at = excluded.subscribed_at, updated_at = excluded.updated_at, expires_at = excluded.expires_at,
    afternoon_school_departure = excluded.afternoon_school_departure,
    morning_previous_stop_arrival = excluded.morning_previous_stop_arrival,
    morning_previous_stop_departure = excluded.morning_previous_stop_departure,
    morning_scheduled_reminder = CASE WHEN ? THEN excluded.morning_scheduled_reminder ELSE push_subscriptions.morning_scheduled_reminder END,
    afternoon_scheduled_reminder = CASE WHEN ? THEN excluded.afternoon_scheduled_reminder ELSE push_subscriptions.afternoon_scheduled_reminder END`,
  hash, subscription.endpoint, subscription.keys.p256dh, subscription.keys.auth, pushGeneration(env), now, now, subscription.expirationTime,
  ...ALERT_KINDS.map((kind) => Number(preferences[kind] === true)), hash, PUSH_DEVICE_LIMIT, pushGeneration(env), pushGeneration(env), ...REMINDER_KINDS.map((kind) => Number(Object.hasOwn(preferences, kind)))).run();
  return result.meta.changes > 0;
}
export async function lookupPush(env, endpoint, now) {
  const row = await pushStatement(env, `SELECT afternoon_school_departure, morning_previous_stop_arrival, morning_previous_stop_departure, morning_scheduled_reminder, afternoon_scheduled_reminder FROM push_subscriptions WHERE endpoint_hash = ? AND generation = ${PUSH_GENERATION_SQL} AND (expires_at IS NULL OR expires_at > ?)`, await pushHash(endpoint), pushGeneration(env), now).first();
  return { subscribed: Boolean(row), preferences: Object.fromEntries(ALERT_KINDS.map((kind) => [kind, row?.[kind] === 1])) };
}
export async function removePush(env, endpoint) {
  await pushStatement(env, `DELETE FROM push_subscriptions WHERE endpoint_hash = ?
    AND generation = ? AND generation = ${PUSH_GENERATION_SQL}`,
  await pushHash(endpoint), pushGeneration(env), pushGeneration(env)).run();
}
async function removeRejectedSubscription(env, subscription) {
  // A provider reply belongs to the exact enrollment that was sent. An older
  // in-flight send cannot revoke a device re-enabled with new keys or a code.
  await pushStatement(env, `DELETE FROM push_subscriptions WHERE endpoint_hash = ?
    AND generation = ? AND updated_at = ? AND p256dh = ? AND auth = ?`,
  await pushHash(subscription.endpoint), subscription.generation, subscription.updated_at,
  subscription.p256dh, subscription.auth).run();
}

export async function acceptPushEvents(env, events, now) {
  if (!pushConfigured(env)) return [];
  await pushCleanup(env, now);
  const accepted = [];
  for (const event of events) {
    const observed = Date.parse(event.observedAt), expires = Date.parse(event.expiresAt);
    if (expires <= now) { accepted.push(event.id); continue; }
    const etaJson = REMINDER_KINDS.includes(event.kind) ? JSON.stringify(event.eta) : null;
    const existing = await pushStatement(env, "SELECT kind, observed_at, expires_at, eta_json FROM push_events WHERE id = ?", event.id).first();
    if (existing) {
      if (existing.kind !== event.kind || existing.observed_at !== observed || existing.expires_at !== expires || existing.eta_json !== etaJson) throw new Error("event_conflict");
      accepted.push(event.id); continue;
    }
    // Events are copied only to devices already opted in at observation time.
    // Re-enrolling, turning on a preference, or coming online never catches up.
    await pushDb(env).batch([
      pushStatement(env, "INSERT OR IGNORE INTO push_events (id, kind, observed_at, expires_at, eta_json) VALUES (?, ?, ?, ?, ?)", event.id, event.kind, observed, expires, etaJson),
      pushStatement(env, `INSERT OR IGNORE INTO push_deliveries (event_id, endpoint_hash)
        SELECT ?, endpoint_hash FROM push_subscriptions WHERE generation = ${PUSH_GENERATION_SQL} AND subscribed_at <= ?
        AND ${event.kind} = 1 AND (expires_at IS NULL OR expires_at > ?)`, event.id, pushGeneration(env), observed, now),
    ]);
    accepted.push(event.id);
  }
  return accepted;
}

export async function encryptWebPush(subscription, payload) {
  const plain = pushEncoder.encode(JSON.stringify(payload));
  if (plain.length > 1024) throw new Error("payload_too_large");
  const ua = pushUnb64(subscription.keys.p256dh), auth = pushUnb64(subscription.keys.auth);
  const peer = await crypto.subtle.importKey("raw", ua, { name: "ECDH", namedCurve: "P-256" }, false, []);
  const ephemeral = await crypto.subtle.generateKey({ name: "ECDH", namedCurve: "P-256" }, true, ["deriveBits"]);
  if (!("publicKey" in ephemeral) || !("privateKey" in ephemeral)) throw new Error("invalid_exchange_key_pair");
  const exported = await crypto.subtle.exportKey("raw", ephemeral.publicKey);
  if (!(exported instanceof ArrayBuffer)) throw new Error("invalid_exported_public_key");
  const server = new Uint8Array(exported);
  const exchange = { name: "ECDH", public: peer };
  const shared = new Uint8Array(await crypto.subtle.deriveBits(exchange, ephemeral.privateKey, 256));
  const prkKey = await pushHmac(auth, shared);
  const ikm = await pushHmac(prkKey, pushConcat(pushEncoder.encode("WebPush: info\0"), ua, server, new Uint8Array([1])));
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const prk = await pushHmac(salt, ikm);
  const cek = (await pushHmac(prk, pushConcat(pushEncoder.encode("Content-Encoding: aes128gcm\0"), new Uint8Array([1])))).slice(0, 16);
  const nonce = (await pushHmac(prk, pushConcat(pushEncoder.encode("Content-Encoding: nonce\0"), new Uint8Array([1])))).slice(0, 12);
  const key = await crypto.subtle.importKey("raw", cek, "AES-GCM", false, ["encrypt"]);
  const encrypted = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv: nonce }, key, pushConcat(plain, new Uint8Array([2]))));
  const header = new Uint8Array(21);
  header.set(salt); new DataView(header.buffer).setUint32(16, 4096); header[20] = server.length;
  return pushConcat(header, server, encrypted);
}
export async function vapidAuthorization(endpoint, keyRow, subject, now) {
  const header = pushB64(pushEncoder.encode(JSON.stringify({ typ: "JWT", alg: "ES256" })));
  const claims = pushB64(pushEncoder.encode(JSON.stringify({ aud: new URL(endpoint).origin, exp: Math.floor(now / 1000) + 3600, sub: subject })));
  const signingKey = await crypto.subtle.importKey("pkcs8", pushUnb64(keyRow.private_key), { name: "ECDSA", namedCurve: "P-256" }, false, ["sign"]);
  const signature = pushB64(await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, signingKey, pushEncoder.encode(`${header}.${claims}`)));
  return `vapid t=${header}.${claims}.${signature}, k=${keyRow.public_key}`;
}
async function sendWebPush(env, row, payload, now, fetcher) {
  if (!validPushEndpoint(row.endpoint)) return { permanent: true, sent: false, expired: false };
  const maxTtl = REMINDER_KINDS.includes(payload.kind) ? REMINDER_EVENT_MAX_LIFE_MS / 1000 : OBSERVED_EVENT_MAX_LIFE_MS / 1000;
  const ttl = Math.min(maxTtl, Math.floor((Date.parse(payload.expiresAt) - Date.now()) / 1000));
  if (ttl <= 0) return { permanent: true, sent: false, expired: false };
  const key = await pushStatement(env, "SELECT public_key, private_key FROM push_keys WHERE id = 1").first();
  if (!key) return { permanent: false, sent: false, expired: false };
  const body = await encryptWebPush({ keys: { p256dh: row.p256dh, auth: row.auth } }, payload);
  const authorization = await vapidAuthorization(row.endpoint, key, pushSubject(env), now);
  const active = await pushStatement(env, `SELECT endpoint_hash FROM push_subscriptions
    WHERE endpoint_hash = ? AND generation = ? AND generation = ${PUSH_GENERATION_SQL}
    AND updated_at = ? AND p256dh = ? AND auth = ?`,
  await pushHash(row.endpoint), row.generation, pushGeneration(env), row.updated_at, row.p256dh, row.auth).first();
  if (!active) return { permanent: true, sent: false, expired: false };
  const response = await fetcher(row.endpoint, {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(2000), body,
    headers: { Authorization: authorization, "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", TTL: String(ttl), Urgency: "high" },
  });
  await response.body?.cancel();
  return { sent: response.ok, expired: response.status === 404 || response.status === 410, permanent: response.status >= 400 && response.status < 500 && ![408, 429].includes(response.status) };
}
export function pushPayload(event) {
  const observedAt = new Date(event.observed_at).toISOString(), expiresAt = new Date(event.expires_at).toISOString();
  if (REMINDER_KINDS.includes(event.kind)) {
    const eta = JSON.parse(event.eta_json);
    if (!validReminderEta(eta, observedAt)) throw new Error("invalid_reminder");
    return { id: event.id, kind: event.kind, title: "Bus arrival", body: reminderBody(event.kind, eta), observedAt, expiresAt, eta };
  }
  return { id: event.id, kind: event.kind, title: "Bus arrival", body: PUSH_MESSAGES[event.kind], observedAt, expiresAt };
}
export async function drainPushDeliveries(env, now = Date.now(), fetcher = fetch) {
  if (!pushConfigured(env)) return;
  const pending = await pushStatement(env, `SELECT d.event_id, d.endpoint_hash, e.kind, e.observed_at, e.expires_at, e.eta_json
    FROM push_deliveries d JOIN push_events e ON e.id = d.event_id
    JOIN push_subscriptions s ON s.endpoint_hash = d.endpoint_hash
    WHERE d.state = 0 AND d.attempts < ? AND d.next_attempt_at <= ? AND d.lease_until <= ?
    AND e.expires_at > ? AND s.generation = ${PUSH_GENERATION_SQL} ORDER BY e.observed_at LIMIT ?`, PUSH_ATTEMPTS, now, now, now, pushGeneration(env), pushDeliveryBatchSize(env)).all();
  // Six concurrent requests at most; publisher acknowledgement isn't held up.
  const rows = pending.results;
  for (let start = 0; start < rows.length; start += 6) {
    await Promise.all(rows.slice(start, start + 6).map(async (event) => {
      const at = Date.now();
      if (event.expires_at <= at) return;
      const claimed = await pushStatement(env, `UPDATE push_deliveries SET lease_until = ?, attempts = attempts + 1
        WHERE event_id = ? AND endpoint_hash = ? AND state = 0 AND lease_until <= ? AND next_attempt_at <= ? AND attempts < ?`,
      at + 15_000, event.event_id, event.endpoint_hash, at, at, PUSH_ATTEMPTS).run();
      if (!claimed.meta.changes) return;
      const subscription = await pushStatement(env, `SELECT endpoint, p256dh, auth, generation, updated_at FROM push_subscriptions
        WHERE endpoint_hash = ? AND generation = ${PUSH_GENERATION_SQL} AND subscribed_at <= ? AND ${event.kind} = 1 AND (expires_at IS NULL OR expires_at > ?)`, event.endpoint_hash, pushGeneration(env), event.observed_at, at).first();
      if (!subscription) {
        await pushStatement(env, "UPDATE push_deliveries SET state = 2, lease_until = 0 WHERE event_id = ? AND endpoint_hash = ?", event.event_id, event.endpoint_hash).run();
        return;
      }
      let result;
      try { result = await sendWebPush(env, subscription, pushPayload({ ...event, id: event.event_id }), at, fetcher); }
      catch { result = { sent: false, expired: false, permanent: false }; }
      if (result.expired) await removeRejectedSubscription(env, subscription);
      else await pushStatement(env, "UPDATE push_deliveries SET state = ?, lease_until = 0, next_attempt_at = ? WHERE event_id = ? AND endpoint_hash = ?", result.sent ? 1 : result.permanent ? 2 : 0, at + 15_000, event.event_id, event.endpoint_hash).run();
    }));
  }
}
export async function testPush(env, endpoint, now, fetcher = fetch) {
  const hash = await pushHash(endpoint);
  const claim = await pushStatement(env, `UPDATE push_subscriptions SET last_test_at = ? WHERE endpoint_hash = ?
    AND generation = ? AND generation = ${PUSH_GENERATION_SQL}
    AND last_test_at <= ? AND (expires_at IS NULL OR expires_at > ?)`, now, hash, pushGeneration(env), pushGeneration(env), now - 60_000, now).run();
  if (!claim.meta.changes) return { status: "not_ready" };
  const row = await pushStatement(env, `SELECT endpoint, p256dh, auth, generation, updated_at FROM push_subscriptions
    WHERE endpoint_hash = ? AND generation = ? AND generation = ${PUSH_GENERATION_SQL}`, hash, pushGeneration(env), pushGeneration(env)).first();
  if (!row) return { status: "not_ready" };
  const event = { id: `test_${crypto.randomUUID()}`, kind: "test", observed_at: now, expires_at: now + 60_000 };
  try {
    const result = await sendWebPush(env, row, pushPayload(event), now, fetcher);
    if (result.expired) await removeRejectedSubscription(env, row);
    return { status: result.sent ? "sent" : "unavailable" };
  } catch { return { status: "unavailable" }; }
}
