import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createHash, webcrypto } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';

const files = Object.fromEntries(await Promise.all(['index.html', 'setup.html', 'setup.js', 'styles.css'].map(async (name) => [name, await readFile(new URL(`../public/${name}`, import.meta.url), 'utf8')])));
globalThis.__STATIC_ASSETS__ = Object.fromEntries(Object.entries(files).map(([name, body]) => [`/${name}`, { body, type: name.endsWith('.html') ? 'text/html; charset=utf-8' : 'text/plain; charset=utf-8' }]));
const { default: worker } = await import('../worker.mjs');
const migrations = await Promise.all(['0000_push_alerts.sql', '0001_viewer_access_reset.sql', '0002_scheduled_reminders.sql', '0003_latest_snapshot.sql', '0004_setup_enrollment.sql'].map((name) => readFile(new URL(`../drizzle/${name}`, import.meta.url), 'utf8')));
const hash = (value) => createHash('sha256').update(value).digest('hex');
const SECRET = 'synthetic-publisher-secret-for-setup-tests-only';
const ORIGIN = 'https://arrival.example';
const b64 = (bytes) => Buffer.from(bytes).toString('base64');

async function spki(bits) {
  const pair = await webcrypto.subtle.generateKey({ name: 'RSA-OAEP', modulusLength: bits, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' }, true, ['encrypt', 'decrypt']);
  return { pair, publicKey: b64(await webcrypto.subtle.exportKey('spki', pair.publicKey)) };
}
const big = await spki(4096);
const small = await spki(2048);

function database() {
  const sqlite = new DatabaseSync(':memory:');
  for (const migration of migrations) sqlite.exec(migration);
  const statement = (sql, values = []) => ({
    bind(...args) { return statement(sql, args); },
    async first() { return sqlite.prepare(sql).get(...values) ?? null; },
    async run() { const result = sqlite.prepare(sql).run(...values); return { success: true, results: [], meta: { changes: Number(result.changes) } }; },
  });
  return { sqlite, prepare: (sql) => statement(sql) };
}
const environment = () => ({ DB: database(), PUBLISH_SECRET: SECRET });
const bearer = { Authorization: `Bearer ${SECRET}` };
async function post(env, path, body = {}, headers = {}) {
  return worker.fetch(new Request(`${ORIGIN}${path}`, { method: 'POST', headers: { 'Content-Type': 'application/json', ...headers }, body: JSON.stringify(body) }), env, {});
}
const row = (env) => env.DB.sqlite.prepare('SELECT * FROM setup_enrollment WHERE id = 1').get();
async function link(env, publicKey = big.publicKey) {
  const response = await post(env, '/api/setup-link', { publicKey }, bearer);
  assert.equal(response.status, 200);
  return new URL((await response.json()).url).hash.slice(1);
}
const cipher = (fill = 1, length = 512) => b64(new Uint8Array(length).fill(fill));
const submit = (env, token, ciphertext = cipher()) => post(env, '/api/setup/submit', { token, ciphertext });
const claim = (env) => post(env, '/api/setup/claim', {}, bearer);
const result = (env, status) => post(env, '/api/setup/result', { status }, bearer);
async function at(time, action) {
  const realNow = Date.now;
  Date.now = () => time;
  try { return await action(); } finally { Date.now = realNow; }
}
async function fullCycle(env, token, status, fill = 1) {
  assert.equal((await submit(env, token, cipher(fill))).status, 200);
  assert.equal((await (await claim(env)).json()).ciphertext, cipher(fill));
  assert.equal((await result(env, status)).status, 200);
}

test('only the publisher bearer can issue, claim or post a result', async () => {
  const env = environment();
  for (const headers of [{}, { Authorization: 'Bearer synthetic-wrong-secret' }]) {
    assert.equal((await post(env, '/api/setup-link', { publicKey: big.publicKey }, headers)).status, 401);
    assert.equal((await post(env, '/api/setup/claim', {}, headers)).status, 401);
  }
  assert.equal(row(env), undefined);
  const token = await link(env);
  await submit(env, token);
  for (const headers of [{}, { Authorization: 'Bearer synthetic-wrong-secret' }]) {
    assert.equal((await post(env, '/api/setup/claim', {}, headers)).status, 401);
    assert.equal((await post(env, '/api/setup/result', { status: 'connected' }, headers)).status, 401);
  }
  assert.equal(row(env).status, 'submitted');
  assert.notEqual(row(env).ciphertext, null);
});

test('issuing returns a fragment URL, stores only the token hash, and replaces an earlier link', async () => {
  const env = environment();
  const before = Date.now();
  const response = await post(env, '/api/setup-link', { publicKey: big.publicKey }, bearer);
  const data = await response.json(), url = new URL(data.url), first = url.hash.slice(1);
  assert.equal(url.origin + url.pathname + url.search, `${ORIGIN}/setup`);
  assert.match(first, /^[A-Za-z0-9_-]{43}$/);
  assert.equal(row(env).token_hash, hash(first));
  assert.equal(JSON.stringify(row(env)).includes(first), false);
  assert.equal(row(env).expires_at - row(env).status_changed_at, 24 * 3600_000);
  assert.ok(Date.parse(data.expiresAt) >= before + 24 * 3600_000);
  await submit(env, first);
  const second = await link(env);
  assert.notEqual(first, second);
  assert.equal(row(env).ciphertext, null);
  assert.equal(row(env).attempts, 0);
  assert.equal(row(env).status, 'waiting');
  assert.equal((await post(env, '/api/setup/key', { token: first })).status, 410);
  assert.equal((await post(env, '/api/setup/key', { token: second })).status, 200);
});

test('a malformed, wrong-type or too-small public key is rejected without changing state', async () => {
  const env = environment(), token = await link(env), original = row(env);
  const ecdsa = b64(await webcrypto.subtle.exportKey('spki', (await webcrypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, true, ['sign'])).publicKey));
  for (const publicKey of [small.publicKey, 'not base64!', '', ecdsa, b64(new Uint8Array(300)), 42]) {
    assert.equal((await post(env, '/api/setup-link', { publicKey }, bearer)).status, 400);
  }
  assert.equal((await post(env, '/api/setup-link', { publicKey: big.publicKey, extra: 1 }, bearer)).status, 400);
  assert.deepEqual(row(env), original);
  assert.equal((await post(env, '/api/setup/key', { token })).status, 200);
});

test('key returns the public key, status and attempts left; unknown tokens are 410', async () => {
  const env = environment(), token = await link(env);
  const response = await post(env, '/api/setup/key', { token });
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { publicKey: big.publicKey, status: 'waiting', attemptsLeft: 5 });
  for (const bad of ['z'.repeat(43), 'short', 7]) assert.equal((await post(env, '/api/setup/key', { token: bad })).status, 410);
  for (const path of ['/api/setup/key', '/api/setup/status']) assert.equal((await post(env, path, {})).status, 400);
});

test('an expired link is 410 everywhere and its ciphertext is nulled on access', async () => {
  const env = environment(), token = await link(env);
  await submit(env, token);
  const expiry = row(env).expires_at;
  assert.notEqual(row(env).ciphertext, null);
  await at(expiry, async () => {
    for (const path of ['/api/setup/key', '/api/setup/status']) assert.equal((await post(env, path, { token })).status, 410);
    assert.equal((await submit(env, token)).status, 410);
  });
  assert.equal(row(env).ciphertext, null);
  // Claim also purges, and reports that the link expired rather than handing out data.
  const other = environment(), t2 = await link(other);
  await submit(other, t2);
  const claimed = await at(row(other).expires_at, async () => (await claim(other)).json());
  assert.deepEqual({ ...claimed, expiresAt: typeof claimed.expiresAt }, { ciphertext: null, status: 'expired', expiresAt: 'string' });
  assert.equal(row(other).ciphertext, null);
});

test('submit stores ciphertext, counts an attempt, and a second submit while in progress is 409', async () => {
  const env = environment(), token = await link(env);
  const response = await submit(env, token, cipher(3));
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { status: 'submitted' });
  assert.equal(row(env).ciphertext, cipher(3));
  assert.equal(row(env).attempts, 1);
  const again = await submit(env, token, cipher(4));
  assert.equal(again.status, 409);
  assert.deepEqual(await again.json(), { error: 'in_progress' });
  assert.equal(row(env).ciphertext, cipher(3));
  assert.equal(row(env).attempts, 1);
  await claim(env);
  assert.equal((await submit(env, token, cipher(5))).status, 409, 'fresh checking is also in progress');
});

test('malformed ciphertext is rejected before anything is stored', async () => {
  const env = environment(), token = await link(env);
  for (const ciphertext of [cipher(1, 383), cipher(1, 513), 'not base64!', '', '====', 12, null]) {
    assert.equal((await submit(env, token, ciphertext)).status, 400);
  }
  assert.equal((await post(env, '/api/setup/submit', { token, ciphertext: cipher(), extra: 1 })).status, 400);
  assert.equal((await submit(env, token, cipher(1, 384))).status, 200);
  assert.equal(row(env).attempts, 1);
});

test('the sixth submission is 429', async () => {
  const env = environment(), token = await link(env);
  for (let i = 1; i <= 5; i += 1) await fullCycle(env, token, 'wrong_login', i);
  assert.equal(row(env).attempts, 5);
  assert.deepEqual(await (await post(env, '/api/setup/status', { token })).json(), { status: 'wrong_login', attemptsLeft: 0 });
  const response = await submit(env, token);
  assert.equal(response.status, 429);
  assert.deepEqual(await response.json(), { error: 'too_many_attempts' });
  assert.equal(row(env).ciphertext, null);
});

test('claim returns the ciphertext exactly once and removes it from storage', async () => {
  const env = environment(), token = await link(env);
  const empty = await (await claim(env)).json();
  assert.deepEqual({ ciphertext: empty.ciphertext, status: empty.status }, { ciphertext: null, status: 'waiting' });
  await submit(env, token, cipher(9));
  const first = await (await claim(env)).json();
  assert.equal(first.ciphertext, cipher(9));
  assert.ok(Date.parse(first.expiresAt) > Date.now());
  assert.equal(row(env).ciphertext, null);
  assert.equal(row(env).status, 'checking');
  const second = await (await claim(env)).json();
  assert.equal(second.ciphertext, null);
  assert.equal(second.status, 'checking');
  assert.equal(JSON.stringify(env.DB.sqlite.prepare('SELECT * FROM setup_enrollment').all()).includes(cipher(9)), false);
  const none = await (await claim(environment())).json();
  assert.deepEqual(none, { ciphertext: null, status: 'none', expiresAt: null });
});

test('concurrent claims hand the ciphertext to exactly one caller', async () => {
  const env = environment(), token = await link(env);
  await submit(env, token, cipher(6));
  const bodies = await Promise.all([claim(env), claim(env), claim(env)].map(async (pending) => (await pending).json()));
  assert.equal(bodies.filter((body) => body.ciphertext === cipher(6)).length, 1);
  assert.equal(bodies.filter((body) => body.ciphertext === null).length, 2);
});

test('result applies only from checking and rejects unknown statuses', async () => {
  const env = environment(), token = await link(env);
  assert.equal((await result(env, 'connected')).status, 409, 'waiting');
  await submit(env, token);
  assert.equal((await result(env, 'connected')).status, 409, 'submitted');
  await claim(env);
  for (const status of ['waiting', 'submitted', 'checking', 'bogus', '', 5]) assert.equal((await result(env, status)).status, 400);
  assert.equal((await post(env, '/api/setup/result', { status: 'connected', extra: 1 }, bearer)).status, 400);
  assert.equal(row(env).status, 'checking');
  const ok = await result(env, 'connected');
  assert.equal(ok.status, 200);
  assert.deepEqual(await ok.json(), { ok: true });
  assert.equal((await result(env, 'wrong_login')).status, 409);
  assert.equal(row(env).status, 'connected');
});

test('a failure result allows a retry', async () => {
  const env = environment(), token = await link(env);
  for (const status of ['wrong_login', 'no_approved_student', 'student_not_matched', 'try_later']) {
    await fullCycle(env, token, status);
    assert.deepEqual(await (await post(env, '/api/setup/status', { token })).json(), { status, attemptsLeft: 5 - row(env).attempts });
    assert.equal((await post(env, '/api/setup/key', { token })).status, 200);
  }
  assert.equal((await submit(env, token)).status, 200);
});

test('connected blocks key and submit but status keeps answering connected', async () => {
  const env = environment(), token = await link(env);
  await fullCycle(env, token, 'connected');
  assert.equal((await post(env, '/api/setup/key', { token })).status, 410);
  assert.equal((await submit(env, token)).status, 410);
  assert.deepEqual(await (await post(env, '/api/setup/status', { token })).json(), { status: 'connected', attemptsLeft: 4 });
  assert.equal(row(env).ciphertext, null);
  await at(row(env).expires_at, async () => assert.equal((await post(env, '/api/setup/status', { token })).status, 410));
});

test('a checking row older than five minutes is try_later and can be retried', async () => {
  const env = environment(), token = await link(env);
  await submit(env, token);
  await claim(env);
  const changed = row(env).status_changed_at;
  await at(changed + 5 * 60_000, async () => {
    assert.equal((await (await post(env, '/api/setup/status', { token })).json()).status, 'checking');
    assert.equal((await submit(env, token)).status, 409);
  });
  await at(changed + 5 * 60_000 + 1, async () => {
    assert.equal((await (await post(env, '/api/setup/status', { token })).json()).status, 'try_later');
    assert.equal((await (await post(env, '/api/setup/key', { token })).json()).status, 'try_later');
    assert.equal((await (await claim(env)).json()).status, 'try_later');
    assert.equal((await submit(env, token, cipher(2))).status, 200);
  });
  assert.equal(row(env).ciphertext, cipher(2));
  assert.equal(row(env).attempts, 2);
});

test('no token-route response contains the ciphertext or token hash', async () => {
  const env = environment(), token = await link(env), seen = [];
  const collect = async (response) => seen.push(await response.text());
  await collect(await post(env, '/api/setup/key', { token }));
  await collect(await submit(env, token, cipher(8)));
  await collect(await submit(env, token, cipher(8)));
  await collect(await post(env, '/api/setup/status', { token }));
  await collect(await post(env, '/api/setup/key', { token: 'z'.repeat(43) }));
  for (const text of seen) {
    assert.equal(text.includes(cipher(8)), false);
    assert.equal(text.includes(hash(token)), false);
    assert.equal(text.includes(token), false);
  }
});

test('/setup is served with the unchanged CSP and no-store, and the page uses no inline code', async () => {
  const env = environment();
  const page = await worker.fetch(new Request(`${ORIGIN}/setup`), env, {});
  assert.equal(page.status, 200);
  assert.equal(page.headers.get('Cache-Control'), 'no-store');
  assert.equal(page.headers.get('Content-Security-Policy'), "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'");
  assert.equal(await page.text(), files['setup.html']);
  assert.match(files['setup.html'], /<script src="\/setup\.js" defer><\/script>/);
  assert.equal(/<script(?![^>]*\ssrc=)/i.test(files['setup.html']) || /\sstyle=|\son[a-z]+=/i.test(files['setup.html']), false);
});

test('cross-origin POSTs to the link and token routes are rejected', async () => {
  const env = environment(), token = await link(env), original = row(env);
  for (const headers of [{ Origin: 'https://evil.example' }, { 'Sec-Fetch-Site': 'cross-site' }]) {
    assert.equal((await post(env, '/api/setup-link', { publicKey: big.publicKey }, { ...bearer, ...headers })).status, 403);
    for (const [path, body] of [['/api/setup/key', { token }], ['/api/setup/status', { token }], ['/api/setup/submit', { token, ciphertext: cipher() }]]) {
      assert.equal((await post(env, path, body, headers)).status, 403);
    }
  }
  assert.deepEqual(row(env), original);
});

test('end to end: the browser-side encryption is decryptable only with the private key', async () => {
  const { subtle } = webcrypto;
  const env = environment(), token = await link(env, big.publicKey);
  const { publicKey } = await (await post(env, '/api/setup/key', { token })).json();
  // Mirror public/setup.js: import SPKI, encrypt the contract JSON, base64 the result.
  const key = await subtle.importKey('spki', Buffer.from(publicKey, 'base64'), { name: 'RSA-OAEP', hash: 'SHA-256' }, false, ['encrypt']);
  const plaintext = JSON.stringify({ v: 1, email: 'parent@example.test', password: 'p@ss wörd "quoted"', student: 'Sam' });
  const encrypted = await subtle.encrypt({ name: 'RSA-OAEP' }, key, new TextEncoder().encode(plaintext));
  assert.equal((await submit(env, token, b64(encrypted))).status, 200);
  const claimed = await (await claim(env)).json();
  const decrypted = await subtle.decrypt({ name: 'RSA-OAEP' }, big.pair.privateKey, Buffer.from(claimed.ciphertext, 'base64'));
  assert.equal(new TextDecoder().decode(decrypted), plaintext);
  assert.equal(JSON.stringify(row(env)).includes('wörd'), false);
  assert.equal((await result(env, 'connected')).status, 200);
  assert.equal((await (await post(env, '/api/setup/status', { token })).json()).status, 'connected');
});
