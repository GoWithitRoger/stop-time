import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { DatabaseSync } from "node:sqlite";
import { readFile } from "node:fs/promises";

globalThis.__STATIC_ASSETS__ = {
  "/index.html": { body: "<main>Private arrival</main>", type: "text/html; charset=utf-8" },
  "/favicon.svg": { body: "<svg/>", type: "image/svg+xml" },
};
const { default: worker } = await import("../worker.mjs");
const { validateSnapshot } = await import("../snapshot.mjs");

const CODE = "synthetic-parent-access-code";
const PUBLISH_SECRET = "synthetic-publisher-secret-long-value-for-tests";
const envBase = { ACCESS_CODE_HASH: createHash("sha256").update(CODE).digest("hex"), PUBLISH_SECRET };

function bucket(initial = null) {
  const values = new Map(initial ? [["latest.json", JSON.stringify(initial)]] : []);
  return {
    values,
    async get(key) { const value = values.get(key); return value === undefined ? null : { json: async () => JSON.parse(value) }; },
    async put(key, value) { values.set(key, value); },
  };
}

function fixture(overrides = {}) {
  const at = overrides.generatedAt ? Date.parse(overrides.generatedAt) : Date.now();
  const generatedAt = new Date(at).toISOString();
  const trip = { state: "live", updatedAt: generatedAt, expiresAt: new Date(at + 60_000).toISOString(), arrival: { pointAt: new Date(at + 120_000).toISOString(), lowAt: new Date(at + 60_000).toISOString(), highAt: new Date(at + 180_000).toISOString(), target: "near_stop", provisional: false }, assumedDepartureAt: null, basis: "movement_traffic", notice: null };
  // Generate at local noon so minute-scale fixture times never cross a service-day boundary.
  const offset = (12 - new Date(at).getUTCHours()) * 60;
  const today = new Date(at + offset * 60_000).toISOString().slice(0, 10);
  return {
    schemaVersion: 1,
    generatedAt,
    serviceDate: today,
    timezoneOffsetMinutes: offset,
    selectedDirection: "toSchool",
    trips: { toSchool: structuredClone(trip), fromSchool: { ...structuredClone(trip), state: "waiting", arrival: null } },
    ...overrides,
  };
}

async function request(path, { method = "GET", headers = {}, body, env = envBase } = {}) {
  return worker.fetch(new Request(`https://arrival.example${path}`, { method, headers, ...(body === undefined ? {} : { body: typeof body === "string" ? body : JSON.stringify(body) }) }), env, {});
}

async function login(env = envBase, ip = "192.0.2.10") {
  const response = await request("/api/session", { method: "POST", headers: { "Content-Type": "application/json", Origin: "https://arrival.example", "CF-Connecting-IP": ip }, body: { code: CODE }, env });
  const cookie = response.headers.get("Set-Cookie")?.split(";")[0];
  return { response, cookie };
}

test("status requires a signed HttpOnly secure session cookie", async () => {
  const denied = await request("/api/status");
  assert.equal(denied.status, 401);
  const { response, cookie } = await login();
  assert.equal(response.status, 200);
  const setCookie = response.headers.get("Set-Cookie");
  assert.match(setCookie, /HttpOnly/);
  assert.match(setCookie, /Secure/);
  assert.match(setCookie, /SameSite=Strict/);
  const status = await request("/api/status", { headers: { Cookie: cookie } });
  assert.equal(status.status, 200);
  assert.equal((await status.json()).available, false);
});

test("responses disable caching, indexing, framing, and unsafe script/style sources", async () => {
  const response = await request("/");
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal(response.headers.get("Referrer-Policy"), "same-origin");
  assert.equal(response.headers.get("X-Robots-Tag"), "noindex, nofollow, noarchive");
  assert.equal(response.headers.get("X-Frame-Options"), "DENY");
  assert.match(response.headers.get("Content-Security-Policy"), /script-src 'self'/);
  assert.doesNotMatch(response.headers.get("Content-Security-Policy"), /unsafe-inline/);
  assert.match(await response.text(), /Private arrival/);
  const robots = await request("/robots.txt");
  assert.match(await robots.text(), /Disallow: \/\n/);
});

test("session guesses are rate limited by hashed client address without exposing submitted code", async () => {
  const ip = "198.51.100.91";
  let response;
  for (let i = 0; i < 5; i += 1) {
    response = await request("/api/session", { method: "POST", headers: { "Content-Type": "application/json", "CF-Connecting-IP": ip, Origin: "https://arrival.example" }, body: { code: `wrong-sensitive-${i}` } });
    assert.equal(response.status, 401);
  }
  response = await request("/api/session", { method: "POST", headers: { "Content-Type": "application/json", "CF-Connecting-IP": ip, Origin: "https://arrival.example" }, body: { code: CODE } });
  assert.equal(response.status, 429);
  assert.doesNotMatch(JSON.stringify(await response.json()), /wrong-sensitive/);
});

test("cross-origin browser mutations are rejected", async () => {
  const response = await request("/api/session", { method: "POST", headers: { "Content-Type": "application/json", Origin: "https://attacker.example" }, body: { code: CODE } });
  assert.equal(response.status, 403);
});

test("publisher bearer is required and only a validated allowlisted snapshot is stored", async () => {
  const store = bucket();
  const env = { ...envBase, BUCKET: store };
  const snapshot = fixture();
  const cookieLogin = await login(env);
  const cookieOnly = await request("/api/publish", { method: "POST", headers: { "Content-Type": "application/json", Cookie: cookieLogin.cookie, Origin: "https://arrival.example" }, body: snapshot, env });
  assert.equal(cookieOnly.status, 401);

  const accepted = await request("/api/publish", { method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${PUBLISH_SECRET}`, Origin: "https://arrival.example" }, body: snapshot, env });
  assert.equal(accepted.status, 204);
  const stored = JSON.parse(store.values.get("latest.json"));
  assert.deepEqual(stored, snapshot);

  const forbiddenField = fixture({ studentName: "Synthetic Student" });
  const rejected = await request("/api/publish", { method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${PUBLISH_SECRET}` }, body: forbiddenField, env });
  assert.equal(rejected.status, 400);
  assert.equal(store.values.size, 1);
});

test("snapshot validator rejects unknown fields, invalid timestamps, and reversed arrival bounds", () => {
  assert.equal(validateSnapshot(fixture()), true);
  assert.equal(validateSnapshot(fixture({ routeId: "synthetic" })), false);
  const malformed = fixture();
  malformed.trips.toSchool.arrival.lowAt = "not-a-time";
  assert.equal(validateSnapshot(malformed), false);
  const reversed = fixture();
  reversed.trips.toSchool.arrival.lowAt = new Date(Date.now() + 400_000).toISOString();
  assert.equal(validateSnapshot(reversed), false);
  const afterServiceDay = fixture();
  afterServiceDay.trips.toSchool.expiresAt = `${afterServiceDay.serviceDate}T23:59:59.999Z`;
  afterServiceDay.timezoneOffsetMinutes = 840;
  assert.equal(validateSnapshot(afterServiceDay), false);
  assert.equal(validateSnapshot(fixture({ serviceDate: "2026-02-31" })), false);
});

test("morning milestone status is optional, exact, and restricted to arrived morning trips", () => {
  const base = fixture();
  const arrived = structuredClone(base);
  arrived.trips.toSchool = { ...arrived.trips.toSchool, state: "arrived", arrival: null, expiresAt: null };
  for (const state of ["pickup_arrived", "pickup_departed", "school_arrived"]) {
    const snapshot = structuredClone(arrived);
    snapshot.trips.toSchool.morningStatus = { state, updatedAt: base.generatedAt };
    assert.equal(validateSnapshot(snapshot), true, state);
  }
  assert.equal(validateSnapshot(arrived), true, "legacy morning arrivals stay valid");

  const wrongDirection = structuredClone(arrived);
  wrongDirection.trips.fromSchool = { ...wrongDirection.trips.fromSchool, state: "arrived", arrival: null, expiresAt: null,
    morningStatus: { state: "school_arrived", updatedAt: base.generatedAt } };
  assert.equal(validateSnapshot(wrongDirection), false);
  const wrongTripState = structuredClone(arrived);
  wrongTripState.trips.toSchool.state = "live";
  wrongTripState.trips.toSchool.morningStatus = { state: "pickup_departed", updatedAt: base.generatedAt };
  assert.equal(validateSnapshot(wrongTripState), false);
  const unknownStatus = structuredClone(arrived);
  unknownStatus.trips.toSchool.morningStatus = { state: "pickup_arrived", updatedAt: base.generatedAt, stopName: "synthetic" };
  assert.equal(validateSnapshot(unknownStatus), false);
  const unknownState = structuredClone(arrived);
  unknownState.trips.toSchool.morningStatus = { state: "passing", updatedAt: base.generatedAt };
  assert.equal(validateSnapshot(unknownState), false);
  const badClock = structuredClone(arrived);
  badClock.trips.toSchool.morningStatus = { state: "school_arrived", updatedAt: "not-a-time" };
  assert.equal(validateSnapshot(badClock), false);
  const clockBeforeArrival = structuredClone(arrived);
  clockBeforeArrival.trips.toSchool.morningStatus = { state: "pickup_departed", updatedAt: new Date(Date.parse(base.generatedAt) - 1000).toISOString() };
  assert.equal(validateSnapshot(clockBeforeArrival), false);
});

test("optional original traffic clock is bounded and only belongs to used-traffic estimates",()=>{
  const legacy=fixture();assert.equal(validateSnapshot(legacy),true);
  const withClock=structuredClone(legacy);withClock.trips.toSchool.trafficCheckedAt=new Date(Date.parse(legacy.generatedAt)-15*60000).toISOString();
  assert.equal(validateSnapshot(withClock),true);
  const future=structuredClone(withClock);future.trips.toSchool.trafficCheckedAt=new Date(Date.parse(legacy.generatedAt)+1000).toISOString();assert.equal(validateSnapshot(future),false);
  const wrongBasis=structuredClone(withClock);wrongBasis.trips.toSchool.basis="movement_history";assert.equal(validateSnapshot(wrongBasis),false);
  const noEta=structuredClone(withClock);noEta.trips.toSchool.state="waiting";noEta.trips.toSchool.arrival=null;assert.equal(validateSnapshot(noEta),false);
  const malformed=structuredClone(withClock);malformed.trips.toSchool.trafficCheckedAt="private text";assert.equal(validateSnapshot(malformed),false);
});

test("weather is optional for old snapshots and accepts only fresh, bounded allowlisted context", () => {
  const legacy = fixture();
  assert.equal(validateSnapshot(legacy), true);
  const at = Date.parse(legacy.generatedAt);
  const weather = {
    toSchool: { condition: "rain", source: "observed", issuedAt: new Date(at - 20 * 60_000).toISOString(), validFrom: new Date(at - 20 * 60_000).toISOString(), validUntil: new Date(at + 50 * 60_000).toISOString() },
    fromSchool: { condition: "snow", source: "forecast", issuedAt: new Date(at - 2 * 60 * 60_000).toISOString(), validFrom: new Date(at + 30 * 60_000).toISOString(), validUntil: new Date(at + 90 * 60_000).toISOString() },
  };
  assert.equal(validateSnapshot({ ...legacy, weather }, at), true);
  assert.equal(validateSnapshot({ ...legacy, weather: { toSchool: null, fromSchool: null } }, at), true);

  const altered = structuredClone(weather);
  altered.toSchool.station = "Synthetic Station";
  assert.equal(validateSnapshot({ ...legacy, weather: altered }, at), false);
  const injected = structuredClone(weather);
  injected.toSchool.condition = "rain at 123 Example St";
  assert.equal(validateSnapshot({ ...legacy, weather: injected }, at), false);
  const stale = structuredClone(weather);
  stale.toSchool.issuedAt = new Date(at - 91 * 60_000).toISOString();
  assert.equal(validateSnapshot({ ...legacy, weather: stale }, at), false);
  const staleForecast = structuredClone(weather);
  staleForecast.fromSchool.issuedAt = new Date(at - 12 * 60 * 60_000 - 1).toISOString();
  assert.equal(validateSnapshot({ ...legacy, weather: staleForecast }, at), false);
  const excessiveHorizon = structuredClone(weather);
  excessiveHorizon.fromSchool.validUntil = new Date(at + 24 * 60 * 60_000 + 1).toISOString();
  assert.equal(validateSnapshot({ ...legacy, weather: excessiveHorizon }, at), false);
  assert.equal(validateSnapshot({ ...legacy, weather: { toSchool: null, fromSchool: null, other: null } }, at), false);
});

test("valid arrival windows may be 20 minutes ahead while expiry remains short", () => {
  const snapshot = fixture({ generatedAt: "2026-09-30T18:00:00.000Z" });
  const at = Date.parse(snapshot.generatedAt);
  snapshot.trips.toSchool.arrival = {
    pointAt: new Date(at + 20 * 60_000).toISOString(),
    lowAt: new Date(at + 19 * 60_000).toISOString(),
    highAt: new Date(at + 21 * 60_000).toISOString(),
    target: "near_stop",
    provisional: false,
  };
  assert.equal(validateSnapshot(snapshot, at), true);
  snapshot.trips.toSchool.expiresAt = new Date(at + 6 * 60_000).toISOString();
  assert.equal(validateSnapshot(snapshot, at), false);
});

test("conditional snapshots require a hypothetical departure and arrival evidence", () => {
  const snapshot = fixture();
  snapshot.trips.toSchool.state = "conditional";
  snapshot.trips.toSchool.assumedDepartureAt = new Date(Date.now() + 20 * 60_000).toISOString();
  assert.equal(validateSnapshot(snapshot), true);
  snapshot.trips.toSchool.assumedDepartureAt = null;
  assert.equal(validateSnapshot(snapshot), false);
  snapshot.trips.toSchool.state = "waiting";
  snapshot.trips.toSchool.arrival = null;
  assert.equal(validateSnapshot(snapshot), true);
});

test("early traffic forecasts accept ten-minute publication validity but reject longer", () => {
  const snapshot = fixture({ generatedAt: "2026-10-01T11:12:42.000Z", serviceDate: "2026-10-01" });
  const at = Date.parse(snapshot.generatedAt);
  snapshot.trips.toSchool = { ...snapshot.trips.toSchool, state: "conditional", basis: "history_traffic_scenario",
    updatedAt: snapshot.generatedAt, expiresAt: new Date(at + 600_000).toISOString(),
    assumedDepartureAt: "2026-10-01T12:29:01.000Z",
    arrival: { pointAt: "2026-10-01T12:36:36.000Z", lowAt: "2026-10-01T12:30:16.000Z",
      highAt: "2026-10-01T12:41:31.000Z", target: "near_stop", provisional: true } };
  assert.equal(validateSnapshot(snapshot, at), true);
  snapshot.trips.toSchool.expiresAt = new Date(at + 600_001).toISOString();
  assert.equal(validateSnapshot(snapshot, at), false);
});

test("publisher rejects out-of-order snapshots and oversized or malformed requests", async () => {
  const current = fixture();
  const store = bucket(current);
  const env = { ...envBase, BUCKET: store };
  const older = fixture({ generatedAt: new Date(Date.now() - 1000).toISOString() });
  const outOfOrder = await request("/api/publish", { method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${PUBLISH_SECRET}` }, body: older, env });
  assert.equal(outOfOrder.status, 409);
  const malformed = await request("/api/publish", { method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${PUBLISH_SECRET}` }, body: "{", env });
  assert.equal(malformed.status, 400);
  const oversized = await request("/api/publish", { method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${PUBLISH_SECRET}`, "Content-Length": "9000" }, body: fixture(), env });
  assert.equal(oversized.status, 400);
});

test("reader retains aged same-day clocks and excludes prior-day arrivals", async () => {
  const { cookie } = await login();
  const oldSnapshot = fixture({ generatedAt: new Date(Date.now() - 301_000).toISOString() });
  const oldEnv = { ...envBase, BUCKET: bucket(oldSnapshot) };
  const oldStatus = await request("/api/status", { headers: { Cookie: cookie }, env: oldEnv });
  const oldData = await oldStatus.json();
  assert.equal(oldData.stale, true);
  assert.equal(oldData.trips.toSchool.state, "stale");
  assert.deepEqual(oldData.trips.toSchool.arrival, oldSnapshot.trips.toSchool.arrival);
  assert.equal(oldData.trips.toSchool.updatedAt, oldSnapshot.trips.toSchool.updatedAt);
  assert.equal(oldData.trips.toSchool.expiresAt, oldSnapshot.trips.toSchool.expiresAt);

  const arrived = fixture({ trips: { toSchool: { ...fixture().trips.toSchool, state: "arrived", arrival: null }, fromSchool: fixture().trips.fromSchool } });
  const todayData = await (await request("/api/status", { headers: { Cookie: cookie }, env: { ...envBase, BUCKET: bucket(arrived) } })).json();
  assert.equal(todayData.trips.toSchool.state, "arrived");
  assert.equal(todayData.trips.toSchool.arrival, null);

  const priorDay = fixture({generatedAt:"2000-01-01T12:00:00.000Z"});
  priorDay.trips.toSchool={...priorDay.trips.toSchool,state:"arrived",arrival:null,expiresAt:null,
    morningStatus:{state:"pickup_departed",updatedAt:priorDay.generatedAt}};
  priorDay.trips.fromSchool.expiresAt=null;
  const priorData = await (await request("/api/status", { headers: { Cookie: cookie }, env: { ...envBase, BUCKET: bucket(priorDay) } })).json();
  assert.equal(priorData.trips.toSchool.state, "stale");
  assert.equal(priorData.trips.toSchool.arrival, null);
  assert.equal(Object.hasOwn(priorData.trips.toSchool,"morningStatus"),false);
});

test("retained estimate contract accepts old clocks and rejects missing basis or wrong-day evidence",()=>{
  const snapshot=fixture();
  const t=snapshot.trips.toSchool,at=Date.parse(snapshot.generatedAt);
  t.state="stale";t.updatedAt=new Date(at-20*60000).toISOString();t.expiresAt=new Date(at-18*60000).toISOString();
  t.arrival={...t.arrival,pointAt:new Date(at-5*60000).toISOString(),lowAt:new Date(at-7*60000).toISOString(),highAt:new Date(at-3*60000).toISOString()};
  t.notice="arrival_unknown";
  assert.equal(validateSnapshot(snapshot),true);
  const noBasis=structuredClone(snapshot);noBasis.trips.toSchool.basis="none";assert.equal(validateSnapshot(noBasis),false);
  const wrongDay=structuredClone(snapshot);wrongDay.trips.toSchool.arrival.pointAt="2000-01-01T12:00:00Z";wrongDay.trips.toSchool.arrival.lowAt=null;wrongDay.trips.toSchool.arrival.highAt=null;assert.equal(validateSnapshot(wrongDay),false);
  const unknownIdentity=structuredClone(snapshot);unknownIdentity.trips.toSchool.assignmentId="private";assert.equal(validateSnapshot(unknownIdentity),false);
});

test("same-day no-service survives an old upload",async()=>{
  const snapshot=fixture({generatedAt:new Date(Date.now()-5*60000).toISOString()});
  snapshot.trips.toSchool={...snapshot.trips.toSchool,state:"no_service",arrival:null,expiresAt:null,basis:"none"};
  const env={...envBase,BUCKET:bucket(snapshot)};
  const {cookie}=await login(env);
  const data=await(await request('/api/status',{headers:{Cookie:cookie},env})).json();
  assert.equal(data.trips.toSchool.state,"no_service");
});

test("signout clears the session cookie and missing object yields a safe empty response", async () => {
  const { cookie } = await login();
  const response = await request("/api/session", { method: "DELETE", headers: { Origin: "https://arrival.example", Cookie: cookie } });
  assert.equal(response.status, 200);
  assert.match(response.headers.get("Set-Cookie"), /Max-Age=0/);
  const empty = await (await request("/api/status", { headers: { Cookie: cookie }, env: { ...envBase, BUCKET: bucket() } })).json();
  assert.equal(empty.available, false);
  assert.equal(empty.trips.toSchool.arrival, null);
  assert.equal(empty.trips.fromSchool.state, "unavailable");
});

test('native password form redirects after setting secure session without putting code in URL', async()=>{
 const response=await request('/sign-in',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded',Origin:'https://arrival.example','CF-Connecting-IP':'192.0.2.81'},body:new URLSearchParams({username:'Bus arrival',code:CODE}).toString()});
 assert.equal(response.status,303);assert.equal(response.headers.get('Location'),'/');
 assert.match(response.headers.get('Set-Cookie'),/HttpOnly; Secure; SameSite=Strict/);
 const denied=await request('/sign-in',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded',Origin:'https://arrival.example','CF-Connecting-IP':'192.0.2.82'},body:'code=incorrect'});
 assert.equal(denied.headers.get('Location'),'/?error=code');assert.equal(denied.headers.get('Set-Cookie'),null);
});

test('push configuration/enrollment stays signed-in and same-origin; shared-code rotation revokes sessions',async()=>{
  assert.equal((await request('/api/push/config')).status,401);
  const {cookie}=await login();
  const config=await request('/api/push/config',{headers:{Cookie:cookie}});
  assert.equal(config.status,200);assert.equal((await config.json()).available,false);
  const foreign=await request('/api/push/subscription',{method:'POST',headers:{Cookie:cookie,Origin:'https://evil.example','Content-Type':'application/json'},body:{}});
  assert.equal(foreign.status,403);
  const bearer=await request('/api/push/config',{headers:{Authorization:`Bearer ${PUBLISH_SECRET}`}});assert.equal(bearer.status,401);
  const rotated={...envBase,ACCESS_CODE_HASH:createHash('sha256').update('synthetic-new-code').digest('hex')};
  assert.equal((await request('/api/status',{headers:{Cookie:cookie},env:rotated})).status,401);
});

test('publisher event envelope is backward-compatible and validates exact source availability',async()=>{
  const snapshot=fixture({alertAvailability:{afternoon_school_departure:true,morning_previous_stop_arrival:false,morning_previous_stop_departure:false}});
  assert.equal(validateSnapshot(snapshot),true);
  const response=await request('/api/publish',{method:'POST',headers:{Authorization:`Bearer ${PUBLISH_SECRET}`,'Content-Type':'application/json'},body:{snapshot,events:[]},env:{...envBase,BUCKET:bucket()}});
  assert.equal(response.status,200);assert.deepEqual(await response.json(),{acceptedEventIds:[]});
  const invalid=fixture({alertAvailability:{afternoon_school_departure:true,morning_previous_stop_arrival:false}});assert.equal(validateSnapshot(invalid),false);
  const sourceUnavailable={id:'a'.repeat(64),kind:'morning_previous_stop_arrival',observedAt:snapshot.generatedAt,expiresAt:new Date(Date.parse(snapshot.generatedAt)+60000).toISOString()};
  const rejected=await request('/api/publish',{method:'POST',headers:{Authorization:`Bearer ${PUBLISH_SECRET}`,'Content-Type':'application/json'},body:{snapshot,events:[sourceUnavailable]},env:{...envBase,BUCKET:bucket()}});assert.equal(rejected.status,400);
});

test('serviceworker and manifest are same-origin allowed; binary icons remain bytes without caching',async()=>{
  const shell=await request('/');const csp=shell.headers.get('Content-Security-Policy');assert.match(csp,/manifest-src 'self'/);assert.match(csp,/worker-src 'self'/);
  globalThis.__STATIC_ASSETS__['/sw.js']={body:'synthetic worker',type:'text/javascript; charset=utf-8'};
  globalThis.__STATIC_ASSETS__['/manifest.webmanifest']={body:'{}',type:'application/manifest+json; charset=utf-8'};
  const bytes=Buffer.from([137,80,78,71,13,10,26,10]);globalThis.__STATIC_ASSETS__['/icons/synthetic.png']={body:bytes.toString('base64url'),base64:true,type:'image/png'};
  const sw=await request('/sw.js');assert.equal(sw.headers.get('Service-Worker-Allowed'),'/');assert.equal(sw.headers.get('Cache-Control'),'no-store');
  const manifest=await request('/manifest.webmanifest');assert.match(manifest.headers.get('Content-Type'),/application\/manifest\+json/);
  const icon=await request('/icons/synthetic.png');assert.deepEqual(Buffer.from(await icon.arrayBuffer()),bytes);assert.equal(icon.headers.get('Cache-Control'),'no-store');
});

test('new reminder envelopes use the exact app ETA while legacy three-kind envelopes still work',async()=>{
  const snapshot=fixture({alertAvailability:{afternoon_school_departure:true,morning_previous_stop_arrival:false,morning_previous_stop_departure:false,morning_scheduled_reminder:true,afternoon_scheduled_reminder:true}});
  assert.equal(validateSnapshot(snapshot),true);
  const at=Date.parse(snapshot.generatedAt),eta={...snapshot.trips.toSchool};delete eta.notice;
  const reminder={id:'e'.repeat(64),kind:'morning_scheduled_reminder',observedAt:snapshot.generatedAt,expiresAt:new Date(at+120000).toISOString(),eta};
  const headers={Authorization:`Bearer ${PUBLISH_SECRET}`,'Content-Type':'application/json'};
  const env={...envBase,BUCKET:bucket()};
  const accepted=await request('/api/publish',{method:'POST',headers,body:{snapshot,events:[reminder]},env});assert.equal(accepted.status,200);assert.deepEqual(await accepted.json(),{acceptedEventIds:[]});
  const wrong={...reminder,eta:{...eta,studentName:'not allowed'}};
  assert.equal((await request('/api/publish',{method:'POST',headers,body:{snapshot,events:[wrong]},env})).status,400);
  const legacy=fixture({alertAvailability:{afternoon_school_departure:true,morning_previous_stop_arrival:false,morning_previous_stop_departure:false}});
  assert.equal((await request('/api/publish',{method:'POST',headers,body:{snapshot:legacy,events:[]},env})).status,200);
});

test('afternoon location contract accepts only bounded anonymous observed states',()=>{
  const now=Date.now(),value=fixture();
  value.trips.fromSchool.afternoonStatus={state:'at_school',updatedAt:new Date(now-30000).toISOString()};
  assert.equal(validateSnapshot(value,now),true);
  for(const mutate of [v=>v.trips.fromSchool.afternoonStatus.latitude=40,v=>v.trips.fromSchool.afternoonStatus.state='secret-school',v=>v.trips.fromSchool.afternoonStatus.updatedAt=new Date(now+30000).toISOString(),v=>v.trips.toSchool.afternoonStatus=v.trips.fromSchool.afternoonStatus]){
    const bad=structuredClone(value);mutate(bad);assert.equal(validateSnapshot(bad,now),false);
  }
});

test('previous-stop and final-departure statuses retain exact direction and event order',()=>{
  const now=Date.now(),value=fixture();
  value.trips.toSchool.morningStatus={state:'previous_stop_departed',updatedAt:new Date(now-30000).toISOString()};
  assert.equal(validateSnapshot(value,now),true);
  value.trips.fromSchool={state:'arrived',updatedAt:new Date(now-60000).toISOString(),expiresAt:null,arrival:null,assumedDepartureAt:null,basis:'none',notice:null,afternoonStatus:{state:'dropoff_departed',updatedAt:new Date(now-30000).toISOString()}};
  assert.equal(validateSnapshot(value,now),true);
  value.trips.fromSchool.afternoonStatus.updatedAt=new Date(now-90000).toISOString();
  assert.equal(validateSnapshot(value,now),false);
});

test('coarse progress contains only a PM bucket and original same-day clock',()=>{
  const now=Date.parse('2026-10-02T20:30:00Z');
  const make=()=>fixture({generatedAt:new Date(now).toISOString()});
  for(const bucket of [0,1,2,3,4]){
    const value=make();value.trips.fromSchool.routeProgress={bucket,updatedAt:new Date(now-60000).toISOString()};
    assert.equal(validateSnapshot(value,now),true);
  }
  for(const progress of [{bucket:5,updatedAt:new Date(now).toISOString()},{bucket:.5,updatedAt:new Date(now).toISOString()},{bucket:'1',updatedAt:new Date(now).toISOString()},{bucket:1,updatedAt:new Date(now).toISOString(),latitude:0},{bucket:1,updatedAt:'2026-10-01T20:30:00Z'}]){
    const value=make();value.trips.fromSchool.routeProgress=progress;assert.equal(validateSnapshot(value,now),false);
  }
  const morning=make();morning.trips.toSchool.routeProgress={bucket:1,updatedAt:new Date(now).toISOString()};assert.equal(validateSnapshot(morning,now),false);
});
test('traffic summary only exposes bounded levels attached to used traffic',()=>{
  const now=Date.parse('2026-10-02T20:30:00Z');
  const make=()=>{const value=fixture({generatedAt:new Date(now).toISOString()});value.trips.toSchool.trafficCheckedAt=new Date(now-30000).toISOString();value.trips.toSchool.trafficSummary={level:'heavy',timing:'expected'};return value;};
  assert.equal(validateSnapshot(make(),now),true);
  for(const mutate of [v=>v.trips.toSchool.trafficSummary.level='normal',v=>v.trips.toSchool.trafficSummary.timing='measured',v=>v.trips.toSchool.trafficSummary.rawDuration=100,v=>delete v.trips.toSchool.trafficCheckedAt,v=>v.trips.toSchool.basis='movement_history']){
    const value=make();mutate(value);assert.equal(validateSnapshot(value,now),false);
  }
});


const storageMigrations = await Promise.all([
  "0000_push_alerts.sql", "0001_viewer_access_reset.sql", "0002_scheduled_reminders.sql", "0003_latest_snapshot.sql",
].map((file) => readFile(new URL(`../drizzle/${file}`, import.meta.url), "utf8")));
function snapshotDb({ includeSnapshot = true } = {}) {
  const sqlite = new DatabaseSync(":memory:");
  for (const sql of storageMigrations.slice(0, includeSnapshot ? 4 : 3)) sqlite.exec(sql);
  const binding = { sqlite };
  const statement = (sql, values = []) => ({
    bind(...args) { return statement(sql, args); },
    async first() { return sqlite.prepare(sql).get(...values) ?? null; },
    async run() { binding.beforeRun?.(sql, values); const result = sqlite.prepare(sql).run(...values); return { meta: { changes: Number(result.changes) } }; },
  });
  binding.prepare = (sql) => statement(sql);
  return binding;
}
const publisherHeaders = { Authorization: `Bearer ${PUBLISH_SECRET}`, "Content-Type": "application/json" };
function setDbSnapshot(db, snapshot) {
  db.sqlite.prepare("INSERT OR REPLACE INTO latest_snapshot (id, snapshot_json, generated_at) VALUES (1, ?, ?)")
    .run(JSON.stringify(snapshot), Date.parse(snapshot.generatedAt));
}

test("explicit D1 snapshot mode needs no bucket and retains authorization, validation and exact payload", async () => {
  const env = { ...envBase, DB: snapshotDb(), SNAPSHOT_STORAGE: "d1" }, sample = fixture();
  assert.equal((await request("/api/status", { env })).status, 401);
  assert.equal((await request("/api/publish", { method: "POST", body: sample, env })).status, 401);
  assert.equal((await request("/api/publish", { method: "POST", headers: publisherHeaders, body: { ...sample, studentName: "synthetic" }, env })).status, 400);
  assert.equal((await request("/api/publish", { method: "POST", headers: publisherHeaders, body: sample, env })).status, 204);
  assert.deepEqual(JSON.parse(env.DB.sqlite.prepare("SELECT snapshot_json FROM latest_snapshot WHERE id = 1").get().snapshot_json), sample);
  assert.equal(env.DB.sqlite.prepare("SELECT count(*) AS n FROM latest_snapshot").get().n, 1);
  const { cookie } = await login(env);
  const response = await request("/api/status", { headers: { Cookie: cookie }, env });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal((await response.json()).generatedAt, sample.generatedAt);
});

test("D1 and default R2 readers have identical same-day aging, prior-day and authoritative-state semantics", async (t) => {
  const now = Date.parse("2026-10-02T12:00:00Z");
  t.mock.method(Date, "now", () => now);
  const db = snapshotDb(), current = fixture();
  const arrived = structuredClone(current);
  arrived.trips.toSchool = { ...arrived.trips.toSchool, state: "arrived", arrival: null, assumedDepartureAt: null };
  const noService = structuredClone(current);
  noService.trips.toSchool = { ...noService.trips.toSchool, state: "no_service", arrival: null, assumedDepartureAt: null };
  const values = [current, fixture({ generatedAt: new Date(now - 600000).toISOString() }),
    fixture({ generatedAt: new Date(now - 86400000).toISOString() }), arrived, noService];
  const { cookie } = await login();
  for (const value of values) {
    setDbSnapshot(db, value);
    const d1 = await request("/api/status", { headers: { Cookie: cookie }, env: { ...envBase, DB: db, SNAPSHOT_STORAGE: "d1" } });
    const r2 = await request("/api/status", { headers: { Cookie: cookie }, env: { ...envBase, DB: db, BUCKET: bucket(value) } });
    assert.deepEqual(await d1.json(), await r2.json());
  }
});

test("D1 rejects out-of-order writes including an intervening concurrent publication", async () => {
  const db = snapshotDb(), env = { ...envBase, DB: db, SNAPSHOT_STORAGE: "d1" }, newer = fixture();
  const older = fixture({ generatedAt: new Date(Date.parse(newer.generatedAt) - 1000).toISOString() });
  setDbSnapshot(db, newer);
  assert.equal((await request("/api/publish", { method: "POST", headers: publisherHeaders, body: older, env })).status, 409);
  db.sqlite.exec("DELETE FROM latest_snapshot");
  // Simulate the newer publisher winning after the prior-snapshot SELECT but
  // before this publisher's INSERT. The guarded upsert must still reject older.
  db.beforeRun = (sql) => { if (sql.startsWith("INSERT INTO latest_snapshot")) { delete db.beforeRun; setDbSnapshot(db, newer); } };
  assert.equal((await request("/api/publish", { method: "POST", headers: publisherHeaders, body: older, env })).status, 409);
  assert.deepEqual(JSON.parse(db.sqlite.prepare("SELECT snapshot_json FROM latest_snapshot WHERE id = 1").get().snapshot_json), newer);
  assert.equal((await request("/api/publish", { method: "POST", headers: publisherHeaders, body: newer, env })).status, 204);
});

test("missing D1 migration/binding and unknown storage mode fail closed without falling back to R2", async () => {
  const store = bucket(), sample = fixture();
  for (const extra of [
    { SNAPSHOT_STORAGE: "d1" },
    { SNAPSHOT_STORAGE: "d1", DB: snapshotDb({ includeSnapshot: false }) },
    { SNAPSHOT_STORAGE: "unknown", DB: snapshotDb() },
  ]) {
    const response = await request("/api/publish", { method: "POST", headers: publisherHeaders, body: sample, env: { ...envBase, BUCKET: store, ...extra } });
    assert.equal(response.status, 503);
    assert.equal(store.values.size, 0);
  }
  // Merely binding D1 does not opt the existing Sites deployment into D1 storage.
  const db = snapshotDb();
  assert.equal((await request("/api/publish", { method: "POST", headers: publisherHeaders, body: sample, env: { ...envBase, DB: db, BUCKET: store } })).status, 204);
  assert.equal(store.values.size, 1);
  assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM latest_snapshot").get().n, 0);
});

test('school departure is an ordered same-day PM milestone',()=>{
  const now=Date.parse('2026-10-02T20:30:00Z'),value=fixture({generatedAt:new Date(now).toISOString()});
  value.trips.fromSchool.schoolDepartedAt=new Date(now-600000).toISOString();
  assert.equal(validateSnapshot(value,now),true);
  for(const mutate of [v=>v.trips.toSchool.schoolDepartedAt=v.trips.fromSchool.schoolDepartedAt,v=>v.trips.fromSchool.schoolDepartedAt=new Date(now+60000).toISOString(),v=>v.trips.fromSchool.schoolDepartedAt='2026-10-01T20:00:00Z']){
    const bad=structuredClone(value);mutate(bad);assert.equal(validateSnapshot(bad,now),false);
  }
});


test("installed producer health contract stays bounded and preserves original clocks", () => {
  const value=fixture(), generated=Date.parse(value.generatedAt);
  value.trips.toSchool.collectorHealth={state:"collector_failed",checkedAt:value.generatedAt,lastSuccessAt:null};
  assert.equal(validateSnapshot(value,generated),true);
  for(const mutate of [
    h=>{h.extra="private";}, h=>{h.state="unknown";},
    h=>{h.checkedAt=new Date(generated+31000).toISOString();},
    h=>{h.state="healthy";}, h=>{h.sourceVerifiedAt="not-a-clock";},
  ]) { const invalid=structuredClone(value);mutate(invalid.trips.toSchool.collectorHealth);assert.equal(validateSnapshot(invalid,generated),false); }
});

test("optional household contact is exact and safe for a mailto link; older snapshots stay valid", () => {
  assert.equal(validateSnapshot(fixture()), true);
  assert.equal(validateSnapshot(fixture({ contact: { name: "Test Parent", email: "parent@example.com" } })), true);
  for (const contact of [
    { name: "Test Parent" },
    { name: "Test Parent", email: "parent@example.com", phone: "1" },
    { name: "", email: "parent@example.com" },
    { name: "<b>x</b>", email: "parent@example.com" },
    { name: "Test Parent", email: "parent@example.com?cc=x@example.com" },
    { name: "Test Parent", email: "not-an-address" },
    "parent@example.com",
  ]) assert.equal(validateSnapshot(fixture({ contact })), false, JSON.stringify(contact));
});

test("optional snapshot timezone must be a known IANA zone; older snapshots stay valid", () => {
  assert.equal(validateSnapshot(fixture({ timezone: "America/New_York" })), true);
  for (const timezone of ["Not/AZone", "", 5, null]) assert.equal(validateSnapshot(fixture({ timezone })), false, String(timezone));
});
