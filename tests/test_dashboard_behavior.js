const { test } = require("node:test");
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const source = fs.readFileSync("dashboard_assets/app.js", "utf8");
const ids = ["date", "clock", "direction", "service", "arrival", "target", "evidence", "leave", "travel", "phone", "health", "candidates", "outcomes", "scores", "record", "event", "uncertainty", "message"];
function makeElement() { return { textContent: "", value: "", hidden: false, children: [], style: {}, replaceChildren() { this.children = []; }, append(child) { this.children.push(child); }, prepend(child) { this.children.unshift(child); }, before() {} }; }

async function render(outlook, lastKnown, terminal = false, telemetryHealth = null) {
  const elements = Object.fromEntries(ids.map((id) => [id, makeElement()]));
  elements.direction.value = "fromSchool"; elements.travel.value = "6"; elements.event.value = "curb";
  const document = { getElementById: (id) => elements[id], createElement: () => makeElement() };
  const defaultOutlook = { schemaVersion: 3, outlookKind: "point_forecast", currentState: "current", issuedAt: "2026-09-16T20:00:00Z", predictedArrivalAt: "2026-09-16T20:10:00Z", targetEvent: "geofence", method: "historical_route", evidenceStatus: "current", statusReason: "selected", confidencePercent: null, candidateEstimates: [], exclusionReasons: [], provenance: { gps: { ageSeconds: 30 }, traffic: { state: "unavailable", disposition: "unavailable" } } };
  const empty = { calendar: { status: "normal" }, run: null, latestCurrentOutlook: null, latestCurrentGeofenceOutlook: null, latestCurrentCurbOutlook: null, latestGpsFix: null, latestReceivedObservation: null, outcomes: [] };
  const run = { phase: terminal ? "completed" : "tracking", serviceDate: "2026-09-16", direction: "fromSchool", journeyId: "synthetic-journey", assignmentTargetHash: "synthetic-target", arrivalConfirmed: terminal, samplesLogged: 1, telemetryHealth, requestBudget: { attempts: 0, maxAttempts: 20 } };
  const payload = { date: "2026-09-16", timezone: "America/Chicago", scores: { byMethod: {} }, phone_url: "", toSchool: empty, fromSchool: { ...empty, run, latestCurrentOutlook: outlook || null, latestCurrentGeofenceOutlook: outlook || null, lastKnownGoogleEstimate: lastKnown || null } };
  const FakeDate = class extends Date { constructor(...args) { super(...(args.length ? args : ["2026-09-16T20:00:00Z"])); } static now() { return Date.parse("2026-09-16T20:00:00Z"); } };
  const context = { document, location: { hash: "", pathname: "/" }, sessionStorage: { setItem() {}, getItem() { return "synthetic"; } }, history: { replaceState() {} }, fetch: () => Promise.resolve({ ok: true, json: async () => payload }), AbortController: class { abort() {} }, setTimeout() { return 1; }, clearTimeout() {}, setInterval() {}, Intl, Date: FakeDate, console };
  vm.createContext(context); vm.runInContext(source, context);
  await new Promise((resolve) => setImmediate(resolve));
  return { evidence: elements.evidence.textContent, arrival: elements.arrival.textContent, target: elements.target.textContent, health: elements.health.textContent };
}

test("dashboard behavior", async () => {
  const raw = await render({ outlookKind: "point_forecast", currentState: "current", issuedAt: "2026-09-16T20:00:00Z", predictedArrivalAt: "2026-09-16T20:10:00Z", targetEvent: "geofence", method: "google_traffic", evidenceStatus: "current", statusReason: "selected", candidateEstimates: [], exclusionReasons: [], provenance: { gps: { ageSeconds: 30 }, traffic: { state: "fresh", disposition: "used", durationSeconds: 600 } } });
  assert.match(raw.target, /Family Stop geofence · Google driving-time estimate/); assert.match(raw.evidence, /Bus stops and waiting may add time/);
  const adjusted = await render({ outlookKind: "point_forecast", currentState: "current", issuedAt: "2026-09-16T20:00:00Z", predictedArrivalAt: "2026-09-16T20:10:00Z", targetEvent: "geofence", method: "traffic_adjusted_route", evidenceStatus: "current", statusReason: "selected", candidateEstimates: [{ name: "google_traffic", estimateMinutes: 10 }], exclusionReasons: [], provenance: { gps: { ageSeconds: 30 }, traffic: { state: "fresh", disposition: "used", durationSeconds: 600 } } });
  assert.match(adjusted.target, /traffic-adjusted route/); assert.match(adjusted.evidence, /Traffic: traffic used for adjustment/);
  const partialChain = await render({ outlookKind: "point_forecast", currentState: "current", issuedAt: "2026-09-16T20:00:00Z", predictedArrivalAt: "2026-09-16T20:20:00Z", targetEvent: "geofence", method: "traffic_adjusted_route", evidenceStatus: "current", statusReason: "selected", candidateEstimates: [], exclusionReasons: [], provenance: { gps: { ageSeconds: 20 }, traffic: { state: "fresh", disposition: "used", requestShape: "leg_route", coverageState: "partial" }, remainingJourney: { trafficCoverage: "partial", coveredLegCount: 1, historicalFillLegCount: 2 } } });
  assert.match(partialChain.evidence, /sequential chain partial; historical fill used/);
  const stale = await render(null, { arrivalAt: "2026-09-16T20:10:00Z", reason: "traffic_spatially_incompatible", state: "traffic_spatially_incompatible", evidenceAgeSeconds: 240 });
  assert.match(stale.arrival, /Last known Google estimate/); assert.match(stale.evidence, /traffic spatially incompatible/); assert.match(stale.evidence, /240s/);
  const mixed = await render({ outlookKind: "point_forecast", currentState: "current", issuedAt: "2026-09-16T20:00:00Z", predictedArrivalAt: "2026-09-16T20:15:00Z", targetEvent: "geofence", method: "historical_route", evidenceStatus: "current", statusReason: "selected", candidateEstimates: [], exclusionReasons: [], provenance: { gps: { ageSeconds: 30 }, traffic: { state: "fresh", disposition: "considered_not_used" } } }, { arrivalAt: "2026-09-16T20:10:00Z", reason: "traffic_stale", state: "traffic_stale", evidenceAgeSeconds: 240 });
  assert.match(mixed.arrival, /3:15 PM/); assert.match(mixed.evidence, /Last known Google estimate/); assert.match(mixed.evidence, /traffic stale/);
  const currentTraffic = await render({ outlookKind: "point_forecast", currentState: "current", issuedAt: "2026-09-16T20:00:00Z", predictedArrivalAt: "2026-09-16T20:10:00Z", targetEvent: "geofence", method: "google_traffic", evidenceStatus: "current", statusReason: "selected", candidateEstimates: [], exclusionReasons: [], provenance: { gps: { ageSeconds: 30 }, traffic: { state: "fresh", disposition: "used" } } }, { arrivalAt: "2026-09-16T20:05:00Z", reason: "traffic_stale", state: "traffic_stale", evidenceAgeSeconds: 240 });
  assert.match(currentTraffic.target, /Google driving-time estimate/); assert.doesNotMatch(currentTraffic.evidence, /Last known Google estimate/);
  const overdue = await render(null, { arrivalAt: "2026-09-16T19:10:00Z", reason: "arrival_unknown", state: "overdue", evidenceAgeSeconds: 3600 });
  assert.match(overdue.arrival, /Arrival unknown/); assert.match(overdue.arrival, /2:10 PM/);
  const terminal = await render(null, null, true); assert.match(terminal.arrival, /No current arrival outlook/); assert.doesNotMatch(terminal.evidence, /Last known/);
  const staleGps = await render(null, null, false, { state: "stale_gps", observedFixAgeSeconds: 1620, freshGpsReceiptAgeSeconds: 1620, lastApiResponseAgeSeconds: 2 });
  assert.match(staleGps.health, /collecting observations/); assert.match(staleGps.health, /GPS stale — live ETA unavailable/); assert.match(staleGps.health, /observed fix 27m ago/); assert.match(staleGps.health, /API response 2s ago/);
  assert.doesNotMatch(staleGps.health, /synthetic-target|synthetic-journey/);
  const unknownGpsAge = await render(null, null, false, { state: "no_current_fix", observedFixAgeSeconds: null, freshGpsReceiptAgeSeconds: null, lastApiResponseAgeSeconds: null });
  assert.match(unknownGpsAge.health, /GPS missing — live ETA unavailable/); assert.doesNotMatch(unknownGpsAge.health, /0s ago/);
  const waiting = await render({ outlookKind: "point_forecast", currentState: "current", issuedAt: "2026-09-16T20:00:00Z", predictedArrivalAt: "2026-09-16T20:10:00Z", predictedArrivalLowAt: "2026-09-16T20:09:00Z", predictedArrivalHighAt: "2026-09-16T20:20:00Z", intervalState: "waiting_at_preceding_stop", targetEvent: "geofence", method: "route_history_current", evidenceStatus: "current", statusReason: "selected", candidateEstimates: [], exclusionReasons: [], provenance: { gps: { ageSeconds: 30 }, traffic: { state: "unavailable", disposition: "unavailable" } } });
  assert.match(waiting.arrival, /3:10 PM at the earliest/);
  console.log("dashboard behavior checks passed");
});
