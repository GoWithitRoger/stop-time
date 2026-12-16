const $ = (id) => document.getElementById(id);

const token = location.hash.slice(1);
if (token) {
  sessionStorage.setItem("busToken", token);
  history.replaceState(null, "", location.pathname);
}

const headers = () => ({
  "Content-Type": "application/json",
  "X-Stoptime-Local": "1",
  Authorization: `Bearer ${sessionStorage.getItem("busToken") || ""}`,
});

// The service time zone arrives with /api/status; until then the device zone applies.
let serviceZone;

const localClock = (value, timeZone = serviceZone) => {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleTimeString("en-US", { timeZone, hour: "numeric", minute: "2-digit" });
};

const localDateTime = (value, timeZone = serviceZone) => {
  if (!value) return "—";
  return `${localClock(value, timeZone)} · ${new Date(value).toLocaleDateString("en-US", { timeZone })}`;
};

const nowParts = new Intl.DateTimeFormat("sv-SE", {
  timeZone: serviceZone, year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
}).format(new Date()).split(" ");

$("date").value = nowParts[0];
$("clock").value = nowParts[1];
$("direction").value = Number(nowParts[1].slice(0, 2)) < 12 ? "toSchool" : "fromSchool";

let refreshGeneration = 0;
let activeController = null;

const OUTLOOK_LABELS = {
  point_forecast: "Arrival estimate", bounds_only: "Arrival window", declared_schedule: "Declared schedule",
  overdue_arrival_unknown: "Arrival overdue — unknown", observed_arrival: "Observed arrival",
  no_service: "No service", insufficient_evidence: "Insufficient evidence",
};
const METHOD_LABELS = {
  traffic_adjusted_route: "traffic-adjusted route", movement_adjusted_route: "movement-adjusted route",
  historical_route: "historical route", cold_start_movement: "cold-start movement",
  historical_arrival_baseline: "historical arrival baseline", declared_schedule: "declared schedule",
  google_traffic: "Google driving-time estimate", observed_arrival: "observed arrival", none: "none",
  route_traffic_current: "traffic-aware remaining route", route_traffic_conditional: "conditional route scenario",
  remaining_journey_historical: "historical route scenario",
  route_history_current: "GPS with historical remaining time",
};

function clearLive() {
  $("arrival").textContent = "No current arrival outlook";
  $("target").textContent = "";
  $("leave").textContent = "";
  $("evidence").textContent = "";
  $("candidates").replaceChildren();
}

function ageText(entry, label) {
  if (!entry) return "";
  const age = Number(entry.ageSeconds);
  return Number.isFinite(age) ? `${label} age ${Math.max(0, Math.round(age))}s` : `${label} age unavailable`;
}

function elapsedAge(value) {
  if (value === null || value === undefined || value === "") return null;
  const seconds = Number(value);
  if (!Number.isFinite(seconds)) return null;
  const age = Math.max(0, Math.round(seconds));
  if (age < 60) return `${age}s`;
  const minutes = Math.floor(age / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  const remainingMinutes = minutes % 60;
  return remainingMinutes ? `${hours}h ${remainingMinutes}m` : `${hours}h`;
}

function telemetryHealthText(health) {
  if (!health || typeof health !== "object") return "";
  const stateLabels = {
    awaiting_first_response: "GPS awaiting first response",
    fresh: "GPS fresh",
    stale_gps: "GPS stale — live ETA unavailable",
    no_current_fix: "GPS missing — live ETA unavailable",
    not_active: "GPS collector inactive",
  };
  const parts = [stateLabels[health.state] || "GPS health unavailable"];
  const fixAge = elapsedAge(health.observedFixAgeSeconds);
  const freshReceiptAge = elapsedAge(health.freshGpsReceiptAgeSeconds);
  const apiAge = elapsedAge(health.lastApiResponseAgeSeconds);
  if (health.state === "fresh" && fixAge) parts.push(`source fix ${fixAge} ago`);
  if (health.state === "stale_gps" && fixAge) parts.push(`observed fix ${fixAge} ago`);
  if (health.state === "no_current_fix" && freshReceiptAge) parts.push(`last fresh fix received ${freshReceiptAge} ago`);
  if (apiAge) parts.push(`API response ${apiAge} ago`);
  return parts.join(" · ");
}

const TRAFFIC_DISPOSITION_LABELS = {
  used: "traffic used for adjustment",
  excluded: "traffic considered, not used for adjustment",
  considered_not_used: "traffic considered, not used for adjustment",
  unavailable: "traffic unavailable",
  not_considered: "traffic not considered",
};

function trafficText(outlook) {
  const traffic = outlook && outlook.provenance && outlook.provenance.traffic;
  if (!traffic) return "Traffic: not available";
  const disposition = traffic.disposition || "unknown";
  const label = TRAFFIC_DISPOSITION_LABELS[disposition] || `traffic disposition: ${disposition}`;
  const reasons = Array.isArray(traffic.reasonCodes) && traffic.reasonCodes.length
    ? ` (${traffic.reasonCodes.join(", ")})` : "";
  const coverage = traffic.coverageState || (outlook.provenance.remainingJourney || {}).trafficCoverage;
  let coverageLabel = "";
  if (traffic.requestShape === "leg_route") {
    const labels = {
      complete: "sequential chain complete",
      partial: "sequential chain partial; historical fill used",
      stale: "sequential chain stale; historical fill used",
      unavailable: "sequential chain unavailable; historical route fill",
    };
    coverageLabel = labels[coverage] || `sequential chain ${coverage || "unavailable"}`;
  } else if (traffic.requestShape === "direct_target" || !traffic.requestShape) {
    coverageLabel = "existing direct traffic only; bus stops and waiting may add time";
  }
  return `Traffic: ${label}${coverageLabel ? ` · ${coverageLabel}` : ""}${reasons}`;
}

function intervalText(outlook) {
  const state = outlook && outlook.intervalState;
  if (!state) return "Interval: unavailable";
  const labels = {
    provisional: "provisional",
    provisional_sparse: "provisional (sparse support)",
    calibrated: "calibrated",
    released_80: "calibrated 80% nominal coverage",
    waiting_at_preceding_stop: "earliest arrival while waiting at preceding stop",
  };
  return state === "provisional" ? "Range: timing allowance" : `Interval: ${labels[state] || state}`;
}

function budgetText(run) {
  const budget = run && run.requestBudget;
  if (!budget) return "";
  const max = Number(budget.maxAttempts);
  const attempts = Number(budget.attempts);
  const remaining = Number.isFinite(max) && Number.isFinite(attempts) ? Math.max(0, max - attempts) : null;
  const count = remaining == null ? "budget unavailable" : `${remaining} traffic request${remaining === 1 ? "" : "s"} remaining`;
  const next = budget.nextAllowedAt ? `; next refresh ${localDateTime(budget.nextAllowedAt)}` : "";
  return `Traffic budget: ${count}${next}`;
}

function renderOutlook(outlook, state) {
  if (!outlook) {
    clearLive();
    $("evidence").textContent = state.run
      ? "No current outlook has been issued for this exact journey and target."
      : "No exact current journey identity; outlook withheld.";
    return;
  }
  const zone = outlook.serviceTimezone || serviceZone;
  const kind = outlook.outlookKind || "insufficient_evidence";
  const current = outlook.currentState === "current";
  const low = outlook.predictedArrivalLowAt;
  const high = outlook.predictedArrivalHighAt;
  if (!current) {
    $("arrival").textContent = `${OUTLOOK_LABELS[kind] || kind} (expired)`;
  } else if (kind === "bounds_only") {
    $("arrival").textContent = low && high ? `${["route_traffic_conditional", "remaining_journey_historical"].includes(outlook.method) ? "Conditional route window: " : ""}${localClock(low, zone)}–${localClock(high, zone)}` : "Arrival window unavailable";
  } else if (kind === "point_forecast" || kind === "declared_schedule") {
    $("arrival").textContent = outlook.predictedArrivalAt
      ? localClock(outlook.predictedArrivalAt, zone) + (outlook.intervalState === "waiting_at_preceding_stop" ? " at the earliest" : "")
      : (outlook.estimateMinutes == null ? (OUTLOOK_LABELS[kind] || kind) : `${Number(outlook.estimateMinutes).toFixed(1)} minutes`);
  } else if (kind === "observed_arrival") {
    $("arrival").textContent = outlook.predictedArrivalAt ? `Arrived ${localClock(outlook.predictedArrivalAt, zone)}` : "Arrival observed";
  } else {
    $("arrival").textContent = OUTLOOK_LABELS[kind] || kind;
  }
  const targetLabels = { curb: "Curb arrival", geofence: "Family Stop geofence", departure: "Geofence departure", handoff: "Confirmed handoff" };
  const methodLabel = METHOD_LABELS[outlook.method] || outlook.method || "none";
  const trafficDisposition = outlook.provenance && outlook.provenance.traffic && outlook.provenance.traffic.disposition;
  const trafficEvidence = outlook.provenance && outlook.provenance.traffic;
  const withoutIntegratedTraffic = trafficDisposition !== "used" &&
    ["point_forecast", "bounds_only", "declared_schedule"].includes(outlook.outlookKind);
  $("target").textContent = `${targetLabels[outlook.targetEvent] || outlook.targetEvent || "Arrival"} · ${methodLabel}${withoutIntegratedTraffic ? " · traffic not integrated" : ""}`;
  if (kind === "bounds_only") {
    const assumedDeparture = outlook.provenance && outlook.provenance.remainingJourney &&
      outlook.provenance.remainingJourney.departureAssumedAt;
    $("leave").textContent = ["route_traffic_conditional", "remaining_journey_historical"].includes(outlook.method)
      ? `If the bus departs ${assumedDeparture ? `at ${localClock(assumedDeparture, zone)}` : "at the assumed time"}; its departure and position are unconfirmed.`
      : "Bounds-only outlook; no midpoint is asserted.";
  } else if (outlook.targetEvent === "curb" && low && current) {
    const travel = Math.max(0, Math.min(60, Number($("travel").value) || 0));
    $("leave").textContent = `Provisional leave-by: ${localClock(new Date(new Date(low).getTime() - travel * 60000), zone)}`;
  } else if (kind === "declared_schedule") {
    $("leave").textContent = "This is the declared schedule, not a prediction.";
  } else {
    $("leave").textContent = "";
  }
  if (trafficEvidence && trafficEvidence.state === "fresh" && trafficDisposition !== "used" &&
      trafficEvidence.durationSeconds != null &&
      Number.isFinite(Number(trafficEvidence.durationSeconds))) {
    $("leave").textContent = `Ordered-route driving time measured: ${Math.round(Number(trafficEvidence.durationSeconds) / 60)}m; bus departure or position unconfirmed.`;
  }
  const gps = outlook.provenance && outlook.provenance.gps;
  const traffic = outlook.provenance && outlook.provenance.traffic;
  $("evidence").textContent = [
    `Status: ${outlook.evidenceStatus || "not_applicable"}`,
    `Issued ${localDateTime(outlook.issuedAt, zone)}`,
    `Method: ${METHOD_LABELS[outlook.method] || outlook.method || "none"}`,
    `Reason: ${outlook.statusReason || "not recorded"}`,
    ageText(gps, "GPS"), ageText(traffic, "traffic"), trafficText(outlook),
    outlook.method === "google_traffic" ? "Google driving-time estimate to configured Family Stop coordinates · Bus stops and waiting may add time." : "",
    intervalText(outlook), budgetText(state.run),
  ].filter(Boolean).join(" · ");
  $("candidates").replaceChildren();
  for (const candidate of outlook.candidateEstimates || []) {
    const item = document.createElement("li");
    const value = candidate.estimateMinutes == null ? "no numeric estimate" : `${Number(candidate.estimateMinutes).toFixed(1)} min`;
    const reasons = candidate.disposition === "excluded" && (candidate.reasonCodes || []).length ? ` — excluded: ${candidate.reasonCodes.join(", ")}` : "";
    item.textContent = `${candidate.name || "Candidate"}: ${value}${reasons}`;
    $("candidates").append(item);
  }
  for (const reason of outlook.exclusionReasons || []) {
    const item = document.createElement("li"); item.textContent = `Excluded: ${reason}`; $("candidates").append(item);
  }
}

function renderLastKnownGoogle(entry, state) {
  clearLive();
  const arrival = entry && entry.arrivalAt ? localDateTime(entry.arrivalAt) : "arrival unknown";
  const reason = entry && (entry.reason || entry.state) ? (entry.reason || entry.state).replaceAll("_", " ") : "current evidence unavailable";
  const age = Number(entry && entry.evidenceAgeSeconds);
  $("arrival").textContent = `Last known Google estimate · ${arrival}`;
  $("target").textContent = "Family Stop geofence · Google driving-time estimate";
  $("evidence").textContent = `Last known only · reason: ${reason} · ${Number.isFinite(age) ? `evidence age ${Math.max(0, Math.round(age))}s` : "evidence age unavailable"} · Google driving-time estimate to configured Family Stop coordinates · Bus stops and waiting may add time.`;
  if (entry && entry.state === "overdue") $("arrival").textContent = `Arrival unknown — last known Google estimate elapsed (original arrival ${arrival})`;
}

function appendLastKnownGoogle(entry) {
  if (!entry) return;
  const arrival = entry.arrivalAt ? localDateTime(entry.arrivalAt) : "arrival unknown";
  const reason = (entry.reason || entry.state || "current evidence unavailable").replaceAll("_", " ");
  const age = Number(entry.evidenceAgeSeconds);
  const detail = `Last known Google estimate: ${arrival} · reason: ${reason} · ${Number.isFinite(age) ? `evidence age ${Math.max(0, Math.round(age))}s` : "evidence age unavailable"}`;
  $("evidence").textContent = `${detail} · ${$("evidence").textContent}`;
  const item = document.createElement("li");
  item.textContent = `${detail} · Google driving-time estimate to configured Family Stop coordinates · Bus stops and waiting may add time.`;
  $("candidates").prepend(item);
}

function renderOutcomes(state, date) {
  $("outcomes").textContent = (state.outcomes || []).filter((outcome) => outcome.serviceDate === date)
    .map((outcome) => `${outcome.targetEvent} ${localClock(outcome.actualAt)}${outcome.unmatchedReason ? ` (unmatched: ${outcome.unmatchedReason})` : ""}`)
    .join(" · ") || "No outcomes recorded today.";
}

async function refresh() {
  const generation = ++refreshGeneration;
  if (activeController) activeController.abort();
  const controller = new AbortController(); activeController = controller;
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const response = await fetch("/api/status", { headers: headers(), signal: controller.signal });
    if (!response.ok) throw Error("Access unavailable. Open the private dashboard link on this device.");
    const data = await response.json(); if (generation !== refreshGeneration) return;
    if (typeof data.timezone === "string") serviceZone = data.timezone;
    const direction = $("direction").value; const state = data[direction] || {};
    if (data.phone_url) { $("phone").href = data.phone_url; $("phone").hidden = false; }
    const serviceLabels = { no_service: "NO SCHOOL SERVICE TODAY", early_release: "EARLY RELEASE — confirm the collection time", normal: "SCHOOL SERVICE DAY" };
    $("service").textContent = serviceLabels[state.calendar && state.calendar.status] || "CALENDAR DATE UNVERIFIED";
    const phaseLabels = { timed_out: "ended without a confirmed arrival", tracking: "collecting observations", starting: "starting", completed: "finished", failed: "needs attention" };
    $("health").textContent = state.run ? `Latest collection: ${phaseLabels[state.run.phase] || state.run.phase} · ${state.run.samplesLogged} observations` : "No exact active collection identity.";
    const telemetryHealth = telemetryHealthText(state.run && state.run.telemetryHealth);
    if (telemetryHealth) $("health").textContent += ` · ${telemetryHealth}`;
    // Each target is selected by the user's requested target event. Both
    // records come directly from Journal.current_eta_result; the browser never
    // promotes a competing method or candidate by name.
    const curbOutlook = state.latestCurrentCurbOutlook;
    const geofenceOutlook = state.latestCurrentGeofenceOutlook || state.latestCurrentOutlook;
    const primaryOutlook = $("event").value === "curb" ? (curbOutlook || geofenceOutlook) : geofenceOutlook;
    if (primaryOutlook) {
      renderOutlook(primaryOutlook, state);
      const lastKnown = $("event").value === "curb" ? (state.lastKnownCurbGoogleEstimate || state.lastKnownGoogleEstimate) : state.lastKnownGoogleEstimate;
      const selectedTraffic = primaryOutlook.provenance && primaryOutlook.provenance.traffic;
      if (primaryOutlook.targetEvent === "geofence" && lastKnown && selectedTraffic && selectedTraffic.disposition !== "used") appendLastKnownGoogle(lastKnown);
    }
    else if (state.lastKnownGoogleEstimate) renderLastKnownGoogle(state.lastKnownGoogleEstimate, state);
    else renderOutlook(null, state);
    const received = state.latestReceivedObservation; const fix = state.latestGpsFix;
    if (received || fix) {
      const bits = []; if (fix) bits.push(`Latest GPS fix ${localDateTime(fix.fixAt)}`); if (received) bits.push(`Latest received observation ${localDateTime(received.receivedAt)}`);
      $("health").textContent += ` · ${bits.join(" · ")}`;
    }
    renderOutcomes(state, data.date);
    const scoreLines = Object.entries((data.scores && data.scores.byMethod) || {}).map(([name, model]) => `${name}\n${model.journeys || 0} journeys · MAE ${model.meanAbsoluteErrorMinutes == null ? "—" : `${model.meanAbsoluteErrorMinutes.toFixed(1)} min`}`);
    $("scores").textContent = scoreLines.join("\n\n") || "No scored forecasts yet. Actual observations will build this scorecard.";
  } catch (error) {
    if (generation === refreshGeneration) { clearLive(); $("evidence").textContent = error.name === "AbortError" ? "Dashboard refresh timed out; waiting for the next read-only refresh." : error.message; }
  } finally {
    clearTimeout(timeout); if (activeController === controller) activeController = null;
  }
}

$("record").onclick = async () => {
  try {
    const response = await fetch("/api/outcome", { method: "POST", headers: headers(), body: JSON.stringify({
      direction: $("direction").value, targetEvent: $("event").value, serviceDate: $("date").value,
      actualAt: $("clock").value, uncertaintyMinutes: Number($("uncertainty").value),
    }) });
    if (!response.ok) throw Error(await response.text());
    const result = await response.json(); $("message").textContent = result.matched ? "Observation saved and attached to the current journey." : `Observation saved as unmatched: ${result.unmatchedReason}`;
    await refresh();
  } catch (error) { $("message").textContent = error.message; }
};

const nowButton = document.createElement("button"); nowButton.textContent = "Record event now"; nowButton.style.marginRight = "8px"; $("record").before(nowButton); $("record").textContent = "Save specified time";
nowButton.onclick = () => { const parts = new Intl.DateTimeFormat("sv-SE", { timeZone: serviceZone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(new Date()).split(" "); $("date").value = parts[0]; $("clock").value = parts[1]; $("record").onclick(); };

$("direction").onchange = refresh; $("event").onchange = refresh; $("travel").onchange = refresh; refresh(); setInterval(refresh, 30000);
