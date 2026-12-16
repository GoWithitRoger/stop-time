import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
import { runInNewContext } from 'node:vm';
import { enrollPush, acceptPushEvents, drainPushDeliveries, ensurePushKey } from '../push.mjs';

const files = Object.fromEntries(await Promise.all(['index.html', 'change-code.html', 'change-code.js', 'change-code.css', 'styles.css', 'manifest.webmanifest', 'sw.js'].map(async (name) => [name, await readFile(new URL(`../public/${name}`, import.meta.url), 'utf8')])));
globalThis.__STATIC_ASSETS__ = Object.fromEntries(Object.entries(files).map(([name, body]) => [`/${name}`, { body, type: name.endsWith('.html') ? 'text/html; charset=utf-8' : 'text/plain; charset=utf-8' }]));
const { default: worker } = await import('../worker.mjs');
const migrations = await Promise.all(['0000_push_alerts.sql', '0001_viewer_access_reset.sql', '0002_scheduled_reminders.sql'].map((name) => readFile(new URL(`../drizzle/${name}`, import.meta.url), 'utf8')));
const hash = (value) => createHash('sha256').update(value).digest('hex');
const CODE = 'synthetic original shared phrase';
const NEW_CODE = '  Synthetic new shared phrase  ';
const SECRET = 'synthetic-publisher-secret-for-reset-tests-only';
const ORIGIN = 'https://arrival.example';
const preferences = { afternoon_school_departure: true, morning_previous_stop_arrival: false, morning_previous_stop_departure: false };

function database() {
  const sqlite = new DatabaseSync(':memory:');
  sqlite.exec('PRAGMA foreign_keys = ON');
  for (const migration of migrations) sqlite.exec(migration);
  const binding = { sqlite, failBatch: false, afterRead: null };
  const statement = (sql, values = []) => ({
    bind(...args) { return statement(sql, args); },
    async first() { const row = sqlite.prepare(sql).get(...values) ?? null; binding.afterRead?.(sql); return row; },
    async all() { return { success: true, results: sqlite.prepare(sql).all(...values) }; },
    execute() { const result = sqlite.prepare(sql).run(...values); return { success: true, results: [], meta: { changes: Number(result.changes) } }; },
    async run() { return this.execute(); },
  });
  binding.prepare = (sql) => statement(sql);
  binding.batch = async (statements) => {
    sqlite.exec('BEGIN');
    try {
      const out = statements.map((item, index) => {
        if (binding.failBatch && index === 1) throw new Error('synthetic storage failure');
        return item.execute();
      });
      sqlite.exec('COMMIT');
      return out;
    } catch (error) { sqlite.exec('ROLLBACK'); throw error; }
  };
  return binding;
}
function environment() { return { DB: database(), ACCESS_CODE_HASH: hash(CODE), PUBLISH_SECRET: SECRET }; }
async function request(env, path, { method = 'GET', headers = {}, body } = {}) {
  return worker.fetch(new Request(`${ORIGIN}${path}`, { method, headers, ...(body === undefined ? {} : { body: JSON.stringify(body) }) }), env, {});
}
async function login(env, code = CODE) {
  const response = await request(env, '/api/session', { method: 'POST', headers: { 'Content-Type': 'application/json', Origin: ORIGIN }, body: { code } });
  return { response, cookie: response.headers.get('Set-Cookie')?.split(';')[0] };
}
async function issue(env, headers = {}) {
  return request(env, '/api/access-reset-link', { method: 'POST', headers: { Authorization: `Bearer ${SECRET}`, ...headers } });
}
async function token(env) {
  const response = await issue(env);
  assert.equal(response.status, 200);
  return new URL((await response.json()).url).hash.slice(1);
}
async function reset(env, value, code = NEW_CODE, confirmCode = code, extra = {}) {
  return request(env, '/api/access-reset', { method: 'POST', headers: { Origin: ORIGIN, 'Content-Type': 'application/json', ...extra.headers }, body: { token: value, code, confirmCode, ...extra.body } });
}
function access(env) { return env.DB.sqlite.prepare('SELECT * FROM viewer_access WHERE id = 1').get(); }
async function enroll(env, now, suffix = 'Synthetic_device') {
  const subscription = { endpoint: `https://fcm.googleapis.com/fcm/send/${suffix}`, expirationTime: null, keys: { p256dh: 'synthetic-key', auth: 'synthetic-auth' } };
  assert.equal(await enrollPush(env, subscription, preferences, now), true);
  return subscription;
}

test('only the existing publisher bearer can issue links; viewer cookies and codes cannot', async () => {
  const env = environment();
  const { cookie } = await login(env);
  for (const headers of [{}, { Cookie: cookie }, { Authorization: 'Bearer synthetic-wrong-secret' }]) {
    const response = await request(env, '/api/access-reset-link', { method: 'POST', headers, body: { code: CODE } });
    assert.equal(response.status, 401);
  }
  assert.equal(access(env), undefined);
  assert.equal((await issue(env, { Origin: 'https://evil.example' })).status, 403);
  assert.equal((await request(env, '/api/access-reset-link')).status, 404);
  assert.equal((await issue({ ...env, DB: undefined })).status, 503);
});

test('issuing and visiting a fragment link leaves the current code and sessions unchanged', async () => {
  const env = environment();
  const { cookie } = await login(env);
  const before = Date.now();
  const response = await issue(env);
  const data = await response.json();
  const url = new URL(data.url), value = url.hash.slice(1), row = access(env);
  assert.equal(url.origin, ORIGIN);
  assert.equal(url.pathname, '/change-code');
  assert.equal(url.search, '');
  assert.match(value, /^[A-Za-z0-9_-]{43}$/);
  assert.equal(row.reset_token_hash, hash(value));
  assert.equal(row.code_hash, null);
  assert.equal(row.reset_expires_at - row.updated_at, 20 * 60_000);
  assert.ok(Date.parse(data.expiresAt) >= before + 20 * 60_000);
  assert.equal(response.headers.get('Cache-Control'), 'no-store');
  assert.equal(response.headers.get('Referrer-Policy'), 'same-origin');
  assert.equal(JSON.stringify(row).includes(value), false);
  const page = await request(env, '/change-code');
  assert.equal(page.status, 200);
  assert.equal(page.headers.get('Cache-Control'), 'no-store');
  assert.equal(page.headers.get('Referrer-Policy'), 'same-origin');
  assert.equal(page.headers.get('X-Frame-Options'), 'DENY');
  assert.equal(await page.text(), files['change-code.html']);
  assert.deepEqual(access(env), row);
  assert.equal((await request(env, '/api/status', { headers: { Cookie: cookie } })).status, 200);
});

test('a newly issued link invalidates the previous link without changing the active code', async () => {
  const env = environment(), first = await token(env), second = await token(env);
  assert.notEqual(first, second);
  assert.equal((await reset(env, first)).status, 410);
  assert.equal(access(env).code_hash, null);
  assert.equal((await login(env)).response.status, 200);
  assert.equal((await reset(env, second)).status, 200);
});

test('confirmation, length, unknown-field and cross-origin failures preserve the one-use link', async () => {
  const env = environment(), value = await token(env), original = access(env);
  for (const args of [[NEW_CODE, 'different confirmed phrase'], ['short', 'short'], ['x'.repeat(257), 'x'.repeat(257)]]) {
    assert.equal((await reset(env, value, ...args)).status, 400);
    assert.deepEqual(access(env), original);
  }
  assert.equal((await reset(env, value, NEW_CODE, NEW_CODE, { body: { surprise: true } })).status, 400);
  assert.equal((await reset(env, value, NEW_CODE, NEW_CODE, { headers: { Origin: 'https://evil.example' } })).status, 403);
  assert.deepEqual(access(env), original);
  assert.equal((await reset(env, value)).status, 200);
});

test('bogus and expired tokens cannot be used as a current-code validity oracle', async () => {
  const env = environment(), value = await token(env), bogus = 'z'.repeat(43);
  for (const code of [CODE, NEW_CODE]) {
    const response = await reset(env, bogus, code);
    assert.equal(response.status, 410);
    assert.deepEqual(await response.json(), { error: 'invalid_link' });
  }
  const realNow = Date.now;
  try {
    Date.now = () => access(env).reset_expires_at;
    for (const code of [CODE, NEW_CODE]) {
      const response = await reset(env, value, code);
      assert.equal(response.status, 410);
      assert.deepEqual(await response.json(), { error: 'invalid_link' });
    }
    assert.equal(access(env).code_hash, null);
    assert.equal(access(env).reset_token_hash, hash(value));
  } finally { Date.now = realNow; }
});

test('a valid link rejects an unchanged code without consuming the link', async () => {
  const env = environment(), value = await token(env), original = access(env);
  const response = await reset(env, value, CODE);
  assert.equal(response.status, 400);
  assert.deepEqual(await response.json(), { error: 'unchanged_code' });
  assert.deepEqual(access(env), original);
  assert.equal((await reset(env, value)).status, 200);
});

test('one successful user submission stores only the exact hash and revokes old sessions and alerts', async () => {
  const env = { ...environment(), PUSH_ENABLED: 'true', PUSH_SUBJECT: `${ORIGIN}/` }, now = Date.now();
  const { cookie: oldCookie } = await login(env);
  await enroll(env, now - 2000);
  await acceptPushEvents(env, [{ id: hash('synthetic-event'), kind: 'afternoon_school_departure', observedAt: new Date(now - 1000).toISOString(), expiresAt: new Date(now + 60000).toISOString() }], now);
  assert.equal(env.DB.sqlite.prepare('SELECT COUNT(*) AS n FROM push_deliveries').get().n, 1);
  const value = await token(env), response = await reset(env, value);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { changed: true });
  assert.match(response.headers.get('Set-Cookie'), /Max-Age=0/);
  assert.equal(access(env).code_hash, hash(NEW_CODE));
  assert.equal(access(env).reset_token_hash, null);
  assert.equal(access(env).reset_expires_at, null);
  assert.equal(JSON.stringify(access(env)).includes(NEW_CODE), false);
  assert.equal(env.DB.sqlite.prepare('SELECT COUNT(*) AS n FROM push_subscriptions').get().n, 0);
  assert.equal(env.DB.sqlite.prepare('SELECT COUNT(*) AS n FROM push_deliveries').get().n, 0);
  for (const path of ['/api/status', '/api/push/config']) assert.equal((await request(env, path, { headers: { Cookie: oldCookie } })).status, 401);
  assert.equal((await login(env, CODE)).response.status, 401);
  assert.equal((await login(env, NEW_CODE.trim())).response.status, 401);
  const { response: newLogin, cookie: newCookie } = await login(env, NEW_CODE);
  assert.equal(newLogin.status, 200);
  assert.equal((await request(env, '/api/status', { headers: { Cookie: newCookie } })).status, 200);
  assert.equal((await reset(env, value, 'another synthetic new phrase')).status, 410);
  const next = await token(env);
  assert.equal(access(env).code_hash, hash(NEW_CODE));
  assert.equal((await login(env, NEW_CODE)).response.status, 200);
  assert.equal((await reset(env, next, 'A third synthetic shared phrase')).status, 200);
});

test('concurrent submissions consume one token exactly once', async () => {
  const env = environment(), value = await token(env), alternative = 'Another synthetic shared phrase';
  const responses = await Promise.all([reset(env, value), reset(env, value, alternative)]);
  assert.deepEqual(responses.map((response) => response.status).sort(), [200, 410]);
  assert.ok([hash(NEW_CODE), hash(alternative)].includes(access(env).code_hash));
  assert.equal(access(env).reset_token_hash, null);
});

test('a failed database transaction preserves both the old code and enrolled alerts', async () => {
  const env = environment(), now = Date.now();
  await enroll(env, now);
  const value = await token(env), original = access(env);
  env.DB.failBatch = true;
  const response = await reset(env, value);
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), { error: 'unavailable' });
  assert.deepEqual(access(env), original);
  assert.equal(env.DB.sqlite.prepare('SELECT COUNT(*) AS n FROM push_subscriptions').get().n, 1);
  assert.equal((await login(env)).response.status, 200);
  env.DB.failBatch = false;
  assert.equal((await reset(env, value)).status, 200);
});

test('access-storage failure never falls back to the old deployment code', async () => {
  const env = environment(), value = await token(env);
  await reset(env, value);
  const broken = { ...env, DB: { prepare() { throw new Error('synthetic read failure'); } } };
  assert.equal((await login(broken, CODE)).response.status, 503);
  assert.equal((await login(broken, NEW_CODE)).response.status, 503);
  assert.equal((await request(broken, '/api/status')).status, 503);
  assert.equal((await request(broken, '/api/push/config')).status, 503);
});

test('stale in-flight publisher generations cannot erase new opt-ins or restore old opt-ins', async () => {
  const env = { ...environment(), PUSH_ENABLED: 'true', PUSH_SUBJECT: `${ORIGIN}/` }, value = await token(env), now = Date.now();
  await reset(env, value);
  const active = { ...env, ACCESS_CODE_HASH: hash(NEW_CODE) };
  const current = await enroll(active, now);
  await acceptPushEvents(env, [], now);
  assert.equal(env.DB.sqlite.prepare('SELECT generation FROM push_subscriptions').get().generation, hash(NEW_CODE));
  assert.equal(await enrollPush(env, { ...current, endpoint: 'https://fcm.googleapis.com/fcm/send/Old_session' }, preferences, now), false);
  assert.equal(env.DB.sqlite.prepare('SELECT COUNT(*) AS n FROM push_subscriptions').get().n, 1);
});

test('a reset during push encryption stops a previously loaded subscription from sending', async () => {
  const env = { ...environment(), PUSH_ENABLED: 'true', PUSH_SUBJECT: `${ORIGIN}/` }, now = Date.now();
  await ensurePushKey(env, now);
  const { webcrypto } = await import('node:crypto');
  const pair = await webcrypto.subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, true, ['deriveBits']);
  await enrollPush(env, { endpoint: 'https://fcm.googleapis.com/fcm/send/In_flight', expirationTime: null, keys: { p256dh: Buffer.from(await webcrypto.subtle.exportKey('raw', pair.publicKey)).toString('base64url'), auth: Buffer.alloc(16, 1).toString('base64url') } }, preferences, now - 2000);
  await acceptPushEvents(env, [{ id: hash('synthetic-in-flight-event'), kind: 'afternoon_school_departure', observedAt: new Date(now - 1000).toISOString(), expiresAt: new Date(now + 60000).toISOString() }], now);
  env.DB.afterRead = (sql) => {
    if (sql === 'SELECT public_key, private_key FROM push_keys WHERE id = 1') {
      env.DB.sqlite.prepare('INSERT INTO viewer_access (id, code_hash, updated_at) VALUES (1, ?, ?)').run(hash(NEW_CODE), now);
      env.DB.sqlite.exec('DELETE FROM push_subscriptions');
    }
  };
  let sends = 0;
  await drainPushDeliveries(env, now, async () => { sends++; return new Response(null, { status: 201 }); });
  assert.equal(sends, 0);
});

test('the default parent page/PWA stay unchanged and publisher payload compatibility survives a reset', async () => {
  const env = environment(), objects = new Map();
  env.BUCKET = { async get(key) { return objects.has(key) ? { json: async () => JSON.parse(objects.get(key)) } : null; }, async put(key, value) { objects.set(key, value); } };
  const initialPage = await (await request(env, '/')).text();
  assert.equal(initialPage, files['index.html']);
  assert.doesNotMatch(initialPage, /change-code|access-reset|reset-token/);
  assert.doesNotMatch(files['sw.js'], /addEventListener\(['"]fetch|caches\./);
  await reset(env, await token(env));
  assert.equal(await (await request(env, '/')).text(), initialPage);
  for (const path of ['/manifest.webmanifest', '/sw.js']) assert.equal(await (await request(env, path)).text(), files[path.slice(1)]);
  const at = new Date().toISOString(), trip = { state: 'waiting', updatedAt: null, expiresAt: null, arrival: null, assumedDepartureAt: null, basis: 'none', notice: null };
  const snapshot = { schemaVersion: 1, generatedAt: at, serviceDate: at.slice(0, 10), timezoneOffsetMinutes: 0, selectedDirection: 'toSchool', trips: { toSchool: trip, fromSchool: { ...trip } } };
  const headers = { Authorization: `Bearer ${SECRET}`, 'Content-Type': 'application/json' };
  assert.equal((await request(env, '/api/publish', { method: 'POST', headers, body: snapshot })).status, 204);
  const envelope = await request(env, '/api/publish', { method: 'POST', headers, body: { snapshot, events: [] } });
  assert.equal(envelope.status, 200);
  assert.deepEqual(await envelope.json(), { acceptedEventIds: [] });
});

test('reset form strips the fragment, never persists secrets, and submits only in response to the user', async () => {
  const nodes = Object.fromEntries(['reset-form', 'new-code', 'confirm-code', 'reset-submit', 'reset-error', 'reset-status'].map((id) => [id, { value: '', textContent: '', hidden: id === 'reset-form', disabled: false, listeners: {}, addEventListener(name, callback) { this.listeners[name] = callback; }, reset() { nodes['new-code'].value = ''; nodes['confirm-code'].value = ''; } }]));
  let call = null, stripped = null;
  runInNewContext(files['change-code.js'], {
    document: { getElementById(id) { return nodes[id]; } },
    location: { hash: `#${'a'.repeat(43)}`, pathname: '/change-code' },
    history: { replaceState(state, title, path) { stripped = path; } },
    async fetch(path, options) { call = { path, options }; return { ok: true, status: 200, async json() { return { changed: true }; } }; },
    localStorage: { setItem() { throw new Error('must not persist'); }, getItem() { throw new Error('must not persist'); } },
    sessionStorage: { setItem() { throw new Error('must not persist'); }, getItem() { throw new Error('must not persist'); } },
  });
  assert.equal(stripped, '/change-code');
  assert.equal(nodes['reset-form'].hidden, false);
  assert.equal(call, null);
  nodes['new-code'].value = NEW_CODE;
  nodes['confirm-code'].value = 'different phrase';
  await nodes['reset-form'].listeners.submit({ preventDefault() {} });
  assert.equal(call, null);
  assert.match(nodes['reset-error'].textContent, /don’t match/);
  nodes['confirm-code'].value = NEW_CODE;
  await nodes['reset-form'].listeners.submit({ preventDefault() {} });
  assert.equal(call.path, '/api/access-reset');
  assert.equal(call.options.cache, 'no-store');
  assert.equal(call.options.referrerPolicy, 'no-referrer');
  assert.deepEqual(JSON.parse(call.options.body), { token: 'a'.repeat(43), code: NEW_CODE, confirmCode: NEW_CODE });
  assert.equal(nodes['new-code'].value, '');
  assert.equal(nodes['confirm-code'].value, '');
  assert.equal(nodes['reset-form'].hidden, true);
  assert.match(nodes['reset-status'].textContent, /shared code has changed/);
  assert.match(files['change-code.html'], /name="username" autocomplete="username" value="Bus arrival"/);
  assert.equal((files['change-code.html'].match(/autocomplete="new-password"/g) || []).length, 2);
  assert.doesNotMatch(files['change-code.html'], /name="code"[^>]*value=/);
  assert.match(files['change-code.html'], /Changing the code signs everyone out\.[\s\S]*re-enable alerts[\s\S]*type="submit"/);
});
