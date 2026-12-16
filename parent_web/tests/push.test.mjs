import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createHash, webcrypto } from "node:crypto";
import { DatabaseSync } from "node:sqlite";
import { ALERT_KINDS, REMINDER_KINDS, validAlertAvailability, alertAvailability, validateEvents, validateSubscription, validPushEndpoint, validPreferences, ensurePushKey, pushPublicConfig, enrollPush, lookupPush, acceptPushEvents, drainPushDeliveries, encryptWebPush, vapidAuthorization, removePush, pushPayload, testPush } from "../push.mjs";
const migration = await readFile(new URL("../drizzle/0000_push_alerts.sql", import.meta.url), "utf8");
const accessMigration = await readFile(new URL("../drizzle/0001_viewer_access_reset.sql", import.meta.url), "utf8");
const reminderMigration = await readFile(new URL("../drizzle/0002_scheduled_reminders.sql", import.meta.url), "utf8");
const snapshotMigration = await readFile(new URL("../drizzle/0003_latest_snapshot.sql", import.meta.url), "utf8");
const b64 = (value) => Buffer.from(value).toString("base64url"), unb64 = (value) => Buffer.from(value, "base64url");
const hash = (value) => createHash("sha256").update(value).digest("hex");
const preferences = Object.fromEntries(ALERT_KINDS.map((kind) => [kind, true]));
function dbBinding() {
  const sqlite = new DatabaseSync(":memory:"); sqlite.exec("PRAGMA foreign_keys=ON"); sqlite.exec(migration); sqlite.exec(accessMigration); sqlite.exec(reminderMigration); sqlite.exec(snapshotMigration);
  let queryCount = 0;
  const statement = (sql, values = []) => ({
    bind(...args) { return statement(sql, args); },
    async first() { queryCount++; return sqlite.prepare(sql).get(...values) ?? null; },
    async all() { queryCount++; return { results: sqlite.prepare(sql).all(...values), success: true }; },
    async run() { queryCount++; const result = sqlite.prepare(sql).run(...values); return { success: true, meta: { changes: Number(result.changes) }, results: [] }; },
  });
  return { sqlite, get queryCount() { return queryCount; }, resetQueryCount() { queryCount = 0; }, prepare: (sql) => statement(sql), async batch(statements) { sqlite.exec("BEGIN"); try { const out=[]; for(const item of statements)out.push(await item.run());sqlite.exec("COMMIT");return out;} catch(error){sqlite.exec("ROLLBACK");throw error;} } };
}
function environment() { return { DB: dbBinding(), ACCESS_CODE_HASH: hash("synthetic-access"), PUSH_ENABLED: "true", PUSH_SUBJECT: "https://arrival.example/" }; }
async function subscription(token = "synthetic-device") {
  const key = await webcrypto.subtle.generateKey({ name: "ECDH", namedCurve: "P-256" }, true, ["deriveBits"]);
  return { privateKey:key.privateKey, value:{ endpoint:`https://fcm.googleapis.com/fcm/send/${token}`,expirationTime:null,keys:{p256dh:b64(await webcrypto.subtle.exportKey("raw",key.publicKey)),auth:b64(webcrypto.getRandomValues(new Uint8Array(16)))} } };
}
function event(now,id="synthetic-event",kind=ALERT_KINDS[0]){return {id:hash(id),kind,observedAt:new Date(now).toISOString(),expiresAt:new Date(now+120000).toISOString()};}

for (const delivery of ['queued', 'test']) {
  for (const rotated of [false, true]) {
    test(`late ${delivery} push rejection preserves ${rotated ? 'rotated' : 'same-generation'} re-enrollment`, async () => {
      const env = environment(), own = await subscription(), now = Date.now();
      await ensurePushKey(env, now);
      await enrollPush(env, own.value, preferences, now - 2000);
      const nextEnv = { ...env, ACCESS_CODE_HASH: rotated ? hash('synthetic-new-code') : env.ACCESS_CODE_HASH };
      let calls = 0;
      const fetcher = async () => {
        calls += 1;
        if (rotated) env.DB.sqlite.prepare('INSERT INTO viewer_access (id, code_hash, updated_at) VALUES (1, ?, ?)').run(nextEnv.ACCESS_CODE_HASH, now);
        assert.equal(await enrollPush(nextEnv, own.value, preferences, now + 1), true);
        return new Response(null, { status: 410 });
      };
      if (delivery === 'queued') {
        await acceptPushEvents(env, [event(now - 1000)], now);
        await drainPushDeliveries(env, now, fetcher);
      } else {
        assert.equal((await testPush(env, own.value.endpoint, now, fetcher)).status, 'unavailable');
      }
      assert.equal(calls, 1);
      assert.equal((await lookupPush(nextEnv, own.value.endpoint, now + 1)).subscribed, true);
    });
  }
}

test('a subscription removal authorized before code rotation cannot remove a new enrollment', async () => {
  const env = environment(), own = await subscription(), now = Date.now();
  await enrollPush(env, own.value, preferences, now);
  const nextEnv = { ...env, ACCESS_CODE_HASH: hash('synthetic-new-code') };
  env.DB.sqlite.prepare('INSERT INTO viewer_access (id, code_hash, updated_at) VALUES (1, ?, ?)').run(nextEnv.ACCESS_CODE_HASH, now + 1);
  await enrollPush(nextEnv, own.value, preferences, now + 1);
  await removePush(env, own.value.endpoint);
  assert.equal((await lookupPush(nextEnv, own.value.endpoint, now + 1)).subscribed, true);
  await removePush(nextEnv, own.value.endpoint);
  assert.equal((await lookupPush(nextEnv, own.value.endpoint, now + 1)).subscribed, false);
});

test('a test push authorized before code rotation cannot act on a new enrollment', async () => {
  const env = environment(), own = await subscription(), now = Date.now();
  await ensurePushKey(env, now);
  await enrollPush(env, own.value, preferences, now - 2000);
  const nextEnv = { ...env, ACCESS_CODE_HASH: hash('synthetic-new-code') };
  env.DB.sqlite.prepare('INSERT INTO viewer_access (id, code_hash, updated_at) VALUES (1, ?, ?)').run(nextEnv.ACCESS_CODE_HASH, now);
  await enrollPush(nextEnv, own.value, preferences, now);
  let calls = 0;
  const result = await testPush(env, own.value.endpoint, now, async () => {
    calls += 1;
    return new Response(null, { status: 201 });
  });
  assert.equal(result.status, 'not_ready');
  assert.equal(calls, 0);
  assert.equal(env.DB.sqlite.prepare('SELECT last_test_at FROM push_subscriptions').get().last_test_at, 0);
});

test("endpoint/key allowlist rejects SSRF host/port/redirect targets and malformed keys",async()=>{
  assert.equal(validPushEndpoint("https://fcm.googleapis.com/fcm/send/Synthetic_token"),true);
  assert.equal(validPushEndpoint("https://web.push.apple.com/Synthetic_token"),true);
  for(const endpoint of ["https://127.0.0.1/push","http://fcm.googleapis.com/fcm/send/a","https://fcm.googleapis.com.evil.test/fcm/send/a","https://evil.test/push","https://push.apple.com.evil.test/a","https://fcm.googleapis.com:444/fcm/send/a","https://user@fcm.googleapis.com/fcm/send/a","https://fcm.googleapis.com/fcm/send/a?secret=a","https://web.push.apple.com/a#fragment","https://fcm.googleapis.com/other/a","https://web.push.apple.com/","https://WEB.push.apple.com/a"])assert.equal(validPushEndpoint(endpoint),false,endpoint);
  const own=await subscription();assert.equal(await validateSubscription(own.value,Date.now()),true);
  assert.equal(await validateSubscription({...own.value,keys:{...own.value.keys,auth:"short"}},Date.now()),false);
  assert.equal(await validateSubscription({...own.value,keys:{...own.value.keys,p256dh:b64(new Uint8Array(65))}},Date.now()),false);
  assert.equal(validPreferences({...preferences,address:"must-not-pass"}),false);
});
test("event contract rejects arbitrary content, excessive TTL, future observations and unavailable kinds",()=>{
  const now=Date.now(),sample=event(now);assert.equal(validateEvents([sample],now,preferences),true);
  assert.equal(validateEvents([{...sample,studentName:"synthetic"}],now,preferences),false);
  assert.equal(validateEvents([sample,sample],now,preferences),false);
  assert.equal(validateEvents([{...sample,expiresAt:new Date(now+301000).toISOString()}],now,preferences),false);
  assert.equal(validateEvents([event(now+11000)],now,preferences),false);
  assert.equal(validateEvents([sample],now,{...preferences,[sample.kind]:false}),false);
});
test("publisher-only signing key initialization is unique and public config never returns private material",async()=>{
  const env=environment(),now=Date.now();assert.equal((await pushPublicConfig(env,{alertAvailability:preferences})).available,false);
  assert.equal(env.DB.sqlite.prepare("SELECT COUNT(*) AS n FROM push_keys").get().n,0);
  await ensurePushKey(env,now);await ensurePushKey(env,now+1);
  assert.equal(env.DB.sqlite.prepare("SELECT COUNT(*) AS n FROM push_keys").get().n,1);
  const config=await pushPublicConfig(env,{alertAvailability:preferences});assert.equal(config.available,true);assert.equal(unb64(config.publicKey).length,65);
  assert.deepEqual(Object.keys(config).sort(),["alertAvailability","available","publicKey"]);
  assert.equal(JSON.stringify(config).includes(env.DB.sqlite.prepare("SELECT private_key FROM push_keys").get().private_key),false);
});
test("Web Push decrypts with independent receiver HKDF and VAPID ES256 verifies",async()=>{
  const env=environment(),own=await subscription(),now=Date.now();await ensurePushKey(env,now);
  const payload={id:hash("synthetic"),kind:"test",body:"Synthetic message"};const encrypted=await encryptWebPush(own.value,payload);
  const salt=encrypted.slice(0,16),publicKey=encrypted.slice(21,86),ciphertext=encrypted.slice(86);
  assert.equal(new DataView(encrypted.buffer).getUint32(16),4096);assert.equal(encrypted[20],65);
  const peer=await webcrypto.subtle.importKey("raw",publicKey,{name:"ECDH",namedCurve:"P-256"},false,[]);
  const shared=await webcrypto.subtle.deriveBits({name:"ECDH",public:peer},own.privateKey,256);
  const sharedKey=await webcrypto.subtle.importKey("raw",shared,"HKDF",false,["deriveBits"]);
  const info=Buffer.concat([Buffer.from("WebPush: info\0"),unb64(own.value.keys.p256dh),publicKey]);
  const ikm=await webcrypto.subtle.deriveBits({name:"HKDF",hash:"SHA-256",salt:unb64(own.value.keys.auth),info},sharedKey,256);
  const ikmKey=await webcrypto.subtle.importKey("raw",ikm,"HKDF",false,["deriveBits"]);
  const cek=await webcrypto.subtle.deriveBits({name:"HKDF",hash:"SHA-256",salt,info:Buffer.from("Content-Encoding: aes128gcm\0")},ikmKey,128);
  const nonce=await webcrypto.subtle.deriveBits({name:"HKDF",hash:"SHA-256",salt,info:Buffer.from("Content-Encoding: nonce\0")},ikmKey,96);
  const key=await webcrypto.subtle.importKey("raw",cek,"AES-GCM",false,["decrypt"]);
  const plain=Buffer.from(await webcrypto.subtle.decrypt({name:"AES-GCM",iv:nonce},key,ciphertext));
  assert.equal(plain.at(-1),2);assert.deepEqual(JSON.parse(plain.subarray(0,-1)),payload);
  const row=env.DB.sqlite.prepare("SELECT * FROM push_keys").get(),auth=await vapidAuthorization(own.value.endpoint,row,env.PUSH_SUBJECT,now);
  const jwt=auth.match(/^vapid t=(.*), k=/)[1],[header,claims,signature]=jwt.split(".");
  assert.equal(JSON.parse(unb64(header)).alg,"ES256");assert.deepEqual(JSON.parse(unb64(claims)),{aud:"https://fcm.googleapis.com",exp:Math.floor(now/1000)+3600,sub:env.PUSH_SUBJECT});assert.equal(unb64(signature).length,64);
  const signing=await webcrypto.subtle.importKey("raw",unb64(row.public_key),{name:"ECDSA",namedCurve:"P-256"},false,["verify"]);
  assert.equal(await webcrypto.subtle.verify({name:"ECDSA",hash:"SHA-256"},signing,unb64(signature),Buffer.from(`${header}.${claims}`)),true);
});
test("durable receipt and repeated publication produce one encrypted send with concurrent drain dedupe",async()=>{
  const env=environment(),own=await subscription(),now=Date.now();await ensurePushKey(env,now);await enrollPush(env,own.value,preferences,now-2000);
  const sample=event(now-1000);assert.deepEqual(await acceptPushEvents(env,[sample],now),[sample.id]);assert.deepEqual(await acceptPushEvents(env,[sample],now),[sample.id]);let calls=0;
  const fake=async(endpoint,options)=>{calls++;assert.equal(endpoint,own.value.endpoint);assert.equal(options.redirect,"manual");assert.match(options.headers.Authorization,/^vapid /);assert.equal(options.headers["Content-Encoding"],"aes128gcm");assert.ok(Number(options.headers.TTL)<=120);assert.equal(Buffer.from(options.body).includes(Buffer.from("The bus")),false);return new Response(null,{status:201});};
  await Promise.all([drainPushDeliveries(env,now,fake),drainPushDeliveries(env,now,fake)]);await drainPushDeliveries(env,now,fake);assert.equal(calls,1);assert.equal(env.DB.sqlite.prepare("SELECT state FROM push_deliveries").get().state,1);
});
test("short TTL retries transient failures but never sends expired notifications",async()=>{
  const env=environment(),own=await subscription(),realNow=Date.now,now=realNow();await ensurePushKey(env,now);await enrollPush(env,own.value,preferences,now-2000);
  const sample=event(now-1000);sample.expiresAt=new Date(now+25000).toISOString();await acceptPushEvents(env,[sample],now);let calls=0;const failing=async()=>{calls++;return new Response(null,{status:503});};
  try{Date.now=()=>now;await drainPushDeliveries(env,now,failing);await drainPushDeliveries(env,now,failing);assert.equal(calls,1);Date.now=()=>now+16000;await drainPushDeliveries(env,now+16000,failing);assert.equal(calls,2);Date.now=()=>now+26000;await drainPushDeliveries(env,now+26000,failing);assert.equal(calls,2);assert.deepEqual(await acceptPushEvents(env,[sample],now+26000),[sample.id]);assert.equal(env.DB.sqlite.prepare("SELECT COUNT(*) AS n FROM push_events").get().n,0);}finally{Date.now=realNow;}
});
test("gone endpoints are removed and shared-code generation rotation revokes all enrolled devices",async()=>{
  const env=environment(),own=await subscription(),now=Date.now();await ensurePushKey(env,now);await enrollPush(env,own.value,preferences,now-2000);await acceptPushEvents(env,[event(now-1000)],now);await drainPushDeliveries(env,now,async()=>new Response(null,{status:410}));assert.equal((await lookupPush(env,own.value.endpoint,now)).subscribed,false);assert.equal(env.DB.sqlite.prepare("SELECT COUNT(*) AS n FROM push_deliveries").get().n,0);
  await enrollPush(env,own.value,preferences,now-2000);const rotated={...env,ACCESS_CODE_HASH:hash("synthetic-new-access")};assert.equal((await lookupPush(rotated,own.value.endpoint,now)).subscribed,false);await acceptPushEvents(rotated,[],now);assert.equal(env.DB.sqlite.prepare("SELECT COUNT(*) AS n FROM push_subscriptions").get().n,0);
});
test("delayed publication and queued delivery cannot catch up events before the latest explicit opt-in",async()=>{
  const env=environment(),own=await subscription(),now=Date.now();await ensurePushKey(env,now);await enrollPush(env,own.value,{...preferences,[ALERT_KINDS[0]]:false},now-3000);await enrollPush(env,own.value,preferences,now-1000);await acceptPushEvents(env,[event(now-2000,"delayed")],now);assert.equal(env.DB.sqlite.prepare("SELECT COUNT(*) AS n FROM push_deliveries").get().n,0);
  await acceptPushEvents(env,[event(now-500,"queued")],now);await enrollPush(env,own.value,preferences,now+1);let calls=0;await drainPushDeliveries(env,now,async()=>{calls++;return new Response(null,{status:201});});assert.equal(calls,0);await removePush(env,own.value.endpoint);assert.equal((await lookupPush(env,own.value.endpoint,now)).subscribed,false);
});

const sourcePreferences = { afternoon_school_departure:true, morning_previous_stop_arrival:false, morning_previous_stop_departure:true };
function reminder(now, { kind=REMINDER_KINDS[0], state='live', basis='movement_traffic' } = {}) {
  return { id:hash(`synthetic-${kind}`),kind,observedAt:new Date(now).toISOString(),expiresAt:new Date(now+120000).toISOString(),eta:{
    state,basis,updatedAt:new Date(now-10000).toISOString(),expiresAt:new Date(now+60000).toISOString(),
    arrival:{pointAt:new Date(now+1200000).toISOString(),lowAt:new Date(now+1140000).toISOString(),highAt:new Date(now+1320000).toISOString(),target:'near_stop',provisional:state!=='live'},
    assumedDepartureAt:state==='conditional'?new Date(now+300000).toISOString():null,
  } };
}
test('old three-option publisher capabilities and preferences remain valid; new flags require exact booleans',()=>{
  assert.equal(validPreferences(sourcePreferences),true);
  assert.equal(validAlertAvailability(sourcePreferences),true);
  const normalized=alertAvailability({alertAvailability:sourcePreferences});
  for(const kind of REMINDER_KINDS)assert.equal(normalized[kind],false);
  assert.equal(validPreferences({...sourcePreferences,[REMINDER_KINDS[0]]:true,[REMINDER_KINDS[1]]:false}),true);
  assert.equal(validPreferences({...sourcePreferences,[REMINDER_KINDS[0]]:true}),false);
  assert.equal(validPreferences({...preferences,[REMINDER_KINDS[0]]:'true'}),false);
  assert.equal(validPreferences({...preferences,secret:true}),false);
});
test('appending migration preserves old devices and signing keys while both reminders default off',async()=>{
  const sqlite=new DatabaseSync(':memory:');sqlite.exec('PRAGMA foreign_keys=ON');sqlite.exec(migration);sqlite.exec(accessMigration);
  sqlite.prepare('INSERT INTO push_keys (id,public_key,private_key,created_at) VALUES (1,?,?,?)').run('synthetic-public','synthetic-private',100);
  sqlite.prepare(`INSERT INTO push_subscriptions (endpoint_hash,endpoint,p256dh,auth,generation,subscribed_at,updated_at,afternoon_school_departure,morning_previous_stop_arrival,morning_previous_stop_departure)
    VALUES (?,?,?,?,?,?,?,?,?,?)`).run(hash('synthetic-endpoint'),'https://fcm.googleapis.com/fcm/send/Existing','synthetic-p256dh','synthetic-auth',hash('synthetic-access'),100,100,1,0,1);
  sqlite.exec(reminderMigration);
  const row=sqlite.prepare('SELECT * FROM push_subscriptions').get();
  assert.equal(row.afternoon_school_departure,1);assert.equal(row.morning_previous_stop_arrival,0);assert.equal(row.morning_previous_stop_departure,1);
  for(const kind of REMINDER_KINDS)assert.equal(row[kind],0);
  assert.equal(sqlite.prepare('SELECT private_key FROM push_keys').get().private_key,'synthetic-private');
  assert.doesNotMatch(reminderMigration,/DROP|DELETE|UPDATE|viewer_access|push_keys/);
});
test('old three-field saves preserve existing reminder choices and new old-client enrollments default off',async()=>{
  const env=environment(),own=await subscription(),now=Date.now();
  await enrollPush(env,own.value,sourcePreferences,now);
  let lookup=await lookupPush(env,own.value.endpoint,now);for(const kind of REMINDER_KINDS)assert.equal(lookup.preferences[kind],false);
  await enrollPush(env,own.value,{...sourcePreferences,[REMINDER_KINDS[0]]:true,[REMINDER_KINDS[1]]:false},now+1);
  await enrollPush(env,own.value,{...sourcePreferences,morning_previous_stop_arrival:true},now+2);
  lookup=await lookupPush(env,own.value.endpoint,now+2);
  assert.equal(lookup.preferences[REMINDER_KINDS[0]],true);assert.equal(lookup.preferences[REMINDER_KINDS[1]],false);
  assert.equal(lookup.preferences.morning_previous_stop_arrival,true);assert.equal(lookup.preferences.morning_previous_stop_departure,true);
  await enrollPush(env,own.value,{...sourcePreferences,[REMINDER_KINDS[0]]:false,[REMINDER_KINDS[1]]:true},now+3);
  lookup=await lookupPush(env,own.value.endpoint,now+3);assert.equal(lookup.preferences[REMINDER_KINDS[0]],false);assert.equal(lookup.preferences[REMINDER_KINDS[1]],true);
});
test('scheduled ETA events accept exact canonical metadata and reject stale, future, expanded or reversed forecasts',()=>{
  const now=Date.now(), sample=reminder(now);
  assert.equal(validateEvents([sample],now,preferences),true);
  const historical=reminder(now,{state:'preliminary',basis:'past_trips'});historical.eta.updatedAt=new Date(now-300000).toISOString();historical.eta.assumedDepartureAt=new Date(now+300000).toISOString();assert.equal(validateEvents([historical],now,preferences),true);
  const conditional=reminder(now,{state:'conditional',basis:'history_traffic_scenario'});assert.equal(validateEvents([conditional],now,preferences),true);
  const late=reminder(now,{state:'preliminary',basis:'past_trips'});late.eta.updatedAt=new Date(now+45000).toISOString();late.eta.expiresAt=new Date(now+645000).toISOString();late.eta.assumedDepartureAt=new Date(now-1200000).toISOString();assert.equal(validateEvents([late],now+45000,preferences),true);
  const unavailable=reminder(now);unavailable.eta={state:'unavailable',basis:'none',updatedAt:null,expiresAt:null,arrival:null,assumedDepartureAt:null};assert.equal(validateEvents([unavailable],now,preferences),true);
  const mutate=(fn)=>{const value=structuredClone(sample);fn(value);assert.equal(validateEvents([value],now,preferences),false);};
  mutate((value)=>value.eta.address='not allowed');
  mutate((value)=>value.eta.updatedAt=new Date(now-600001).toISOString());
  mutate((value)=>value.eta.updatedAt=new Date(now+11000).toISOString());
  mutate((value)=>value.eta.expiresAt=new Date(now).toISOString());
  mutate((value)=>value.eta.expiresAt=new Date(now+600001).toISOString());
  mutate((value)=>value.eta.arrival.target='curb');
  mutate((value)=>value.eta.arrival.provisional='false');
  mutate((value)=>value.eta.arrival.pointAt='2026-02-31T12:00:00Z');
  mutate((value)=>value.eta.arrival.lowAt=new Date(now+2000000).toISOString());
  mutate((value)=>value.eta.arrival.pointAt=new Date(now+21600001).toISOString());
  mutate((value)=>value.eta.basis='unknown');
  mutate((value)=>value.eta.basis='past_trips');
  mutate((value)=>value.eta.basis='history_scenario');
  mutate((value)=>value.eta.arrival.highAt=null);
  mutate((value)=>value.eta.state='arrived');
  mutate((value)=>value.url='https://evil.example');
  assert.equal(validateEvents([sample],now,{...preferences,[sample.kind]:false}),false);
  const missing=structuredClone(sample);delete missing.eta;assert.equal(validateEvents([missing],now,preferences),false);
  assert.equal(validateEvents([sample,sample],now,preferences),false);
  assert.equal(validateEvents(Array(6).fill(sample),now,preferences),false);
});
test('reminder delivery is durable and opt-in-only, with unchanged ETA metadata and event-id conflict protection',async()=>{
  const env=environment(),now=Date.now(),oldDevice=await subscription('Old_three_choices'),reminderDevice=await subscription('New_reminder_choices');
  await enrollPush(env,oldDevice.value,sourcePreferences,now-1000);
  await enrollPush(env,reminderDevice.value,{...sourcePreferences,[REMINDER_KINDS[0]]:true,[REMINDER_KINDS[1]]:false},now-1000);
  const sample=reminder(now);assert.deepEqual(await acceptPushEvents(env,[sample],now),[sample.id]);assert.deepEqual(await acceptPushEvents(env,[sample],now),[sample.id]);
  assert.equal(env.DB.sqlite.prepare('SELECT COUNT(*) AS n FROM push_deliveries').get().n,1);
  const row=env.DB.sqlite.prepare('SELECT * FROM push_events WHERE id=?').get(sample.id),payload=pushPayload(row);
  assert.deepEqual(payload.eta,sample.eta);assert.equal(JSON.stringify(payload).includes('Old_three_choices'),false);
  assert.match(payload.body,/ETA/);assert.match(payload.body,/current bus location and traffic/);assert.match(payload.body,/Updated/);
  const conflicting=structuredClone(sample);conflicting.eta.basis='movement_history';await assert.rejects(acceptPushEvents(env,[conflicting],now),/event_conflict/);
  assert.deepEqual(JSON.parse(env.DB.sqlite.prepare('SELECT eta_json FROM push_events').get().eta_json),sample.eta);
});
test('shared reminder presentation labels history-only limits and hides an expired ETA without extrapolation',()=>{
  const now=Date.parse('2026-10-01T12:15:00Z'),format=globalThis.BusArrivalReminders.body;
  const live=reminder(now);assert.match(format(live.kind,live.eta,now),/Morning pickup reminder\. ETA 7:35 AM/);
  const preliminary=reminder(now,{state:'preliminary',basis:'past_trips'});const historyBody=format(preliminary.kind,preliminary.eta,now);assert.match(historyBody,/Preliminary ETA/);assert.match(historyBody,/Based on past trips\. Live bus location and traffic aren’t used\./);assert.doesNotMatch(historyBody,/departure|past arrival times/i);
  const assumedAfternoon=reminder(now,{kind:REMINDER_KINDS[1],state:'preliminary',basis:'past_trips'});assumedAfternoon.eta.assumedDepartureAt=new Date('2026-09-30T21:07:00Z').toISOString();const assumedHistoryBody=format(assumedAfternoon.kind,assumedAfternoon.eta,now);assert.match(assumedHistoryBody,/Based on past trips\. Live bus location and traffic aren’t used\./);assert.match(assumedHistoryBody,/Expected school departure at 4:07 PM \(assumed\)/);
  const assumedMorning=reminder(now,{kind:REMINDER_KINDS[0],state:'conditional',basis:'history_scenario'});assumedMorning.eta.assumedDepartureAt=new Date('2026-09-30T13:20:00Z').toISOString();assert.match(format(assumedMorning.kind,assumedMorning.eta,now),/Expected to leave preceding stop at 8:20 AM \(assumed\)/);
  const assumed=reminder(now,{kind:REMINDER_KINDS[1],state:'conditional',basis:'history_traffic_scenario'});const trafficBody=format(assumed.kind,assumed.eta,now);assert.match(trafficBody,/Afternoon pickup reminder/);assert.match(trafficBody,/Based on past trips and traffic forecast/);assert.match(trafficBody,/Expected school departure .*\(assumed\)/);
  const expired=format(live.kind,live.eta,now+60001);assert.match(expired,/No current ETA/);assert.doesNotMatch(expired,/ETA 7:35|current bus location|Updated/);
  const payload=pushPayload({id:hash('synthetic-expired-forecast'),kind:live.kind,observed_at:now,expires_at:now+120000,eta_json:JSON.stringify(live.eta)});
  // Use an explicitly advanced clock for the server-side send-time expiry gate.
  const realNow=Date.now;try{Date.now=()=>now+60001;const latePayload=pushPayload({id:payload.id,kind:live.kind,observed_at:now,expires_at:now+120000,eta_json:JSON.stringify(live.eta)});assert.match(latePayload.body,/No current ETA/);}finally{Date.now=realNow;}
  assert.deepEqual(live.eta,reminder(now).eta);
});


for (const storageMode of ["r2", "d1"]) test(`Four-delivery ${storageMode} profile bounds a full publish and preserves Sites default`, async () => {
  const { default: worker } = await import("../worker.mjs");
  const env = environment(), now = Date.now();
  env.PUBLISH_SECRET = "synthetic-publisher-secret-long-value-for-budget-test";
  env.PUSH_DELIVERY_BATCH_SIZE = "4";
  if (storageMode === "d1") env.SNAPSHOT_STORAGE = "d1";
  let stored = null, storageOperations = 0, sends = 0;
  env.BUCKET = {
    async get() { storageOperations++; return stored === null ? null : { json: async () => JSON.parse(stored) }; },
    async put(key, value) { storageOperations++; stored = value; },
  };
  for (let index = 0; index < 8; index++) {
    await enrollPush(env, (await subscription(`Budget_device_${index}`)).value, preferences, now - 2000);
  }
  // Exercise first-publish key creation, five new events and actual Web Crypto
  // delivery. Every D1 statement, including statements inside batch, is counted.
  const samples = Array.from({ length: 5 }, (_, index) => event(now - 1000, `budget-event-${index}`));
  const trip = { state: "waiting", updatedAt: null, expiresAt: null, arrival: null, assumedDepartureAt: null, basis: "none", notice: "not_started" };
  const snapshot = {
    schemaVersion: 1, generatedAt: new Date(now).toISOString(), serviceDate: new Date(now).toISOString().slice(0, 10),
    timezoneOffsetMinutes: 0, selectedDirection: "toSchool", trips: { toSchool: trip, fromSchool: trip }, alertAvailability: preferences,
  };
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => { sends++; return new Response(null, { status: 201 }); };
  try {
    const publish = async (events) => {
      const pending = [];
      const response = await worker.fetch(new Request("https://arrival.example/api/publish", {
        method: "POST", headers: { Authorization: `Bearer ${env.PUBLISH_SECRET}`, "Content-Type": "application/json" },
        body: JSON.stringify({ snapshot, events }),
      }), env, { waitUntil(promise) { pending.push(promise); } });
      assert.equal(response.status, 200);
      assert.deepEqual((await response.json()).acceptedEventIds, events.map((item) => item.id));
      await Promise.all(pending);
    };
    env.DB.resetQueryCount();
    await publish(samples);
    assert.equal(sends, 4);
    assert.equal(env.DB.queryCount, storageMode === "d1" ? 43 : 41);
    assert.equal(storageOperations, storageMode === "d1" ? 0 : 2);
    assert.ok(env.DB.queryCount + storageOperations + sends <= 50);
    assert.equal(env.DB.sqlite.prepare("SELECT count(*) AS n FROM push_deliveries WHERE state = 0").get().n, 36);
    await publish([]);
    assert.equal(sends, 8);
    // Invalid configuration stays conservative rather than disabling the cap.
    for (const invalid of ["0", "65", "-1", "4.5", "4 OR 1=1", "", 4]) {
      env.PUSH_DELIVERY_BATCH_SIZE = invalid;
      const before = sends;
      await publish([]);
      assert.equal(sends - before, 4);
    }
    delete env.PUSH_DELIVERY_BATCH_SIZE;
    const before = sends;
    await publish([]);
    assert.equal(sends - before, 4); // the final four of the forty deliveries
    // A fresh event still drains all eight devices in one invocation without
    // the setting, preserving the legacy Sites profile.
    await acceptPushEvents(env, [event(now - 500, "legacy-profile")], now);
    await drainPushDeliveries(env, now);
    assert.equal(sends, 48);
    assert.equal(env.DB.sqlite.prepare("SELECT count(*) AS n FROM push_deliveries WHERE state = 0").get().n, 0);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('reminder text is formatted in the zone carried by the ETA, and the zone is validated', () => {
  const now = Date.UTC(2026, 0, 15, 15, 0, 0);
  const base = reminder(now).eta;
  const text = (timezone) => globalThis.BusArrivalReminders.body(REMINDER_KINDS[0], { ...base, ...(timezone ? { timezone } : {}) }, now);
  assert.match(text('Pacific/Honolulu'), /ETA 5:20 AM/);
  assert.match(text('America/New_York'), /ETA 10:20 AM/);
  assert.equal(globalThis.BusArrivalReminders.validEta({ ...base, timezone: 'America/New_York' }, new Date(now).toISOString()), true);
  assert.equal(globalThis.BusArrivalReminders.validEta({ ...base, timezone: 'Not/AZone' }, new Date(now).toISOString()), false);
  assert.equal(globalThis.BusArrivalReminders.validEta({ ...base, extra: 1 }, new Date(now).toISOString()), false);
});
test("observed-position events may live 300 s, reminders stay capped at 120 s",()=>{
  const now=Date.now(),life=(e,ms)=>({...e,expiresAt:new Date(Date.parse(e.observedAt)+ms).toISOString()});
  for(const kind of ALERT_KINDS.filter((k)=>!REMINDER_KINDS.includes(k))){
    assert.equal(validateEvents([life(event(now,"a",kind),300000)],now,preferences),true);
    assert.equal(validateEvents([life(event(now,"b",kind),301000)],now,preferences),false);
  }
  const r=reminder(now,{state:'live',basis:'movement_traffic'});
  assert.equal(validateEvents([life(r,120000)],now,preferences),true);
  assert.equal(validateEvents([life(r,121000)],now,preferences),false);
});
test("a 300 s observed-position event is sent with a push-service TTL beyond 120 s",async()=>{
  const env=environment(),own=await subscription(),now=Date.now();await ensurePushKey(env,now);await enrollPush(env,own.value,preferences,now-2000);
  const sample={...event(now-1000),expiresAt:new Date(now-1000+300000).toISOString()};
  assert.deepEqual(await acceptPushEvents(env,[sample],now),[sample.id]);let ttl=0;
  await drainPushDeliveries(env,now,async(endpoint,options)=>{ttl=Number(options.headers.TTL);return new Response(null,{status:201});});
  assert.ok(ttl>120&&ttl<=300,`ttl ${ttl}`);
});
