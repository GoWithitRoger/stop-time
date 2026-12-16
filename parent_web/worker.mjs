import { validateSnapshot, readerSnapshot, emptySnapshot, noUnknownKeys } from "./snapshot.mjs";
import { ALERT_KINDS, alertAvailability, validateEvents, pushConfigured, ensurePushKey, pushPublicConfig, validateSubscription, validPushEndpoint, validPreferences, enrollPush, lookupPush, removePush, acceptPushEvents, drainPushDeliveries, testPush } from "./push.mjs";

const COOKIE_NAME = "__Host-arrival";
const SESSION_SECONDS = 7 * 24 * 60 * 60;
const RESET_LINK_MS = 20 * 60 * 1000;
const BODY_LIMIT = 8 * 1024;
const SNAPSHOT_KEY = "latest.json";


// build.mjs replaces this marker with the static asset map for deployment.
const STATIC_ASSETS = globalThis.__STATIC_ASSETS__ ?? {};

const failureBuckets = new Map();

function securityHeaders(extra = {}) {
  return {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    ...extra,
  };
}

function json(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: securityHeaders({ "Content-Type": "application/json; charset=utf-8", ...headers }),
  });
}

function plain(text, status = 200, headers = {}) {
  return new Response(text, { status, headers: securityHeaders(headers) });
}

function hex(bytes) {
  return [...new Uint8Array(bytes)].map((value) => value.toString(16).padStart(2, "0")).join("");
}

function fromHex(value) {
  if (!/^(?:[a-f\d]{2})+$/i.test(value)) throw new Error("invalid key");
  return Uint8Array.from(value.match(/.{2}/g), (part) => Number.parseInt(part, 16));
}

function toBase64Url(bytes) {
  let binary = "";
  for (const byte of new Uint8Array(bytes)) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
}

function fromBase64Url(value) {
  const padded = value.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((value.length + 3) % 4);
  const binary = atob(padded);
  return Uint8Array.from(binary, (char) => char.charCodeAt(0));
}

async function digestHex(value) {
  return hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)));
}

async function hmac(value, secret) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(value)));
}

function equalBytes(a, b) {
  if (a.length !== b.length) return false;
  let mismatch = 0;
  for (let i = 0; i < a.length; i += 1) mismatch |= a[i] ^ b[i];
  return mismatch === 0;
}

function constantTimeHexEqual(a, b) {
  try { return equalBytes(fromHex(a), fromHex(b)); } catch { return false; }
}

function constantTimeStringEqual(a, b) {
  return equalBytes(new TextEncoder().encode(a), new TextEncoder().encode(b));
}

function publisherAuthorized(request, env) {
  return typeof env.PUBLISH_SECRET === "string" && env.PUBLISH_SECRET.length >= 32 && constantTimeStringEqual(request.headers.get("Authorization") || "", `Bearer ${env.PUBLISH_SECRET}`);
}

function accessStatement(env, sql, ...values) {
  if (!env.DB) throw new Error("access_unavailable");
  return env.DB.prepare(sql).bind(...values);
}

// Before a user changes the code, the existing deployment hash remains active.
// Database errors fail closed: never fall back to an old hash after a reset.
async function activeAccessEnv(env) {
  if (!env.DB) return env;
  const row = await accessStatement(env, "SELECT code_hash FROM viewer_access WHERE id = 1").first();
  const hash = row?.code_hash ?? env.ACCESS_CODE_HASH;
  if (hash !== undefined && !/^[a-f\d]{64}$/i.test(hash)) throw new Error("access_unavailable");
  return { ...env, ACCESS_CODE_HASH: hash };
}

async function issueResetLink(request, env, now) {
  if (!publisherAuthorized(request, env)) return json({ error: "unauthorized" }, 401);
  try {
    const token = toBase64Url(crypto.getRandomValues(new Uint8Array(32)));
    const expiresAt = now + RESET_LINK_MS;
    await accessStatement(env, `INSERT INTO viewer_access (id, reset_token_hash, reset_expires_at, updated_at)
      VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET reset_token_hash = excluded.reset_token_hash,
      reset_expires_at = excluded.reset_expires_at, updated_at = excluded.updated_at`, await digestHex(token), expiresAt, now).run();
    return json({ url: `${new URL(request.url).origin}/change-code#${token}`, expiresAt: new Date(expiresAt).toISOString() });
  } catch { return json({ error: "unavailable" }, 503); }
}

async function resetAccessCode(request, env, now) {
  const body = await readJson(request);
  if (!noUnknownKeys(body, ["token", "code", "confirmCode"]) || typeof body.code !== "string" || body.code.length < 16 || body.code.length > 256 || typeof body.confirmCode !== "string" || body.confirmCode !== body.code) return json({ error: "invalid_code" }, 400);
  if (typeof body.token !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(body.token)) return json({ error: "invalid_link" }, 410);
  try {
    const tokenHash = await digestHex(body.token);
    const access = await accessStatement(env, "SELECT code_hash FROM viewer_access WHERE id = 1 AND reset_token_hash = ? AND reset_expires_at > ?", tokenHash, now).first();
    if (!access) return json({ error: "invalid_link" }, 410);
    const codeHash = await digestHex(body.code);
    if (constantTimeHexEqual(codeHash, access.code_hash ?? env.ACCESS_CODE_HASH ?? "")) return json({ error: "unchanged_code" }, 400);
    // D1 batch is one transaction. Both statements have the same one-use guard;
    // an expired/concurrently consumed token cannot change the code or alerts.
    const results = await env.DB.batch([
      accessStatement(env, `DELETE FROM push_subscriptions WHERE EXISTS
        (SELECT 1 FROM viewer_access WHERE id = 1 AND reset_token_hash = ? AND reset_expires_at > ?)`, tokenHash, now),
      accessStatement(env, `UPDATE viewer_access SET code_hash = ?, reset_token_hash = NULL,
        reset_expires_at = NULL, updated_at = ? WHERE id = 1 AND reset_token_hash = ? AND reset_expires_at > ?`, codeHash, now, tokenHash, now),
    ]);
    if (!results[1].meta.changes) return json({ error: "invalid_link" }, 410);
    return json({ changed: true }, 200, { "Set-Cookie": `${COOKIE_NAME}=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Strict` });
  } catch { return json({ error: "unavailable" }, 503); }
}

// One-time credential setup. The browser encrypts with a public key whose
// private half exists only on the collector computer; this Worker stores only
// ciphertext and never holds anything that could decrypt it.
const SETUP_LINK_MS = 24 * 60 * 60 * 1000;
const SETUP_CHECKING_MS = 5 * 60 * 1000;
const SETUP_MAX_ATTEMPTS = 5;
const SETUP_FAILURES = ["wrong_login", "no_approved_student", "student_not_matched", "try_later"];
const SETUP_RESULTS = ["connected", ...SETUP_FAILURES];
const SETUP_RETRYABLE_SQL = `(status = 'waiting' OR status IN ('wrong_login', 'no_approved_student', 'student_not_matched', 'try_later')
  OR (status = 'checking' AND status_changed_at < ?))`;
const BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;

function base64Length(value) {
  if (typeof value !== "string" || !value || !BASE64.test(value)) return -1;
  return Math.floor(value.length / 4) * 3 - (value.endsWith("==") ? 2 : value.endsWith("=") ? 1 : 0);
}

function setupStatus(row, now) {
  return row.status === "checking" && row.status_changed_at < now - SETUP_CHECKING_MS ? "try_later" : row.status;
}

function setupAttemptsLeft(row) {
  return Math.max(0, SETUP_MAX_ATTEMPTS - row.attempts);
}

// Expired rows lose their ciphertext on any access.
function purgeExpiredSetup(env, now) {
  return accessStatement(env, "UPDATE setup_enrollment SET ciphertext = NULL WHERE id = 1 AND ciphertext IS NOT NULL AND expires_at <= ?", now).run();
}

async function setupRowForToken(env, token, now) {
  if (typeof token !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(token)) return null;
  await purgeExpiredSetup(env, now);
  return await accessStatement(env, "SELECT status, status_changed_at, attempts, public_key, expires_at FROM setup_enrollment WHERE id = 1 AND token_hash = ? AND expires_at > ?", await digestHex(token), now).first();
}

async function issueSetupLink(request, env, now) {
  if (!publisherAuthorized(request, env)) return json({ error: "unauthorized" }, 401);
  const body = await readJson(request);
  if (!noUnknownKeys(body, ["publicKey"]) || typeof body.publicKey !== "string" || body.publicKey.length > 2048 || base64Length(body.publicKey) < 0) return json({ error: "invalid_key" }, 400);
  try {
    const key = await crypto.subtle.importKey("spki", fromBase64Url(body.publicKey.replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "")), { name: "RSA-OAEP", hash: "SHA-256" }, false, ["encrypt"]);
    if (key.algorithm.modulusLength < 3072) return json({ error: "invalid_key" }, 400);
  } catch { return json({ error: "invalid_key" }, 400); }
  try {
    const token = toBase64Url(crypto.getRandomValues(new Uint8Array(32)));
    const expiresAt = now + SETUP_LINK_MS;
    await accessStatement(env, `INSERT INTO setup_enrollment (id, token_hash, expires_at, public_key, ciphertext, attempts, status, status_changed_at)
      VALUES (1, ?, ?, ?, NULL, 0, 'waiting', ?) ON CONFLICT(id) DO UPDATE SET token_hash = excluded.token_hash,
      expires_at = excluded.expires_at, public_key = excluded.public_key, ciphertext = NULL, attempts = 0,
      status = 'waiting', status_changed_at = excluded.status_changed_at`, await digestHex(token), expiresAt, body.publicKey, now).run();
    return json({ url: `${new URL(request.url).origin}/setup#${token}`, expiresAt: new Date(expiresAt).toISOString() });
  } catch { return json({ error: "unavailable" }, 503); }
}

async function setupTokenRoute(request, env, now, route) {
  const body = await readJson(request);
  const fields = route === "submit" ? ["token", "ciphertext"] : ["token"];
  if (!noUnknownKeys(body, fields)) return json({ error: "invalid_request" }, 400);
  let size = 0;
  if (route === "submit") {
    size = base64Length(body.ciphertext);
    if (size < 384 || size > 512) return json({ error: "invalid_ciphertext" }, 400);
  }
  try {
    const row = await setupRowForToken(env, body.token, now);
    if (!row || (route !== "status" && row.status === "connected")) return json({ error: "invalid_link" }, 410);
    if (route === "key") return json({ publicKey: row.public_key, status: setupStatus(row, now), attemptsLeft: setupAttemptsLeft(row) });
    if (route === "status") return json({ status: setupStatus(row, now), attemptsLeft: setupAttemptsLeft(row) });
    // One guarded update decides every submit, including concurrent ones.
    const saved = await accessStatement(env, `UPDATE setup_enrollment SET ciphertext = ?, attempts = attempts + 1, status = 'submitted', status_changed_at = ?
      WHERE id = 1 AND token_hash = ? AND expires_at > ? AND attempts < ? AND ${SETUP_RETRYABLE_SQL}`,
    body.ciphertext, now, await digestHex(body.token), now, SETUP_MAX_ATTEMPTS, now - SETUP_CHECKING_MS).run();
    if (saved.meta.changes) return json({ status: "submitted" });
    const current = await setupRowForToken(env, body.token, now);
    if (!current || current.status === "connected") return json({ error: "invalid_link" }, 410);
    if (current.status === "submitted" || (current.status === "checking" && setupStatus(current, now) === "checking")) return json({ error: "in_progress" }, 409);
    return json({ error: "too_many_attempts" }, 429);
  } catch { return json({ error: "unavailable" }, 503); }
}

async function claimSetup(request, env, now) {
  if (!publisherAuthorized(request, env)) return json({ error: "unauthorized" }, 401);
  try {
    await purgeExpiredSetup(env, now);
    const row = await accessStatement(env, "SELECT ciphertext, status, status_changed_at, expires_at FROM setup_enrollment WHERE id = 1").first();
    if (!row) return json({ ciphertext: null, status: "none", expiresAt: null });
    const expiresAt = new Date(row.expires_at).toISOString();
    if (row.expires_at <= now) return json({ ciphertext: null, status: "expired", expiresAt });
    if (row.status === "submitted" && row.ciphertext) {
      // The guard repeats the value just read, so only one concurrent claim can win.
      const claimed = await accessStatement(env, `UPDATE setup_enrollment SET status = 'checking', status_changed_at = ?, ciphertext = NULL
        WHERE id = 1 AND status = 'submitted' AND ciphertext = ? AND expires_at > ?`, now, row.ciphertext, now).run();
      if (claimed.meta.changes) return json({ ciphertext: row.ciphertext, expiresAt });
    }
    return json({ ciphertext: null, status: setupStatus(row, now), expiresAt });
  } catch { return json({ error: "unavailable" }, 503); }
}

async function setupResult(request, env, now) {
  if (!publisherAuthorized(request, env)) return json({ error: "unauthorized" }, 401);
  const body = await readJson(request);
  if (!noUnknownKeys(body, ["status"]) || !SETUP_RESULTS.includes(body.status)) return json({ error: "invalid_status" }, 400);
  try {
    const applied = await accessStatement(env, "UPDATE setup_enrollment SET status = ?, status_changed_at = ? WHERE id = 1 AND status = 'checking'", body.status, now).run();
    return applied.meta.changes ? json({ ok: true }) : json({ error: "not_checking" }, 409);
  } catch { return json({ error: "unavailable" }, 503); }
}

function originAllowed(request) {
  const url = new URL(request.url);
  const origin = request.headers.get("Origin");
  const fetchSite = request.headers.get("Sec-Fetch-Site");
  return (!origin || origin === url.origin) && (!fetchSite || fetchSite === "same-origin" || fetchSite === "none");
}

async function readJson(request, allowForm = false) {
  const contentType = request.headers.get("Content-Type") || "";
  const length = Number(request.headers.get("Content-Length") || 0);
  const form = allowForm && contentType.toLowerCase().startsWith("application/x-www-form-urlencoded");
  if ((!form && !contentType.toLowerCase().startsWith("application/json")) || length > BODY_LIMIT) return null;
  if (!request.body) return null;
  const reader = request.body.getReader();
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > BODY_LIMIT) {
        await reader.cancel();
        return null;
      }
      chunks.push(value);
    }
  } catch {
    return null;
  }
  try {
    const all = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { all.set(chunk, offset); offset += chunk.byteLength; }
    const decoded = new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(all);
    return form ? Object.fromEntries(new URLSearchParams(decoded)) : JSON.parse(decoded);
  } catch {
    return null;
  }
}

function cookieValue(request) {
  const cookie = request.headers.get("Cookie") || "";
  for (const part of cookie.split(";")) {
    const [name, ...rest] = part.trim().split("=");
    if (name === COOKIE_NAME) return rest.join("=");
  }
  return "";
}

async function createSession(secret, now, generation) {
  const payload = toBase64Url(new TextEncoder().encode(JSON.stringify({ exp: Math.floor(now / 1000) + SESSION_SECONDS, v: toBase64Url(await hmac(generation.toLowerCase(), secret)) })));
  const signature = toBase64Url(await hmac(payload, secret));
  return `${payload}.${signature}`;
}

async function validSession(request, secret, now, generation) {
  const token = cookieValue(request);
  const [payload, signature, extra] = token.split(".");
  if (!payload || !signature || extra !== undefined) return false;
  try {
    const expected = await hmac(payload, secret);
    if (!equalBytes(expected, fromBase64Url(signature))) return false;
    const data = JSON.parse(new TextDecoder().decode(fromBase64Url(payload)));
    return typeof generation === "string" && constantTimeStringEqual(data.v || "", toBase64Url(await hmac(generation.toLowerCase(), secret))) && Number.isInteger(data.exp) && data.exp > Math.floor(now / 1000) && data.exp <= Math.floor(now / 1000) + SESSION_SECONDS + 60;
  } catch {
    return false;
  }
}

function safeFailureKey(request) {
  const address = request.headers.get("CF-Connecting-IP") || "unknown";
  return digestHex(address);
}

async function blocked(request, now) {
  const key = await safeFailureKey(request);
  const item = failureBuckets.get(key);
  if (!item || item.until <= now) {
    failureBuckets.delete(key);
    return false;
  }
  return item.count >= 5;
}

async function recordFailure(request, now) {
  const key = await safeFailureKey(request);
  if (failureBuckets.size > 2048) {
    for (const [entry, item] of failureBuckets) if (item.until <= now) failureBuckets.delete(entry);
    while (failureBuckets.size > 2048) failureBuckets.delete(failureBuckets.keys().next().value);
  }
  const item = failureBuckets.get(key);
  if (!item || item.until <= now) failureBuckets.set(key, { count: 1, until: now + 10 * 60 * 1000 });
  else item.count += 1;
}

function snapshotStorage(env) {
  // Sites keeps its existing R2 path. D1 must be selected explicitly, and an
  // unknown mode fails closed rather than silently switching storage backends.
  return env.SNAPSHOT_STORAGE === undefined ? "r2" : env.SNAPSHOT_STORAGE;
}
function snapshotStorageAvailable(env) {
  return snapshotStorage(env) === "d1" ? Boolean(env.DB) : snapshotStorage(env) === "r2" && Boolean(env.BUCKET);
}
async function getStoredSnapshot(env) {
  if (!snapshotStorageAvailable(env)) return null;
  try {
    let snapshot;
    if (snapshotStorage(env) === "d1") {
      const row = await env.DB.prepare("SELECT snapshot_json FROM latest_snapshot WHERE id = 1").first();
      if (!row) return null;
      snapshot = JSON.parse(row.snapshot_json);
    } else {
      const object = await env.BUCKET.get(SNAPSHOT_KEY);
      if (!object) return null;
      snapshot = await object.json();
    }
    // Validate the original receipt independently of read-time observation expiry.
    // The reader still applies current root, trip and recovery freshness gates.
    const now = Date.now();
    const generatedAt = Date.parse(snapshot?.generatedAt);
    return generatedAt <= now + 30_000 && validateSnapshot(snapshot, generatedAt) ? snapshot : null;
  } catch {
    return null;
  }
}
async function putStoredSnapshot(env, snapshot) {
  if (snapshotStorage(env) === "d1") {
    const result = await env.DB.prepare(`INSERT INTO latest_snapshot (id, snapshot_json, generated_at)
      VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET snapshot_json = excluded.snapshot_json,
      generated_at = excluded.generated_at WHERE excluded.generated_at >= latest_snapshot.generated_at`)
      .bind(JSON.stringify(snapshot), Date.parse(snapshot.generatedAt)).run();
    return result.meta.changes > 0;
  }
  await env.BUCKET.put(SNAPSHOT_KEY, JSON.stringify(snapshot), { httpMetadata: { contentType: "application/json; charset=utf-8" } });
  return true;
}

async function publish(request, env, now, context) {
  if (!publisherAuthorized(request, env)) return json({ error: "unauthorized" }, 401);
  const body = await readJson(request);
  const envelope = noUnknownKeys(body, ["snapshot", "events"]);
  const snapshot = envelope ? body.snapshot : body;
  const events = envelope ? body.events : [];
  if (envelope && !validateEvents(events, now, alertAvailability(snapshot))) return json({ error: "invalid_events" }, 400);
  if (!snapshot || !validateSnapshot(snapshot, now)) return json({ error: "invalid_snapshot" }, 400);
  if (!snapshotStorageAvailable(env)) return json({ error: "unavailable" }, 503);
  try {
    env = await activeAccessEnv(env);
    const prior = await getStoredSnapshot(env);
    if (prior && Date.parse(snapshot.generatedAt) < Date.parse(prior.generatedAt)) return json({ error: "out_of_order" }, 409);
    if (!await putStoredSnapshot(env, snapshot)) return json({ error: "out_of_order" }, 409);
    await ensurePushKey(env, now);
    const acceptedEventIds = await acceptPushEvents(env, events, now);
    if (pushConfigured(env)) {
      const delivery = drainPushDeliveries(env, now).catch(() => {});
      if (typeof context?.waitUntil === "function") context.waitUntil(delivery);
      else await delivery;
    }
    return envelope ? json({ acceptedEventIds }) : new Response(null, { status: 204, headers: securityHeaders() });
  } catch {
    return json({ error: "unavailable" }, 503);
  }
}

function staticAsset(path) {
  const assetPath = path === "/" ? "/index.html" : path === "/change-code" ? "/change-code.html" : path === "/setup" ? "/setup.html" : path;
  const asset = STATIC_ASSETS[assetPath];
  if (asset) {
    const headers = securityHeaders({ "Content-Type": asset.type, ...(path === "/sw.js" ? { "Service-Worker-Allowed": "/" } : {}) });
    const body = asset.base64 ? fromBase64Url(asset.body) : asset.body;
    return new Response(body, { status: 200, headers });
  }
  return plain("Not found", 404, { "Content-Type": "text/plain; charset=utf-8" });
}

export default {
  async fetch(request, env = {}, context = {}) {
    const url = new URL(request.url);
    const path = url.pathname;
    const now = Date.now();
    if (path === "/robots.txt") return plain("User-agent: *\nDisallow: /\n", 200, { "Content-Type": "text/plain; charset=utf-8" });
    if ((path === "/api/access-reset-link" || path === "/api/access-reset") && request.method === "POST") {
      if (!originAllowed(request)) return json({ error: "forbidden" }, 403);
      return path === "/api/access-reset-link" ? issueResetLink(request, env, now) : resetAccessCode(request, env, now);
    }
    if (path.startsWith("/api/setup") && request.method === "POST") {
      if (path === "/api/setup/claim") return claimSetup(request, env, now);
      if (path === "/api/setup/result") return setupResult(request, env, now);
      const route = path === "/api/setup-link" ? "link" : path.startsWith("/api/setup/") ? path.slice(11) : "";
      if (route === "link" || ["key", "submit", "status"].includes(route)) {
        if (!originAllowed(request)) return json({ error: "forbidden" }, 403);
        return route === "link" ? issueSetupLink(request, env, now) : setupTokenRoute(request, env, now, route);
      }
    }
    if ((path === "/api/session" || path === "/sign-in") && request.method === "POST") {
      const nativeForm = path === "/sign-in";
      const redirect = (target, headers = {}) => plain("", 303, { Location: target, ...headers });
      if (!originAllowed(request)) return json({ error: "forbidden" }, 403);
      if (await blocked(request, now)) return nativeForm ? redirect("/?error=attempts") : json({ error: "unauthorized" }, 429);
      const body = await readJson(request, nativeForm);
      const code = body && typeof body.code === "string" && body.code.length <= 256 ? body.code : "";
      let accepted = false;
      try { env = await activeAccessEnv(env); } catch { return json({ error: "unavailable" }, 503); }
      if (code.length >= 16 && env.ACCESS_CODE_HASH && typeof env.PUBLISH_SECRET === "string" && env.PUBLISH_SECRET.length >= 32) {
        accepted = constantTimeHexEqual(await digestHex(code), env.ACCESS_CODE_HASH.toLowerCase());
      }
      if (!accepted) {
        await recordFailure(request, now);
        return nativeForm ? redirect("/?error=code") : json({ error: "unauthorized" }, 401);
      }
      const token = await createSession(env.PUBLISH_SECRET, now, env.ACCESS_CODE_HASH);
      if (nativeForm) return redirect("/", { "Set-Cookie": `${COOKIE_NAME}=${token}; Max-Age=${SESSION_SECONDS}; Path=/; HttpOnly; Secure; SameSite=Strict` });
      return json({ authenticated: true }, 200, { "Set-Cookie": `${COOKIE_NAME}=${token}; Max-Age=${SESSION_SECONDS}; Path=/; HttpOnly; Secure; SameSite=Strict` });
    }
    if (path === "/api/session" && request.method === "DELETE") {
      if (!originAllowed(request)) return json({ error: "forbidden" }, 403);
      return json({ authenticated: false }, 200, { "Set-Cookie": `${COOKIE_NAME}=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Strict` });
    }
    if (path === "/api/publish" && request.method === "POST") {
      if (!originAllowed(request)) return json({ error: "forbidden" }, 403);
      return publish(request, env, now, context);
    }
    if (path === "/api/status" && request.method === "GET") {
      try { env = await activeAccessEnv(env); } catch { return json({ error: "unavailable" }, 503); }
      if (typeof env.PUBLISH_SECRET !== "string" || env.PUBLISH_SECRET.length < 32 || !await validSession(request, env.PUBLISH_SECRET, now, env.ACCESS_CODE_HASH)) return json({ error: "unauthorized" }, 401);
      const snapshot = await getStoredSnapshot(env);
      return json(snapshot ? readerSnapshot(snapshot, now) : emptySnapshot(now));
    }
    if (path.startsWith("/api/push/")) {
      try { env = await activeAccessEnv(env); } catch { return json({ error: "push_unavailable" }, 503); }
      if (typeof env.PUBLISH_SECRET !== "string" || !await validSession(request, env.PUBLISH_SECRET, now, env.ACCESS_CODE_HASH)) return json({ error: "unauthorized" }, 401);
      if (!originAllowed(request)) return json({ error: "forbidden" }, 403);
      try {
        if (path === "/api/push/config" && request.method === "GET") return json(await pushPublicConfig(env, await getStoredSnapshot(env)));
        if (!pushConfigured(env)) return json({ error: "push_unavailable" }, 503);
        const body = await readJson(request);
        if (path === "/api/push/subscription" && request.method === "POST") {
          if (!noUnknownKeys(body, ["subscription", "preferences"]) || !validPreferences(body.preferences) || !await validateSubscription(body.subscription, now)) return json({ error: "invalid_subscription" }, 400);
          const config = await pushPublicConfig(env, await getStoredSnapshot(env));
          if (!config.available) return json({ error: "push_unavailable" }, 503);
          if (ALERT_KINDS.some((kind) => body.preferences[kind] && !config.alertAvailability[kind])) return json({ error: "alert_unavailable" }, 409);
          const saved = await enrollPush(env, body.subscription, body.preferences, now);
          return saved ? json({ subscribed: true, preferences: body.preferences }) : json({ error: "device_limit" }, 409);
        }
        if (!noUnknownKeys(body, ["endpoint"]) || !validPushEndpoint(body.endpoint)) return json({ error: "invalid_subscription" }, 400);
        if (path === "/api/push/subscription" && request.method === "DELETE") {
          await removePush(env, body.endpoint); return json({ subscribed: false });
        }
        if (path === "/api/push/lookup" && request.method === "POST") return json(await lookupPush(env, body.endpoint, now));
        if (path === "/api/push/test" && request.method === "POST") {
          const result = await testPush(env, body.endpoint, now);
          return json(result, result.status === "sent" ? 200 : result.status === "not_ready" ? 429 : 503);
        }
        return json({ error: "not_found" }, 404);
      } catch { return json({ error: "push_unavailable" }, 503); }
    }
    if (path.startsWith("/api/")) return json({ error: "not_found" }, 404);
    if (request.method !== "GET" && request.method !== "HEAD") return plain("Method not allowed", 405, { Allow: "GET, HEAD" });
    const response = staticAsset(path);
    if (request.method === "HEAD") return new Response(null, { status: response.status, headers: response.headers });
    return response;
  },
};
