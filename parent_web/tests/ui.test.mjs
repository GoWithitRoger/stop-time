import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import worker from "../worker.mjs";
import { validateSnapshot } from "../snapshot.mjs";

const source = await readFile(new URL("../public/app.js", import.meta.url), "utf8");
const NOW = Date.parse("2026-09-30T16:00:00.000Z");
const iso = (delta = 0) => new Date(NOW + delta).toISOString();

function element() {
  const listeners = {};
  const classes = new Set();
  return {
    children: [], _text: "",
    get textContent() { return this.children.length ? this.children.map((child) => child.textContent).join("") : this._text; },
    set textContent(value) { this._text = value; this.children = []; },
    replaceChildren(...children) { this._text = ""; this.children = children; },
    value: "", hidden: false, disabled: false, tabIndex: 0, dataset: {}, attributes: {}, listeners,
    classList: {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
      toggle(name, force) { const on = force === undefined ? !classes.has(name) : Boolean(force); if (on) classes.add(name); else classes.delete(name); return on; },
    },
    addEventListener(name, callback) { listeners[name] = callback; },
    setAttribute(name, value) { this.attributes[name] = value; },
    focus() {},
    querySelector() { return element(); },
  };
}

function trip(state = "live", overrides = {}) {
  return {
    state,
    updatedAt: iso(-60_000),
    expiresAt: iso(60_000),
    arrival: state === "live" ? {
      pointAt: iso(5 * 60_000), lowAt: iso(4 * 60_000), highAt: iso(6 * 60_000),
      target: "near_stop", provisional: false,
    } : null,
    assumedDepartureAt: null,
    basis: "movement_traffic",
    notice: null,
    ...overrides,
  };
}

function morningArrival(status = "pickup_arrived", updatedAt = iso(-60_000)) {
  const overrides = { updatedAt, expiresAt: null, arrival: null };
  if (status) overrides.morningStatus = { state: status, updatedAt };
  return trip("arrived", overrides);
}

function snapshot(toSchool = trip(), fromSchool = trip("waiting"), overrides = {}) {
  return {
    schemaVersion: 1,
    generatedAt: iso(),
    serviceDate: "2026-09-30",
    timezoneOffsetMinutes: 0,
    selectedDirection: "toSchool",
    trips: { toSchool, fromSchool },
    ...overrides,
  };
}

function vehicleObservation(overrides = {}) {
  return { schemaVersion: 1, serviceDate: "2026-09-30", direction: "toSchool", mode: "verified_vehicle_recovery",
    assignmentConfirmed: false, assignmentVerifiedAt: iso(-30_000), updatedAt: iso(-10_000), sourceFixAt: iso(-20_000),
    expiresAt: iso(160_000), gpsAgeSeconds: 10, straightLineMiles: 1.25, state: "fresh", reason: "assignment_unconfirmed", ...overrides };
}

async function mount({ responses = [], initialResponse, now = NOW } = {}) {
  const ids = [
    "login-view", "arrival-view", "login-error", "access-code", "login-form", "status-label", "status-dot", "freshness",
    "evidence-caption", "estimate-kicker", "estimate-time", "estimate-countdown", "estimate-range", "trip-events", "estimate-message", "basis-line", "departure-note", "departure-line",
    "service-date", "trip-period", "connection-error", "weather-note", "traffic-note", "next-trip-note", "limitation", "estimate-heading", "trip-progress", "progress-bus", "progress-caption", "progress-stage-0", "progress-stage-1", "progress-stage-2", "progress-label-0", "progress-label-1", "progress-label-2", "progress-leg-0", "progress-leg-1", "tab-toSchool", "tab-fromSchool", "signout", "refresh",
    "collector-notice", "collector-warning", "last-success",
  ];
  const elements = Object.fromEntries(ids.map((id) => [id, element()]));
  elements["login-view"].hidden = true;
  elements["arrival-view"].hidden = false;
  elements["tab-toSchool"].dataset.direction = "toSchool";
  elements["tab-fromSchool"].dataset.direction = "fromSchool";
  elements["login-form"].querySelector = () => element();
  const tabs = [elements["tab-toSchool"], elements["tab-fromSchool"]];
  const intervals = [];
  const documentListeners = {};
  const queued = [...responses];
  let currentTime = now;
  let statusRequests = 0;
  const fakeFetch = async (url, options = {}) => {
    statusRequests += 1;
    if (statusRequests === 1) {
      if (initialResponse !== undefined) return { status: 200, ok: true, json: async () => initialResponse };
      return { status: 200, ok: true, json: async () => snapshot() };
    }
    if (queued.length) {
      const response = queued.shift();
      if (response instanceof Error) throw response;
      if (typeof response === "function") return response(url, options);
      return response;
    }
    return { status: 200, ok: true, json: async () => snapshot() };
  };
  const RealDate = Date;
  class FakeDate extends RealDate {
    constructor(...args) { super(...(args.length ? args : [currentTime])); }
    static now() { return currentTime; }
  }
  const context = {
    document: { getElementById: (id) => elements[id], querySelectorAll: () => tabs, createElement: () => element(), createTextNode: (textContent) => ({ textContent }), addEventListener: (name, listener) => { documentListeners[name] = listener; } },
    location: { search: "" },
    URLSearchParams,
    fetch: fakeFetch,
    AbortController,
    AbortSignal,
    Intl,
    Date: FakeDate,
    setTimeout: (fn) => ({ fn }),
    clearTimeout() {},
    setInterval: (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; },
    console,
  };
  vm.runInNewContext(source, context, { filename: "app.js" });
  await new Promise((resolve) => setImmediate(resolve));
  return {
    elements,
    async expireSession() { documentListeners['arrival-session-expired'](); await new Promise((resolve) => setImmediate(resolve)); },
    async poll() { const timer = intervals.find((entry) => entry.ms === 30_000); await timer.fn(); await new Promise((resolve) => setImmediate(resolve)); },
    async tickRender(ms = 15_000) { currentTime += ms; const timer = intervals.find((entry) => entry.ms === 15_000); timer.fn(); await new Promise((resolve) => setImmediate(resolve)); },
    advance(ms) { currentTime += ms; },
    intervals,
  };
}

function events(elements) { return elements["trip-events"].children.map((item) => item.children.map((part) => part.textContent).join(" ")); }
function hasClock(elements) { return /\d+:\d{2}/.test(elements["estimate-time"].textContent); }

for (const sessionEnd of ['signout', 'expiry']) {
  for (const delayed of ['response', 'body', 'failure']) {
    test(`${sessionEnd} keeps the private view hidden after an older status ${delayed}`, async () => {
      let complete, reject;
      const pending = new Promise((resolve, fail) => { complete = resolve; reject = fail; });
      const response = { status: 200, ok: true, json: async () => snapshot() };
      const ui = await mount({ responses: [
        () => delayed === 'body' ? { ...response, json: () => pending } : pending,
        { status: 200, ok: true },
      ] });
      await ui.poll();
      if (sessionEnd === 'signout') await ui.elements.signout.listeners.click();
      else await ui.expireSession();
      assert.equal(ui.elements['arrival-view'].hidden, true);
      assert.equal(ui.elements['login-view'].hidden, false);
      const loginMessage = ui.elements['login-error'].textContent;

      if (delayed === 'failure') reject(new Error('old request failed'));
      else complete(delayed === 'body' ? snapshot() : response);
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(ui.elements['arrival-view'].hidden, true);
      assert.equal(ui.elements['login-view'].hidden, false);
      assert.equal(ui.elements['login-error'].textContent, loginMessage);
    });
  }
}

test("date and selected trip are explicit with current arrival and basis", async () => {
  const ui = await mount();
  assert.equal(ui.elements["service-date"].textContent, "Wednesday, Sep 30");
  assert.equal(ui.elements["estimate-time"].textContent, "4:05 PM");
  assert.equal(ui.elements["weather-note"].textContent, "");
  assert.equal(ui.elements["basis-line"].textContent, "Bus location and traffic");
  assert.match(ui.elements["freshness"].textContent, /1 min ago/);
});

test("fresh recovered vehicle location states its unconfirmed route and original fix age", async () => {
  const data = snapshot(trip("waiting"), trip("waiting"), { vehicleObservation: vehicleObservation() });
  const ui = await mount({ initialResponse: data });
  assert.equal(ui.elements["estimate-heading"].textContent, "Bus location");
  assert.equal(ui.elements["estimate-time"].textContent, "1.25 miles from the stop");
  assert.equal(ui.elements["basis-line"].textContent, "Straight-line distance · not an ETA");
  assert.equal(ui.elements["estimate-message"].textContent, "Today’s route isn’t confirmed yet.");
  assert.match(ui.elements["freshness"].textContent, /\d{1,2}:\d{2} (?:AM|PM) · Location updated/);
  assert.match(ui.elements["freshness"].textContent, /Location updated (?:just now|less than a minute ago)/);
  await ui.tickRender(60_000);
  assert.match(ui.elements["freshness"].textContent, /Location updated 1 min ago/);
});

test("fresh recovery replaces stale collector warning with partial recovery and labels both clocks", async () => {
  const health = { state: "collector_failed", checkedAt: iso(-30_000), lastSuccessAt: iso(-86_400_000) };
  const current = vehicleObservation({ sourceFixAt: iso(-20_000), updatedAt: iso(-10_000) });
  const ui = await mount({ initialResponse: snapshot(trip("waiting", { collectorHealth: health }), trip("waiting"), { vehicleObservation: current }) });
  assert.equal(ui.elements["collector-notice"].hidden, false);
  assert.equal(ui.elements["collector-warning"].textContent, "The bus’s location is updating, but today’s route isn’t confirmed yet, so there’s no arrival estimate.");
  assert.doesNotMatch(ui.elements["collector-warning"].textContent, /Restore|paused|Partial|assignment/i);
  assert.match(ui.elements["last-success"].textContent, /^Bus location updated:/);
});

test("expired recovery does not claim a live location or partial recovery", async () => {
  const health = { state: "collector_failed", checkedAt: iso(-30_000), lastSuccessAt: iso(-86_400_000) };
  const current = vehicleObservation({ expiresAt: iso(5_000) });
  const ui = await mount({ initialResponse: snapshot(trip("waiting", { collectorHealth: health }), trip("waiting"), { vehicleObservation: current }) });
  ui.advance(6_000);
  await ui.tickRender(0);
  assert.doesNotMatch(ui.elements["collector-warning"].textContent, /location is updating|route isn’t confirmed/i);
  assert.equal(ui.elements["collector-warning"].textContent, "Today’s trip isn’t confirmed yet. Still checking.");
  assert.doesNotMatch(ui.elements["estimate-time"].textContent, /miles from the stop/);
});

test("a credentials failure shows parent wording with no restore instructions", async () => {
  const health = { state: "credentials_unavailable", checkedAt: iso(-30_000), lastSuccessAt: iso(-86_400_000) };
  const ui = await mount({ initialResponse: snapshot(trip("waiting", { collectorHealth: health }), trip("waiting")) });
  assert.equal(ui.elements["collector-warning"].textContent, "Live updates are paused right now.");
  assert.doesNotMatch(ui.elements["collector-warning"].textContent, /collector|sign-in|restore/i);
});

test("recovery location never replaces a confirmed arrival, no-service state or current forecast", async () => {
  const forecast = await mount({ initialResponse: snapshot(trip(), trip("waiting"), { vehicleObservation: vehicleObservation() }) });
  assert.equal(forecast.elements["estimate-time"].textContent, "4:05 PM");
  const arrived = await mount({ initialResponse: snapshot(morningArrival(), trip("waiting"), { vehicleObservation: vehicleObservation() }) });
  assert.equal(arrived.elements["estimate-heading"].textContent, "Arrived at bus stop");
  const noService = await mount({ initialResponse: snapshot(trip("no_service", { expiresAt: null, basis: "none" }), trip("waiting"), { vehicleObservation: vehicleObservation() }) });
  assert.equal(noService.elements["estimate-time"].textContent, "No service today");
});

test("conditional estimate displays window and departure assumption without disclosure control", async () => {
  const ui = await mount({initialResponse:snapshot(trip("conditional", {
    arrival:{pointAt:null,lowAt:iso(19*60000),highAt:iso(25*60000),target:"near_stop",provisional:true},
    assumedDepartureAt:iso(10*60000),basis:"traffic_scenario"
  }))});
  assert.equal(ui.elements["estimate-time"].textContent,"4:19–4:25 PM");
  assert.equal(ui.elements["status-label"].textContent,"Preliminary estimate");
  assert.deepEqual(events(ui.elements),["Expected to leave previous stop 4:10 PM"]);
  assert.equal(ui.elements["basis-line"].textContent,"Expected departure and traffic forecast");
});

test("history-only morning estimate avoids departure claims and names missing live evidence", async () => {
  const ui = await mount({initialResponse:snapshot(trip("preliminary", {
    arrival:{pointAt:iso(5*60000),lowAt:iso(3*60000),highAt:iso(7*60000),target:"near_stop",provisional:true},
    assumedDepartureAt:null,basis:"past_trips"
  }))});
  assert.equal(ui.elements["status-label"].textContent,"Preliminary estimate");
  assert.equal(ui.elements["basis-line"].textContent,"Past arrival times");
  assert.equal(ui.elements["estimate-message"].textContent,"Live bus location and traffic aren’t used.");
  assert.deepEqual(events(ui.elements),[]);
  assert.doesNotMatch(ui.elements["estimate-message"].textContent,/departure|past arrival times/i);
});

test("afternoon history estimate preserves a supplied expected departure", async () => {
  const afternoon=snapshot(trip("waiting"),trip("preliminary", {
    arrival:{pointAt:iso(30*60000),lowAt:iso(28*60000),highAt:iso(32*60000),target:"near_stop",provisional:true},
    assumedDepartureAt:iso(7*60000),basis:"past_trips"
  }),{selectedDirection:"fromSchool"});
  const ui=await mount({initialResponse:afternoon});
  assert.equal(ui.elements["trip-period"].textContent,"Afternoon");
  assert.equal(ui.elements["basis-line"].textContent,"Past arrival times");
  assert.equal(ui.elements["estimate-message"].textContent,"Live bus location and traffic aren’t used.");
  assert.deepEqual(events(ui.elements),["Expected to leave school 4:07 PM"]);
  assert.equal(ui.elements["trip-events"].children[0].className,"is-expected");
});

test("sparse weather wording follows the selected trip and hides expired or irrelevant context", async()=>{
  const observed={condition:'rain',source:'observed',issuedAt:iso(-20*60000),validFrom:iso(-20*60000),validUntil:iso(40*60000)};
  const forecast={condition:'wind',source:'forecast',issuedAt:iso(-60*60000),validFrom:iso(4*60000),validUntil:iso(6*60000)};
  const morning=snapshot(trip(),trip('waiting'),{weather:{toSchool:observed,fromSchool:forecast}});
  const ui=await mount({initialResponse:morning});
  assert.equal(ui.elements['weather-note'].textContent,'Rain reported nearby');
  assert.equal(ui.elements['estimate-time'].textContent,'4:05 PM');

  const afternoon=snapshot(trip('waiting'),trip('live'),{selectedDirection:'fromSchool',weather:{toSchool:observed,fromSchool:forecast}});
  const later=await mount({initialResponse:afternoon});
  assert.equal(later.elements['weather-note'].textContent,'Wind forecast around arrival');

  const clear=await mount({initialResponse:snapshot(trip(),trip('waiting'),{weather:{toSchool:{...observed,condition:'clear'},fromSchool:null}})});
  assert.equal(clear.elements['weather-note'].textContent,'');
  const expired=await mount({initialResponse:snapshot(trip(),trip('waiting'),{weather:{toSchool:{...observed,validUntil:iso(-1)},fromSchool:null}})});
  assert.equal(expired.elements['weather-note'].textContent,'');
  await ui.tickRender(91*60000);
  assert.equal(ui.elements['weather-note'].textContent,'');
});

test("history plus traffic forecast keeps its traffic and departure basis accurate", async () => {
  const ui=await mount({initialResponse:snapshot(trip("conditional", {
    arrival:{pointAt:iso(20*60000),lowAt:iso(18*60000),highAt:iso(22*60000),target:"near_stop",provisional:true},
    assumedDepartureAt:iso(5*60000),basis:"history_traffic_scenario"
  }))});
  assert.equal(ui.elements["basis-line"].textContent,"Past trips and traffic forecast");
  assert.equal(ui.elements["departure-note"].hidden,false);
  assert.doesNotMatch(ui.elements["estimate-message"].textContent,/Live bus location and traffic aren’t used/);
});

test("morning arrival milestones use their exact labels and original clock", async () => {
  const labels = {
    pickup_arrived: "Arrived at bus stop",
    pickup_departed: "Arrived at bus stop",
    school_arrived: "Arrived at school",
  };
  for (const [state, label] of Object.entries(labels)) {
    const ui = await mount({initialResponse:snapshot(morningArrival(state))});
    assert.equal(ui.elements["trip-period"].textContent,"Morning");
    assert.equal(ui.elements["status-label"].textContent,label);
    assert.equal(ui.elements["estimate-time"].textContent,"3:59 PM");
    assert.equal(ui.elements["estimate-message"].textContent,"");
    assert.deepEqual(events(ui.elements),["Arrived at bus stop 3:59 PM",...(state==='pickup_departed'?['Departed bus stop 3:59 PM']:state==='school_arrived'?['Arrived at school 3:59 PM']:[])]);
  }

  const legacy = await mount({initialResponse:snapshot(morningArrival(null))});
  assert.equal(legacy.elements["status-label"].textContent,"Arrived at bus stop");
  assert.equal(legacy.elements["estimate-time"].textContent,"3:59 PM");
});

test("a passing clock does not invent a later morning status", async () => {
  const ui = await mount({initialResponse:snapshot(morningArrival("pickup_arrived"))});
  await ui.tickRender(30 * 60_000);
  assert.equal(ui.elements["trip-period"].textContent,"Morning");
  assert.equal(ui.elements["status-label"].textContent,"Arrived at bus stop");
  assert.equal(ui.elements["estimate-time"].textContent,"3:59 PM");
});

test("a recent 11:59 snapshot uses the current afternoon forecast at 12:01 Central", async () => {
  const stamp=(value)=>new Date(value).toISOString();
  const storedMorning=morningArrival("pickup_arrived",stamp("2026-09-30T16:55:00.000Z"));
  const snapshotAt1159=snapshot(storedMorning,trip("live",{
    updatedAt:stamp("2026-09-30T16:58:00.000Z"),expiresAt:stamp("2026-09-30T17:05:00.000Z"),
    arrival:{pointAt:stamp("2026-09-30T17:10:00.000Z"),lowAt:stamp("2026-09-30T17:09:00.000Z"),highAt:stamp("2026-09-30T17:11:00.000Z"),target:"near_stop",provisional:false}
  }),{generatedAt:stamp("2026-09-30T16:59:00.000Z"),serviceDate:"2026-09-30",timezoneOffsetMinutes:-300,selectedDirection:"toSchool"});
  const ui=await mount({initialResponse:snapshotAt1159,now:Date.parse("2026-09-30T17:01:00.000Z")});
  assert.equal(ui.elements["trip-period"].textContent,"Afternoon");
  assert.equal(ui.elements["status-label"].textContent,"Estimated arrival");
  assert.equal(ui.elements["estimate-time"].textContent,"12:10 PM");
  assert.equal(ui.elements["basis-line"].textContent,"Bus location and traffic");
  assert.deepEqual(snapshotAt1159.trips.toSchool.morningStatus,{state:"pickup_arrived",updatedAt:"2026-09-30T16:55:00.000Z"});
});

test("automatic polling follows server selection without tabs", async () => {
  const next=snapshot(trip(),trip("live",{basis:"movement_history"}),{selectedDirection:"fromSchool"});
  const ui=await mount({responses:[{status:200,ok:true,json:async()=>next}]});
  await ui.poll();
  assert.match(ui.elements["trip-period"].textContent,/Afternoon/);
  assert.equal(ui.elements["basis-line"].textContent,"Bus location and past trips");
});

test("paused upload and aging forecast preserve the last clock and basis", async () => {
  const ui=await mount({initialResponse:snapshot(trip(),trip("waiting"),{generatedAt:iso(-301000)})});
  assert.equal(ui.elements["estimate-time"].textContent,"4:05 PM");
  assert.equal(ui.elements["basis-line"].hidden,false);
  assert.equal(ui.elements["basis-line"].textContent,"Bus location and traffic");
  assert.equal(ui.elements["status-label"].textContent,"Last estimate");
  assert.equal(ui.elements["estimate-message"].textContent,"Updates paused.");
  const expires=await mount({initialResponse:snapshot(trip("live",{expiresAt:iso(5000)}))});
  assert.equal(hasClock(expires.elements),true);
  await expires.tickRender(6000);
  assert.equal(expires.elements["estimate-time"].textContent,"4:05 PM");
  assert.equal(expires.elements["status-label"].textContent,"Last estimate");
  assert.equal(expires.elements["estimate-message"].textContent,"");
  assert.match(expires.elements["freshness"].textContent,/1 min ago/);
});

test("new service date invalidates yesterday's arrival", async () => {
  const ui=await mount({initialResponse:snapshot(trip("arrived"),trip("arrived"),{selectedDirection:"fromSchool",serviceDate:"2026-09-29"})});
  assert.equal(ui.elements["estimate-time"].textContent,"Estimate unavailable");
  assert.equal(ui.elements["status-label"].textContent,"Updates paused");
});

test("connection failure keeps the last estimate and expired session returns to code form", async () => {
  const ui=await mount({initialResponse:snapshot(trip(),trip("waiting"),{generatedAt:iso(-301000)}),responses:[new Error("offline")]});
  await ui.poll();assert.equal(ui.elements["estimate-time"].textContent,"4:05 PM");
  assert.equal(ui.elements["status-label"].textContent,"Last estimate");
  assert.equal(ui.elements["estimate-message"].textContent,"Updates paused.");
  const unauth=await mount({responses:[{status:401,ok:false}]});
  await unauth.poll();assert.equal(unauth.elements["login-view"].hidden,false);assert.equal(unauth.elements["arrival-view"].hidden,true);
});


test("passed point and window stay visible without implying arrival", async()=>{
  const ui=await mount({initialResponse:snapshot(trip("stale",{
    updatedAt:iso(-20*60000),expiresAt:iso(-18*60000),notice:"arrival_unknown",
    arrival:{pointAt:iso(-5*60000),lowAt:iso(-7*60000),highAt:iso(-3*60000),target:"near_stop",provisional:true}
  }))});
  assert.equal(ui.elements["status-label"].textContent,"Last estimate");
  assert.equal(ui.elements["estimate-time"].textContent,"3:55 PM");
  assert.equal(ui.elements["estimate-message"].textContent,"Arrival hasn’t been confirmed.");
  assert.equal(ui.elements["estimate-range"].textContent,"Range 3:53–3:57");
  assert.match(ui.elements["freshness"].textContent,/20 min ago/);
  await ui.tickRender(60*60000);
  assert.equal(ui.elements["trip-period"].textContent,"Afternoon");
  assert.equal(ui.elements["estimate-time"].textContent,"Estimate unavailable");
});

test("same-day arrival and no-service remain authoritative through connection failure", async()=>{
  for(const state of ['arrived','no_service']){
    const ui=await mount({initialResponse:snapshot(trip('waiting'),trip(state),{selectedDirection:'fromSchool'}),responses:[new Error('offline')]});
    await ui.poll();
    assert.equal(ui.elements['status-label'].textContent,state==='arrived'?'Arrived at bus stop':'Service status');
    assert.doesNotMatch(ui.elements['estimate-message'].textContent,/expired|paused/i);
  }
});

test("login page gives the access instruction and the arrival view reads date, estimate, status", async () => {
 const html=await readFile(new URL("../public/index.html",import.meta.url),"utf8");
 assert.match(html,/Enter the shared code to access the website\./);
 assert.ok(html.indexOf('id="service-date"')<html.indexOf('id="estimate-time"'));
 assert.ok(html.indexOf('id="estimate-time"')<html.indexOf('id="status-label"'));
});

test("arrived state gives the actual clock priority with one status and a visible area caveat", async()=>{
  const ui=await mount({initialResponse:snapshot(trip('waiting'),trip('arrived'),{selectedDirection:'fromSchool'})});
  assert.equal(ui.elements['estimate-time'].textContent,'3:59 PM');
  assert.match(ui.elements['next-trip-note'].textContent,/midnight/);
  assert.equal(ui.elements['status-label'].textContent,'Arrived at bus stop');
  assert.equal(ui.elements['estimate-time'].classList.contains('is-message'),false);
  assert.equal(ui.elements['estimate-time'].children[1].className,'time-period');
  assert.equal(ui.elements['basis-line'].textContent,'');
  assert.equal(ui.elements['freshness'].textContent,'');
  assert.equal(ui.elements['evidence-caption'].hidden,true);
  assert.equal(ui.elements['estimate-message'].textContent,'');
  assert.deepEqual(events(ui.elements),['Arrived at bus stop 3:59 PM']);
  assert.equal(ui.elements['limitation'].textContent,'');
});

test("arrived without a recorded clock does not invent one", async()=>{
  const ui=await mount({initialResponse:snapshot(trip('waiting'),trip('arrived',{updatedAt:null}),{selectedDirection:'fromSchool'})});
  assert.equal(ui.elements['estimate-time'].textContent,'Time unavailable');
  assert.equal(ui.elements['status-label'].textContent,'Arrived at bus stop');
  assert.equal(ui.elements['estimate-time'].classList.contains('is-message'),true);
});

test("polling from arrival to live restores evidence and the range", async()=>{
  const arrived=snapshot(trip('waiting'),trip('arrived'),{selectedDirection:'fromSchool'});
  const live=snapshot(trip('waiting'),trip('live'),{selectedDirection:'fromSchool'});
  const ui=await mount({initialResponse:arrived,responses:[{status:200,ok:true,json:async()=>live}]});
  await ui.poll();
  assert.equal(ui.elements['evidence-caption'].hidden,false);
  assert.equal(ui.elements['basis-line'].textContent,'Bus location and traffic');
  assert.equal(ui.elements['estimate-time'].textContent,'4:05 PM');
  assert.equal(ui.elements['estimate-range'].textContent,'Range 4:04–4:06');
  assert.equal(ui.elements['estimate-message'].textContent,'');
  assert.equal(ui.elements['limitation'].textContent,'');
});

test("live arrival clears its former range and evidence", async()=>{
  const arrived=snapshot(trip('waiting'),trip('arrived'),{selectedDirection:'fromSchool'});
  const ui=await mount({responses:[{status:200,ok:true,json:async()=>arrived}]});
  await ui.poll();
  assert.equal(ui.elements['estimate-range'].textContent,'');
  assert.equal(ui.elements['estimate-time'].textContent,'3:59 PM');
  assert.match(ui.elements['next-trip-note'].textContent,/midnight/);
  assert.equal(ui.elements['evidence-caption'].hidden,true);
});

test("parent page does not request device location or use local storage", () => {
  assert.doesNotMatch(source,/geolocation|matchMedia|localStorage/);
});

test("offline producer → publish validation → authorized read → UI preserves useful clocks and hard boundaries", async(t)=>{
  // A fixed Chicago afternoon keeps the synthetic arrival window in its service day.
  // Real-clock fixtures cross midnight after 23:45 and correctly lose their ETA.
  const now=Date.parse("2026-10-01T21:00:00.000Z"),stamp=new Date(now).toISOString();
  t.mock.method(Date,"now",()=>now);
  const code='synthetic-e2e-parent-code',secret='synthetic-e2e-publisher-secret-value';
  const cases=['source_paused','old_traffic','missing_traffic','passed','insufficient_latest','wrong_day','wrong_route','hard_identity','target_changed','confirmed_arrival','no_service','cancelled'];
  for(const [index,name] of cases.entries()){
    const produced=JSON.parse(execFileSync('python3',[fileURLToPath(new URL('./synthetic_eta.py',import.meta.url)),stamp,name],{encoding:'utf8'}));
    assert.equal(validateSnapshot(produced,Date.now()),true,`${name}: producer contract`);
    const values=new Map();
    const env={ACCESS_CODE_HASH:createHash('sha256').update(code).digest('hex'),PUBLISH_SECRET:secret,
      BUCKET:{async get(key){return values.has(key)?{json:async()=>JSON.parse(values.get(key))}:null;},async put(key,value){values.set(key,value);}}};
    const publish=await worker.fetch(new Request('https://arrival.example/api/publish',{method:'POST',headers:{'Content-Type':'application/json',Authorization:`Bearer ${secret}`},body:JSON.stringify(produced)}),env,{});
    assert.equal(publish.status,204,`${name}: accepted producer snapshot`);
    const login=await worker.fetch(new Request('https://arrival.example/api/session',{method:'POST',headers:{'Content-Type':'application/json',Origin:'https://arrival.example','CF-Connecting-IP':`192.0.2.${100+index}`},body:JSON.stringify({code})}),env,{});
    assert.equal(login.status,200);
    const cookie=login.headers.get('Set-Cookie').split(';')[0];
    const response=await worker.fetch(new Request('https://arrival.example/api/status',{headers:{Cookie:cookie}}),env,{});
    assert.equal(response.status,200);
    const read=await response.json(),trip=read.trips.fromSchool;
    const ui=await mount({initialResponse:read,now});
    const forbidden=/synthetic-exact-journey|synthetic-private-assignment|synthetic-wrong-route|sourceLatitude|sourceLongitude|provenance/;
    assert.doesNotMatch(JSON.stringify(read),forbidden,`${name}: anonymous contract`);
    if(['wrong_day','wrong_route','hard_identity','target_changed'].includes(name)){
      assert.equal(trip.arrival,null,`${name}: excluded estimate`);
      assert.equal(hasClock(ui.elements),false,`${name}: no identity-unsafe clock`);
    }else if(name==='confirmed_arrival'){
      assert.equal(trip.state,'arrived');assert.equal(ui.elements['status-label'].textContent,'Arrived at bus stop');
      assert.equal(trip.arrival,null);
    }else if(['no_service','cancelled'].includes(name)){
      assert.equal(trip.state,'no_service');assert.equal(ui.elements['estimate-time'].textContent,'No service today');
    }else{
      assert.deepEqual(trip.arrival,produced.trips.fromSchool.arrival,`${name}: immutable point and window`);
      assert.equal(trip.updatedAt,produced.trips.fromSchool.updatedAt,`${name}: original issue clock`);
      assert.equal(trip.expiresAt,produced.trips.fromSchool.expiresAt,`${name}: original freshness boundary`);
      assert.equal(ui.elements['status-label'].textContent,'Last estimate');assert.equal(hasClock(ui.elements),true);
      assert.match(ui.elements['freshness'].textContent,/Updated 5 min ago|Updated 25 min ago/);
      if(name==='passed')assert.equal(ui.elements['estimate-message'].textContent,'Arrival hasn’t been confirmed.');
      if(name==='missing_traffic'){
        assert.equal(trip.basis,'movement_history');assert.equal(trip.trafficCheckedAt,undefined);
        assert.equal(ui.elements['basis-line'].textContent,'Bus location and past trips');
        assert.doesNotMatch(ui.elements['freshness'].textContent,/Traffic checked/);
      }else{
        assert.equal(trip.basis,'movement_traffic');assert.equal(trip.trafficCheckedAt,produced.trips.fromSchool.trafficCheckedAt);
        assert.match(ui.elements['freshness'].textContent,/Traffic checked 15 min ago/);
      }
    }
  }
});

test('afternoon observed states caption the bus while the status line qualifies the ETA',async()=>{
  for(const [state,caption] of Object.entries({at_school:'At school',not_at_school:'',departed_school:'On the way',approaching_dropoff:'Almost there'})){
    const afternoon=trip('conditional',{arrival:trip().arrival,basis:'history_traffic_scenario',assumedDepartureAt:iso(120000),afternoonStatus:{state,updatedAt:iso(-30000)}});
    const ui=await mount({initialResponse:snapshot(trip('waiting'),afternoon,{selectedDirection:'fromSchool'})});
    assert.equal(ui.elements['status-label'].textContent,'Preliminary estimate');
    assert.equal(ui.elements['progress-caption'].textContent,caption);
    assert.ok(hasClock(ui.elements));
    assert.deepEqual(events(ui.elements),state==='departed_school'?['Departed school 3:59 PM']:['Expected to leave school 4:02 PM']);
    if(state==='approaching_dropoff')assert.equal(ui.elements['departure-note'].hidden,false);
  }
});
test('older afternoon locations are last-seen observations while departure remains a milestone',async()=>{
  for(const [state,caption] of Object.entries({at_school:'Last seen at school 5 min ago',not_at_school:'',approaching_dropoff:'Last seen near bus stop 5 min ago',departed_school:'On the way'})){
    const afternoon=trip('live',{afternoonStatus:{state,updatedAt:iso(-300000)}});
    const ui=await mount({initialResponse:snapshot(trip('waiting'),afternoon,{selectedDirection:'fromSchool'})});
    assert.equal(ui.elements['progress-caption'].textContent,caption);
    assert.equal(ui.elements['status-label'].hidden,true);
    assert.deepEqual(events(ui.elements),state==='departed_school'?['Departed school 3:55 PM']:[]);
  }
});
test('missing afternoon position is not interpreted as bus not at school',async()=>{
  const ui=await mount({initialResponse:snapshot(trip('waiting'),trip('conditional',{arrival:trip().arrival,basis:'history_traffic_scenario',assumedDepartureAt:iso(120000)}),{selectedDirection:'fromSchool'})});
  assert.doesNotMatch(ui.elements['status-label'].textContent,/not at school/);
});

test('three-stage bus marker and estimate heading distinguish stage from ETA',async()=>{
  const afternoon=trip('live',{afternoonStatus:{state:'departed_school',updatedAt:iso(-60000)}});
  const ui=await mount({initialResponse:snapshot(trip('waiting'),afternoon,{selectedDirection:'fromSchool'})});
  assert.equal(ui.elements['estimate-heading'].textContent,'Estimated arrival at bus stop');
  assert.equal(ui.elements['trip-progress'].dataset.marker,'1');
  assert.equal(ui.elements['progress-bus'].hidden,false);
  assert.equal(ui.elements['progress-stage-1'].hidden,true);
  assert.equal(ui.elements['progress-caption'].textContent,'On the way');
  assert.deepEqual([0,1,2].map(i=>ui.elements[`progress-label-${i}`].textContent),['School','','Bus stop']);
});
test('morning bus marker follows observed locations and connecting legs',async()=>{
  for(const [state,marker] of Object.entries({previous_stop_arrived:'0',previous_stop_departed:'0.5',pickup_arrived:'1',pickup_departed:'1.5',school_arrived:'2'})){
    const pre=state.startsWith('previous_');
    const morning=pre?trip('live',{morningStatus:{state,updatedAt:iso(-30000)}}):morningArrival(state);
    const ui=await mount({initialResponse:snapshot(morning)});
    assert.equal(ui.elements['trip-progress'].dataset.marker,marker);
    assert.deepEqual([0,1,2].map(i=>ui.elements[`progress-label-${i}`].textContent),['Previous stop','Bus stop','School']);
    if(!pre)assert.doesNotMatch(ui.elements['estimate-heading'].textContent,/Estimated/);
  }
});
test('departed bus stop ends afternoon progress and displays the original departure clock',async()=>{
  const final=trip('arrived',{updatedAt:iso(-120000),afternoonStatus:{state:'dropoff_departed',updatedAt:iso(-30000)}});
  const ui=await mount({initialResponse:snapshot(trip('waiting'),final,{selectedDirection:'fromSchool'})});
  assert.equal(ui.elements['estimate-heading'].textContent,'Arrived at bus stop');
  assert.equal(ui.elements['estimate-time'].textContent,'3:58 PM');
  assert.deepEqual(events(ui.elements),['Arrived at bus stop 3:58 PM','Departed bus stop 3:59 PM']);
  assert.match(ui.elements['next-trip-note'].textContent,/midnight/);
  assert.equal(ui.elements['trip-progress'].dataset.marker,'2');
  assert.equal(ui.elements['progress-label-2'].textContent,'Bus stop');
  assert.equal(ui.elements['progress-caption'].textContent,'Departed bus stop');
  assert.equal(ui.elements['status-label'].hidden,true);
});
test('no observed position never invents a bus marker and no-service hides progress',async()=>{
  for(const state of ['waiting','no_service']){
    const ui=await mount({initialResponse:snapshot(trip('waiting'),trip(state),{selectedDirection:'fromSchool'})});
    assert.equal(ui.elements['progress-bus'].hidden,true);
    assert.equal(ui.elements['trip-progress'].hidden,state==='no_service');
  }
});

test('five observed progress slots age in place without clock-based movement',async()=>{
  for(const [bucket,marker] of ['0.2','0.6','1','1.4','1.8'].entries()){
    for(const old of [false,true]){
      const afternoon=trip('live',{routeProgress:{bucket,updatedAt:iso(old?-180000:-30000)}});
      const ui=await mount({initialResponse:snapshot(trip('waiting'),afternoon,{generatedAt:old?iso(-301000):iso(),selectedDirection:'fromSchool'})});
      assert.equal(ui.elements['trip-progress'].dataset.marker,marker);
      assert.equal(ui.elements['progress-caption'].textContent,'On the way');
      assert.equal(ui.elements['trip-progress'].classList.contains('is-last-seen'),old);
    }
  }
});

test('traffic level preserves forecast wording and qualifies old checks',async()=>{
  for(const old of [false,true]){
    const afternoon=trip('live',{trafficSummary:{level:'heavy',timing:'expected'},trafficCheckedAt:iso(old?-420000:-30000)});
    const ui=await mount({initialResponse:snapshot(trip('waiting'),afternoon,{selectedDirection:'fromSchool'})});
    assert.match(ui.elements['traffic-note'].textContent,/Heavy traffic expected/);
    assert.equal(ui.elements['traffic-note'].textContent.startsWith('Last check:'),old);
  }
});

test('completed afternoon timeline preserves school departure separately from stop events',async()=>{
  const final=trip('arrived',{updatedAt:iso(-120000),schoolDepartedAt:iso(-600000),afternoonStatus:{state:'dropoff_departed',updatedAt:iso(-30000)}});
  const ui=await mount({initialResponse:snapshot(trip('waiting'),final,{selectedDirection:'fromSchool'})});
  assert.deepEqual(events(ui.elements),['Departed school 3:50 PM','Arrived at bus stop 3:58 PM','Departed bus stop 3:59 PM']);
  assert.equal(ui.elements['estimate-time'].textContent,'3:58 PM');
});

test('deployed upload freshness and range passage retain independent clocks', async () => {
  const data = snapshot(trip('conditional', {
    updatedAt: iso(), expiresAt: iso(600000), basis: 'history_scenario', assumedDepartureAt: iso(60000),
    arrival: { pointAt: iso(120000), lowAt: iso(60000), highAt: iso(240000), target: 'near_stop', provisional: true },
  }));
  const ui = await mount({ initialResponse: data });
  await ui.tickRender(120001);
  assert.notEqual(ui.elements['status-label'].textContent, 'Last estimate');
  assert.doesNotMatch(ui.elements['estimate-message'].textContent, /Arrival hasn’t been confirmed/);
  await ui.tickRender(119999);
  assert.equal(ui.elements['status-label'].textContent, 'Last estimate');
  assert.equal(ui.elements['estimate-message'].textContent, 'Arrival hasn’t been confirmed.');
  assert.equal(data.trips.toSchool.updatedAt, iso());
  assert.equal(data.trips.toSchool.expiresAt, iso(600000));
});

test('failed polling preserves original clocks and ages fresh data without refreshing it', async () => {
  const data = snapshot(trip('conditional', {
    updatedAt: iso(), expiresAt: iso(600000), basis: 'history_scenario', assumedDepartureAt: iso(60000),
    arrival: { pointAt: iso(1200000), lowAt: iso(1140000), highAt: iso(1260000), target: 'near_stop', provisional: true },
  }));
  const ui = await mount({ initialResponse: data, responses: [new Error('offline')] });
  await ui.poll();
  await ui.tickRender(300000);
  assert.notEqual(ui.elements['status-label'].textContent, 'Last estimate');
  await ui.tickRender(1);
  assert.equal(ui.elements['status-label'].textContent, 'Last estimate');
  assert.equal(ui.elements['estimate-message'].textContent, 'Updates paused.');
  assert.equal(data.generatedAt, iso());
  assert.equal(data.trips.toSchool.expiresAt, iso(600000));
});

test("current estimate counts down to its issued clock; retained estimates do not", async () => {
  const ui = await mount();
  assert.equal(ui.elements["estimate-countdown"].textContent, "In 5 min");
  const prelim = await mount({ initialResponse: snapshot(trip("conditional", { basis: "history_scenario", assumedDepartureAt: iso(60_000),
    arrival: { pointAt: iso(75 * 60_000), lowAt: iso(70 * 60_000), highAt: iso(80 * 60_000), target: "near_stop", provisional: true } })) });
  assert.equal(prelim.elements["estimate-countdown"].textContent, "In about 1 hr 15 min");
  const stale = await mount({ initialResponse: snapshot(trip(), trip("waiting"), { generatedAt: iso(-301_000) }) });
  assert.equal(stale.elements["status-label"].textContent, "Last estimate");
  assert.equal(stale.elements["estimate-countdown"].textContent, "");
});

test("a failed page refresh is announced without clearing the retained estimate", async () => {
  const ui = await mount({ responses: [new Error("offline"), { status: 200, ok: true, json: async () => snapshot() }] });
  await ui.poll();
  assert.match(ui.elements["connection-error"].textContent, /Can’t reach/);
  assert.equal(ui.elements["estimate-time"].textContent, "4:05 PM");
  await ui.poll();
  assert.equal(ui.elements["connection-error"].textContent, "");
});

test("afternoon arrival lists the school departure once", async () => {
  const ui = await mount({ initialResponse: snapshot(trip("waiting"), trip("arrived", { schoolDepartedAt: iso(-20 * 60_000) }), { selectedDirection: "fromSchool" }) });
  assert.deepEqual(events(ui.elements), ["Departed school 3:40 PM", "Arrived at bus stop 3:59 PM"]);
});

test("a long wait at the previous stop with current data is not reported as last seen", async () => {
  const status = { morningStatus: { state: "previous_stop_arrived", updatedAt: iso(-13 * 60_000) } };
  const ui = await mount({ initialResponse: snapshot(trip("live", status)) });
  assert.equal(ui.elements["progress-caption"].textContent, "At previous stop for 13 min");
  assert.equal(ui.elements["trip-progress"].classList.contains("is-last-seen"), false);
});

test("waiting at the previous stop labels the time as the earliest arrival", async () => {
  const waiting = { morningStatus: { state: "previous_stop_arrived", updatedAt: iso(-13 * 60_000) } };
  const msg = "Waiting at the previous stop. Arrival depends on when it leaves.";
  let ui = await mount({ initialResponse: snapshot(trip("live", waiting)) });
  assert.equal(ui.elements["estimate-heading"].textContent, "Earliest arrival at bus stop");
  assert.equal(ui.elements["estimate-message"].textContent, msg);
  assert.equal(ui.elements["estimate-countdown"].textContent, "");
  assert.equal(ui.elements["status-label"].hidden, true);
  const normal = "Estimated arrival at bus stop";
  const cases = {
    departed: trip("live", { morningStatus: { state: "previous_stop_departed", updatedAt: iso(-30_000) } }),
    stale: trip("stale", waiting),
    pastTrips: trip("live", { ...waiting, basis: "past_trips" }),
  };
  for (const [name, t] of Object.entries(cases)) {
    ui = await mount({ initialResponse: snapshot(t) });
    assert.equal(ui.elements["estimate-heading"].textContent === "Earliest arrival at bus stop", false, name);
    assert.notEqual(ui.elements["estimate-message"].textContent, msg, name);
  }
  ui = await mount({ initialResponse: snapshot(cases.departed) });
  assert.equal(ui.elements["estimate-heading"].textContent, normal);
});

test("previous-stop wait with stale or disconnected data is last seen, with age only from a real clock", async () => {
  const status = { morningStatus: { state: "previous_stop_arrived", updatedAt: iso(-13 * 60_000) } };
  let ui = await mount({ initialResponse: snapshot(trip("stale", status)) });
  assert.equal(ui.elements["progress-caption"].textContent, "Last seen at previous stop");
  assert.equal(ui.elements["trip-progress"].classList.contains("is-last-seen"), true);
  const health = { state: "healthy", checkedAt: iso(-8 * 60_000), lastSuccessAt: iso(-8 * 60_000), sourceVerifiedAt: iso(-8 * 60_000) };
  ui = await mount({ initialResponse: snapshot(trip("live", { ...status, collectorHealth: health })) });
  assert.equal(ui.elements["progress-caption"].textContent, "Last seen at previous stop 8 min ago");
  assert.equal(ui.elements["trip-progress"].classList.contains("is-last-seen"), true);
});

test("morning previous-stop events are listed with their witnessed clock", async () => {
  for (const [state, expected, caption] of [["previous_stop_arrived", "Arrived at previous stop 3:59 PM", "At previous stop"], ["previous_stop_departed", "Departed previous stop 3:59 PM", "On the way"]]) {
    const ui = await mount({ initialResponse: snapshot(trip("live", { morningStatus: { state, updatedAt: iso(-30_000) } })) });
    assert.deepEqual(events(ui.elements), [expected]);
    assert.equal(ui.elements["progress-caption"].textContent, caption);
    assert.equal(ui.elements["status-label"].hidden, true);
  }
});
