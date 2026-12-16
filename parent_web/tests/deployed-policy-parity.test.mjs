import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import worker from '../worker.mjs';
import { readerSnapshot, validateSnapshot } from '../snapshot.mjs';

const T = Date.parse('2026-10-19T12:00:00Z');
const iso = (ms = 0) => new Date(T + ms).toISOString();
const empty = { state: 'waiting', updatedAt: null, expiresAt: null, arrival: null, assumedDepartureAt: null, basis: 'none', notice: 'not_started' };
function fixture() {
  return { schemaVersion: 1, generatedAt: iso(), serviceDate: '2026-10-19', timezoneOffsetMinutes: -300, selectedDirection: 'toSchool', trips: {
    toSchool: { state: 'conditional', updatedAt: iso(), expiresAt: iso(600_000), arrival: { pointAt: iso(1_200_000), lowAt: iso(1_140_000), highAt: iso(1_260_000), target: 'near_stop', provisional: true }, assumedDepartureAt: iso(300_000), basis: 'traffic_scenario', notice: null },
    fromSchool: { ...empty },
  } };
}
function recovery() {
  const snapshot = fixture();
  snapshot.trips.toSchool = { ...empty, state: 'arrived', updatedAt: iso() };
  snapshot.vehicleObservation = { schemaVersion: 1, serviceDate: snapshot.serviceDate, direction: 'toSchool', mode: 'verified_vehicle_recovery', assignmentConfirmed: false, assignmentVerifiedAt: iso(), updatedAt: iso(), sourceFixAt: iso(), expiresAt: iso(180_000), gpsAgeSeconds: 0, straightLineMiles: 1, state: 'fresh', reason: 'assignment_unconfirmed' };
  return snapshot;
}
async function storedStatus(snapshot) {
  const code = 'synthetic-parity-code';
  const env = { ACCESS_CODE_HASH: createHash('sha256').update(code).digest('hex'), PUBLISH_SECRET: 'synthetic-parity-publisher-secret-long-value', BUCKET: { async get() { return { json: async () => structuredClone(snapshot) }; } } };
  const login = await worker.fetch(new Request('https://arrival.example/api/session', { method: 'POST', headers: { 'Content-Type': 'application/json', Origin: 'https://arrival.example' }, body: JSON.stringify({ code }) }), env, {});
  assert.equal(login.status, 200);
  const response = await worker.fetch(new Request('https://arrival.example/api/status', { headers: { Cookie: login.headers.get('Set-Cookie').split(';')[0] } }), env, {});
  assert.equal(response.status, 200);
  return response.json();
}

test('deployed root freshness keeps 90s/300s inclusively; 300s+1 expires without renewing forecast clocks', () => {
  const snapshot = fixture();
  assert.equal(validateSnapshot(snapshot, T), true);
  for (const age of [90_000, 90_001, 299_999, 300_000, 300_001]) {
    const result = readerSnapshot(snapshot, T + age);
    assert.equal(result.stale, age > 300_000);
    assert.equal(result.trips.toSchool.state, age > 300_000 ? 'stale' : 'conditional');
    assert.equal(result.trips.toSchool.updatedAt, iso());
    assert.equal(result.trips.toSchool.expiresAt, iso(600_000));
  }
});

test('deployed range remains uncertain after point; high boundary or independent trip expiry ends it', () => {
  const snapshot = fixture();
  snapshot.trips.toSchool.arrival = { pointAt: iso(120_000), lowAt: iso(60_000), highAt: iso(240_000), target: 'near_stop', provisional: true };
  for (const at of [119_999, 120_000, 120_001, 239_999, 240_000]) {
    const trip = readerSnapshot(snapshot, T + at).trips.toSchool;
    assert.equal(trip.state, at < 240_000 ? 'conditional' : 'stale');
    if (at === 240_000) assert.equal(trip.notice, 'arrival_unknown');
  }
  snapshot.trips.toSchool.arrival.highAt = null;
  assert.equal(readerSnapshot(snapshot, T + 120_000).trips.toSchool.notice, 'arrival_unknown');
  snapshot.trips.toSchool.arrival.highAt = iso(240_000);
  snapshot.trips.toSchool.expiresAt = iso(100_000);
  assert.equal(readerSnapshot(snapshot, T + 99_999).trips.toSchool.state, 'conditional');
  assert.equal(readerSnapshot(snapshot, T + 100_000).trips.toSchool.notice, 'no_live_update');
});

test('stored receipt validation preserves terminal trip while expiring recovery at its own boundary', async (t) => {
  let now = T;
  t.mock.method(Date, 'now', () => now);
  const snapshot = recovery();
  for (const at of [179_999, 180_000, 180_001, 300_001]) {
    now = T + at;
    const result = await storedStatus(snapshot);
    assert.equal(result.available, true);
    assert.equal(result.trips.toSchool.state, 'arrived');
    assert.equal(Object.hasOwn(result, 'vehicleObservation'), at < 180_000);
    assert.equal(result.stale, at > 300_000);
  }
  now = T + 86_400_000;
  const nextDay = await storedStatus(snapshot);
  assert.equal(nextDay.trips.toSchool.state, 'stale');
  assert.equal(nextDay.trips.toSchool.updatedAt, null);
  assert.equal(Object.hasOwn(nextDay, 'vehicleObservation'), false);
});

test('receipt clock cannot admit future, malformed, private or invalid recovery fields', async (t) => {
  t.mock.method(Date, 'now', () => T);
  const mutations = [
    (s) => { s.generatedAt = iso(30_001); },
    (s) => { s.generatedAt = 'invalid'; },
    (s) => { s.privateIdentifier = 'synthetic-private-field'; },
    (s) => { s.vehicleObservation.expiresAt = iso(180_001); },
    (s) => { s.vehicleObservation.sourceFixAt = iso(1); },
  ];
  for (const mutate of mutations) {
    const snapshot = recovery(); mutate(snapshot);
    assert.equal((await storedStatus(snapshot)).available, false);
  }
  const future = recovery(); future.generatedAt = iso(30_000);
  assert.equal((await storedStatus(future)).available, true);
});

test('stored path still applies current ETA expiry when receipt and recovery were valid', async (t) => {
  t.mock.method(Date, 'now', () => T + 100_000);
  const snapshot = fixture(); snapshot.trips.toSchool.expiresAt = iso(100_000);
  const result = await storedStatus(snapshot);
  assert.equal(result.available, true);
  assert.equal(result.stale, false);
  assert.equal(result.trips.toSchool.state, 'stale');
  assert.equal(result.trips.toSchool.notice, 'no_live_update');
});
