import { validAlertAvailability } from "./push.mjs";

const SNAPSHOT_MAX_AGE_MS = 300_000;
const RECOVERY_ASSIGNMENT_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;
const SNAPSHOT_FUTURE_SKEW_MS = 30_000;
const ETA_HORIZON_MS = 6 * 60 * 60 * 1000;
const WEATHER_OBSERVED_MAX_AGE_MS = 90 * 60 * 1000;
const WEATHER_FORECAST_MAX_AGE_MS = 12 * 60 * 60 * 1000;
const WEATHER_VALIDITY_HORIZON_MS = 24 * 60 * 60 * 1000;
const STATES = new Set(["waiting", "live", "conditional", "preliminary", "arrived", "delayed", "stale", "no_service", "unavailable", "error", "scheduled"]);
const COLLECTOR_HEALTH_STATES = new Set(["healthy", "awaiting_response", "credentials_unavailable", "collector_failed", "collector_stalled", "not_started"]);
const DIRECTIONS = new Set(["toSchool", "fromSchool"]);
const WEATHER_CONDITIONS = new Set(["clear", "cloudy", "rain", "snow", "thunderstorms", "fog", "wind"]);
const WEATHER_SOURCES = new Set(["observed", "forecast"]);
const BASES = new Set(["movement_traffic", "movement_history", "traffic_scenario", "history_scenario", "history_traffic_scenario", "past_trips", "movement", "none"]);
const NOTICES = new Set([null, "no_live_update", "updates_paused", "unusual_progress", "arrival_unknown", "collecting", "not_started", "source_unavailable"]);
const ROOT_KEYS = ["schemaVersion", "generatedAt", "serviceDate", "timezoneOffsetMinutes", "selectedDirection", "trips"];
const VEHICLE_OBSERVATION_KEYS = ["schemaVersion", "serviceDate", "direction", "mode", "assignmentConfirmed", "assignmentVerifiedAt", "updatedAt", "sourceFixAt", "expiresAt", "gpsAgeSeconds", "straightLineMiles", "state", "reason"];
const TRIP_KEYS = ["state", "updatedAt", "expiresAt", "arrival", "assumedDepartureAt", "basis", "notice"];
const ARRIVAL_KEYS = ["pointAt", "lowAt", "highAt", "target", "provisional"];
const MORNING_STATUS_STATES = new Set(["previous_stop_arrived", "previous_stop_departed", "pickup_arrived", "pickup_departed", "school_arrived"]);

function isIso(value) {
  if (value === null) return true;
  if (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3})?Z$/.test(value)) return false;
  const time = Date.parse(value);
  const normalized = value.replace(/(?:\.(\d{1,3}))?Z$/, (_, fraction = "") => `.${fraction.padEnd(3, "0")}Z`);
  return Number.isFinite(time) && new Date(time).toISOString() === normalized;
}

export function noUnknownKeys(value, keys) {
  return value && typeof value === "object" && !Array.isArray(value) && Object.keys(value).length === keys.length && keys.every((key) => Object.hasOwn(value, key));
}

function validTimestamp(value, generatedAt, { futureHorizon = 0 } = {}) {
  if (!isIso(value)) return false;
  return value === null || Date.parse(value) <= generatedAt + futureHorizon;
}

function canonicalTimestamp(value) {
  if (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z$/.test(value)) return false;
  const time = Date.parse(value);
  if (!Number.isFinite(time)) return false;
  const iso = new Date(time).toISOString();
  return value.endsWith("Z") && (value === iso || value === iso.replace(/\.000Z$/, "Z"));
}

function validCollectorHealth(health, generatedAt) {
  if (!noUnknownKeys(health, ["state", "checkedAt", "lastSuccessAt", ...(Object.hasOwn(health || {}, "sourceVerifiedAt") ? ["sourceVerifiedAt"] : [])]) || !COLLECTOR_HEALTH_STATES.has(health.state)) return false;
  if (Object.hasOwn(health, "sourceVerifiedAt") && (!canonicalTimestamp(health.sourceVerifiedAt) || Date.parse(health.sourceVerifiedAt) > generatedAt + SNAPSHOT_FUTURE_SKEW_MS)) return false;
  for (const value of [health.checkedAt, health.lastSuccessAt]) {
    if (value !== null && (!canonicalTimestamp(value) || Date.parse(value) > generatedAt + SNAPSHOT_FUTURE_SKEW_MS)) return false;
  }
  if (health.state === "healthy" && health.lastSuccessAt === null) return false;
  return health.checkedAt === null || health.lastSuccessAt === null || Date.parse(health.lastSuccessAt) <= Date.parse(health.checkedAt);
}

function validTrip(trip, generatedAt, serviceDayStart, serviceDayEnd, direction) {
  const keys = trip ? [...TRIP_KEYS,
    ...(Object.hasOwn(trip, "collectorHealth") ? ["collectorHealth"] : []),
    ...(Object.hasOwn(trip, "scheduledAt") ? ["scheduledAt"] : []),
    ...(Object.hasOwn(trip, "trafficCheckedAt") ? ["trafficCheckedAt"] : []),
    ...(Object.hasOwn(trip, "morningStatus") ? ["morningStatus"] : []),
    ...(Object.hasOwn(trip, "afternoonStatus") ? ["afternoonStatus"] : []),
    ...(Object.hasOwn(trip, "routeProgress") ? ["routeProgress"] : []),
    ...(Object.hasOwn(trip, "trafficSummary") ? ["trafficSummary"] : []),
    ...(Object.hasOwn(trip, "schoolDepartedAt") ? ["schoolDepartedAt"] : []),
  ] : TRIP_KEYS;
  if (!noUnknownKeys(trip, keys) || !STATES.has(trip.state) || !BASES.has(trip.basis) || !NOTICES.has(trip.notice)) return false;
  if (Object.hasOwn(trip, "collectorHealth") && !validCollectorHealth(trip.collectorHealth, generatedAt)) return false;
  if (trip.state === "scheduled") {
    if (!Object.hasOwn(trip, "scheduledAt") || !canonicalTimestamp(trip.scheduledAt)
        || Date.parse(trip.scheduledAt) < serviceDayStart || Date.parse(trip.scheduledAt) > serviceDayEnd
        || trip.arrival !== null || trip.basis !== "none" || trip.assumedDepartureAt !== null || trip.updatedAt !== null || trip.expiresAt !== null) return false;
  } else if (Object.hasOwn(trip, "scheduledAt")) return false;
  if (Object.hasOwn(trip, "morningStatus")) {
    const status = trip.morningStatus;
    const beforePickup = ["previous_stop_arrived", "previous_stop_departed"].includes(status?.state);
    if (direction !== "toSchool" || (beforePickup ? ["arrived", "no_service", "error"].includes(trip.state) : trip.state !== "arrived")
        || !noUnknownKeys(status, ["state", "updatedAt"]) || !MORNING_STATUS_STATES.has(status.state)
        || typeof status.updatedAt !== "string" || !validTimestamp(status.updatedAt, generatedAt)
        || Date.parse(status.updatedAt) < serviceDayStart || Date.parse(status.updatedAt) > serviceDayEnd
        || (!beforePickup && trip.updatedAt !== null && Date.parse(status.updatedAt) < Date.parse(trip.updatedAt))) return false;
  }
  if (Object.hasOwn(trip, "afternoonStatus")) {
    const status = trip.afternoonStatus;
    const departedStop = status?.state === "dropoff_departed";
    if (direction !== "fromSchool" || (departedStop ? trip.state !== "arrived" : ["arrived", "no_service", "error"].includes(trip.state))
        || !noUnknownKeys(status, ["state", "updatedAt"])
        || !["at_school", "not_at_school", "departed_school", "approaching_dropoff", "dropoff_departed"].includes(status.state)
        || typeof status.updatedAt !== "string" || !validTimestamp(status.updatedAt, generatedAt)
        || Date.parse(status.updatedAt) < serviceDayStart || Date.parse(status.updatedAt) > serviceDayEnd
        || (departedStop && (typeof trip.updatedAt !== "string" || Date.parse(status.updatedAt) <= Date.parse(trip.updatedAt)))) return false;
  }
  if (Object.hasOwn(trip, "routeProgress")) {
    const progress = trip.routeProgress;
    if (direction !== "fromSchool" || ["arrived", "no_service", "error"].includes(trip.state)
        || !noUnknownKeys(progress, ["bucket", "updatedAt"])
        || !Number.isInteger(progress.bucket) || progress.bucket < 0 || progress.bucket > 4
        || typeof progress.updatedAt !== "string" || !validTimestamp(progress.updatedAt, generatedAt)
        || Date.parse(progress.updatedAt) < serviceDayStart || Date.parse(progress.updatedAt) > serviceDayEnd) return false;
  }
  if (Object.hasOwn(trip, "trafficCheckedAt") && (typeof trip.trafficCheckedAt !== "string"
      || !validTimestamp(trip.trafficCheckedAt, generatedAt) || !trip.basis.includes("traffic") || trip.arrival === null)) return false;
  if (Object.hasOwn(trip, "trafficSummary")) {
    const summary = trip.trafficSummary;
    if (!noUnknownKeys(summary, ["level", "timing"]) || !["light", "moderate", "heavy"].includes(summary.level)
        || !["current", "expected"].includes(summary.timing) || typeof trip.trafficCheckedAt !== "string"
        || !trip.basis.includes("traffic") || trip.arrival === null) return false;
  }
  if (Object.hasOwn(trip, "schoolDepartedAt")) {
    const departure = trip.schoolDepartedAt;
    if (direction !== "fromSchool" || ["no_service", "error"].includes(trip.state)
        || typeof departure !== "string" || !validTimestamp(departure, generatedAt)
        || Date.parse(departure) < serviceDayStart || Date.parse(departure) > serviceDayEnd
        || (trip.state === "arrived" && (typeof trip.updatedAt !== "string" || Date.parse(departure) >= Date.parse(trip.updatedAt)))) return false;
  }
  const expiryHorizon = ["past_trips", "traffic_scenario", "history_scenario", "history_traffic_scenario"].includes(trip.basis) ? 600_000 : 300_000;
  if (!validTimestamp(trip.updatedAt, generatedAt) || !validTimestamp(trip.expiresAt, generatedAt, { futureHorizon: expiryHorizon }) || !validTimestamp(trip.assumedDepartureAt, generatedAt, { futureHorizon: ETA_HORIZON_MS })) return false;
  if (trip.expiresAt !== null && Date.parse(trip.expiresAt) > serviceDayEnd) return false;
  if (trip.expiresAt !== null && Date.parse(trip.expiresAt) - generatedAt > expiryHorizon) return false;
  if (trip.state === "live" && (trip.arrival === null || trip.assumedDepartureAt !== null)) return false;
  if (trip.state === "conditional" && (trip.arrival === null || trip.assumedDepartureAt === null)) return false;
  if (!["live", "conditional", "preliminary", "stale"].includes(trip.state) && (trip.arrival !== null || trip.assumedDepartureAt !== null)) return false;
  if (trip.state === "stale" && trip.arrival !== null) {
    if (trip.basis === "none" || trip.updatedAt === null || trip.expiresAt === null) return false;
    const assumed = ["traffic_scenario", "history_scenario", "history_traffic_scenario"].includes(trip.basis);
    if (assumed && trip.assumedDepartureAt === null) return false;
    if (trip.basis.startsWith("movement") && trip.assumedDepartureAt !== null) return false;
  }
  if (trip.arrival === null && trip.assumedDepartureAt !== null) return false;
  if (trip.state === "preliminary" && (trip.arrival === null || trip.basis !== "past_trips")) return false;
  if (trip.arrival === null) return true;
  if (trip.updatedAt === null || Date.parse(trip.updatedAt) < serviceDayStart) return false;
  const arrival = trip.arrival;
  if (!noUnknownKeys(arrival, ARRIVAL_KEYS) || !["near_stop", "curb"].includes(arrival.target) || typeof arrival.provisional !== "boolean") return false;
  if (![arrival.pointAt, arrival.lowAt, arrival.highAt].every((date) => validTimestamp(date, generatedAt, { futureHorizon: ETA_HORIZON_MS }) && (date === null || Date.parse(date) >= serviceDayStart && Date.parse(date) <= serviceDayEnd))) return false;
  if (arrival.state !== undefined) return false;
  if (arrival.pointAt === null && (arrival.lowAt === null || arrival.highAt === null)) return false;
  const point = arrival.pointAt === null ? null : Date.parse(arrival.pointAt);
  const low = arrival.lowAt === null ? null : Date.parse(arrival.lowAt);
  const high = arrival.highAt === null ? null : Date.parse(arrival.highAt);
  return (low === null || point === null || low <= point) && (high === null || point === null || point <= high) && (low === null || high === null || low <= high);
}

function validWeatherItem(item, generatedAt) {
  const keys = ["condition", "source", "issuedAt", "validFrom", "validUntil"];
  if (!noUnknownKeys(item, keys) || !WEATHER_CONDITIONS.has(item.condition) || !WEATHER_SOURCES.has(item.source)) return false;
  if (![item.issuedAt, item.validFrom, item.validUntil].every((value) => typeof value === "string" && isIso(value))) return false;
  const issuedAt = Date.parse(item.issuedAt), validFrom = Date.parse(item.validFrom), validUntil = Date.parse(item.validUntil);
  const sourceAge = item.source === "observed" ? WEATHER_OBSERVED_MAX_AGE_MS : WEATHER_FORECAST_MAX_AGE_MS;
  if (issuedAt > generatedAt + SNAPSHOT_FUTURE_SKEW_MS || generatedAt - issuedAt > sourceAge) return false;
  if (validFrom > generatedAt + WEATHER_VALIDITY_HORIZON_MS || validUntil > generatedAt + WEATHER_VALIDITY_HORIZON_MS) return false;
  if (validFrom >= validUntil || validUntil <= generatedAt) return false;
  if (item.source === "observed") {
    return validFrom <= generatedAt && validUntil - issuedAt <= WEATHER_OBSERVED_MAX_AGE_MS;
  }
  return validUntil - validFrom <= WEATHER_VALIDITY_HORIZON_MS;
}

function validWeather(weather, generatedAt) {
  return noUnknownKeys(weather, ["toSchool", "fromSchool"])
    && ["toSchool", "fromSchool"].every((direction) => weather[direction] === null || validWeatherItem(weather[direction], generatedAt));
}

function validVehicleObservation(observation, snapshot, now) {
  if (!noUnknownKeys(observation, VEHICLE_OBSERVATION_KEYS) || observation.schemaVersion !== 1
      || observation.serviceDate !== snapshot.serviceDate || observation.direction !== snapshot.selectedDirection
      || observation.mode !== "verified_vehicle_recovery" || observation.assignmentConfirmed !== false
      || observation.state !== "fresh" || observation.reason !== "assignment_unconfirmed") return false;
  const recoveryTime = (value) => typeof value === "string"
    && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)$/.test(value)
    && Number.isFinite(Date.parse(value))
    && new Date(Date.parse(value)).toISOString().slice(0, 19) === value.slice(0, 19);
  if (![observation.assignmentVerifiedAt, observation.updatedAt, observation.sourceFixAt, observation.expiresAt].every(recoveryTime)) return false;
  const verified = Date.parse(observation.assignmentVerifiedAt), updated = Date.parse(observation.updatedAt);
  const sourceFix = Date.parse(observation.sourceFixAt), expires = Date.parse(observation.expiresAt);
  if ([verified, updated, sourceFix].some((value) => value > now) || verified > updated
      || now - verified > RECOVERY_ASSIGNMENT_MAX_AGE_MS || now - sourceFix > 180_000
      || expires <= now || expires > sourceFix + 180_000 || updated < sourceFix) return false;
  if (!Number.isFinite(observation.gpsAgeSeconds) || observation.gpsAgeSeconds < 0
      || observation.gpsAgeSeconds > 180 || Math.abs(observation.gpsAgeSeconds - Math.floor((updated - sourceFix) / 1000)) > 1
      || typeof observation.straightLineMiles !== "number" || !Number.isFinite(observation.straightLineMiles)
      || observation.straightLineMiles < 0) return false;
  return true;
}

function validNextTrip(next, generatedAt) {
  if (!noUnknownKeys(next, ["direction", "serviceDate", "scheduledAt", "verifiedAt", "timezoneOffsetMinutes"]) || !DIRECTIONS.has(next.direction)) return false;
  if (!/^\d{4}-\d\d-\d\d$/.test(next.serviceDate) || !Number.isInteger(next.timezoneOffsetMinutes) || next.timezoneOffsetMinutes < -840 || next.timezoneOffsetMinutes > 840) return false;
  if (!canonicalTimestamp(next.scheduledAt) || !canonicalTimestamp(next.verifiedAt)) return false;
  const scheduled=Date.parse(next.scheduledAt), verified=Date.parse(next.verifiedAt);
  if (verified>generatedAt || scheduled<=generatedAt || scheduled>verified+7*86400000 || verified<generatedAt-7*86400000) return false;
  return new Date(scheduled+next.timezoneOffsetMinutes*60000).toISOString().slice(0,10)===next.serviceDate;
}

// Optional household contact for the page's help text; older snapshots omit it.
export function validContact(contact) {
  return noUnknownKeys(contact, ["name", "email"])
    && typeof contact.name === "string" && contact.name.trim() === contact.name && contact.name.length >= 1 && contact.name.length <= 80
    && !/[\u0000-\u001f<>]/.test(contact.name)
    && typeof contact.email === "string" && contact.email.length <= 254
    && /^[^@\s<>"'?&#%]+@[^@\s<>"'?&#%]+\.[^@\s<>"'?&#%]+$/.test(contact.email);
}

// Optional IANA zone for the page's clock formatting; older snapshots omit it.
export function validTimezone(zone) {
  if (typeof zone !== "string" || !zone || zone.length > 64) return false;
  try { new Intl.DateTimeFormat("en-US", { timeZone: zone }); return true; } catch { return false; }
}

export function validateSnapshot(snapshot, now = Date.now()) {
  const keys = snapshot ? [...ROOT_KEYS, ...(Object.hasOwn(snapshot, "collectorHealth") ? ["collectorHealth"] : []), ...(Object.hasOwn(snapshot, "alertAvailability") ? ["alertAvailability"] : []), ...(Object.hasOwn(snapshot, "weather") ? ["weather"] : []), ...(Object.hasOwn(snapshot, "nextTrip") ? ["nextTrip"] : []), ...(Object.hasOwn(snapshot, "vehicleObservation") ? ["vehicleObservation"] : []), ...(Object.hasOwn(snapshot, "contact") ? ["contact"] : []), ...(Object.hasOwn(snapshot, "timezone") ? ["timezone"] : [])] : ROOT_KEYS;
  if (!noUnknownKeys(snapshot, keys) || snapshot.schemaVersion !== 1) return false;
  if (Object.hasOwn(snapshot, "alertAvailability") && !validAlertAvailability(snapshot.alertAvailability)) return false;
  if (Object.hasOwn(snapshot, "contact") && !validContact(snapshot.contact)) return false;
  if (Object.hasOwn(snapshot, "timezone") && !validTimezone(snapshot.timezone)) return false;
  if (!isIso(snapshot.generatedAt) || !validTimestamp(snapshot.generatedAt, now, { futureHorizon: SNAPSHOT_FUTURE_SKEW_MS })) return false;
  if (typeof snapshot.serviceDate !== "string" || !/^\d{4}-\d\d-\d\d$/.test(snapshot.serviceDate)) return false;
  const serviceDateTime = Date.parse(`${snapshot.serviceDate}T00:00:00Z`);
  if (!Number.isFinite(serviceDateTime) || new Date(serviceDateTime).toISOString().slice(0, 10) !== snapshot.serviceDate) return false;
  if (!Number.isInteger(snapshot.timezoneOffsetMinutes) || snapshot.timezoneOffsetMinutes < -840 || snapshot.timezoneOffsetMinutes > 840) return false;
  if (!DIRECTIONS.has(snapshot.selectedDirection) || !noUnknownKeys(snapshot.trips, ["toSchool", "fromSchool"])) return false;
  const generatedAt = Date.parse(snapshot.generatedAt);
  if (Object.hasOwn(snapshot, "vehicleObservation") && !validVehicleObservation(snapshot.vehicleObservation, snapshot, now)) return false;
  if (Object.hasOwn(snapshot, "nextTrip") && !validNextTrip(snapshot.nextTrip, generatedAt)) return false;
  if (Object.hasOwn(snapshot, "collectorHealth") && !validCollectorHealth(snapshot.collectorHealth, generatedAt)) return false;
  if (Object.hasOwn(snapshot, "weather") && !validWeather(snapshot.weather, generatedAt)) return false;
  const serviceDayStart = serviceDateTime - snapshot.timezoneOffsetMinutes * 60_000;
  const serviceDayEnd = serviceDayStart + 24 * 60 * 60_000 - 1;
  return validTrip(snapshot.trips.toSchool, generatedAt, serviceDayStart, serviceDayEnd, "toSchool")
    && validTrip(snapshot.trips.fromSchool, generatedAt, serviceDayStart, serviceDayEnd, "fromSchool");
}

export function emptySnapshot(now) {
  const localDate = new Date(now).toISOString().slice(0, 10);
  const unavailable = { state: "unavailable", updatedAt: null, expiresAt: null, arrival: null, assumedDepartureAt: null, basis: "none", notice: "source_unavailable" };
  return { schemaVersion: 1, generatedAt: null, serviceDate: localDate, timezoneOffsetMinutes: 0, selectedDirection: "toSchool", available: false, trips: { toSchool: { ...unavailable }, fromSchool: { ...unavailable } } };
}

export function readerSnapshot(snapshot, now) {
  const localDate = new Date(now + snapshot.timezoneOffsetMinutes * 60_000).toISOString().slice(0, 10);
  const isStale = Date.parse(snapshot.generatedAt) < now - SNAPSHOT_MAX_AGE_MS || snapshot.serviceDate !== localDate;
  const trips = {};
  for (const direction of ["toSchool", "fromSchool"]) {
    const trip = { ...snapshot.trips[direction], arrival: snapshot.trips[direction].arrival && { ...snapshot.trips[direction].arrival } };
    const expired = trip.expiresAt && Date.parse(trip.expiresAt) <= now;
    if (snapshot.serviceDate !== localDate) {
      // The service-day boundary is an identity boundary, not a freshness hint.
      Object.assign(trip, { state: "stale", arrival: null, assumedDepartureAt: null,
        updatedAt: null, expiresAt: null, basis: "none", notice: "source_unavailable" });
      delete trip.trafficCheckedAt;
      delete trip.trafficSummary;
      delete trip.morningStatus;
      delete trip.afternoonStatus;
      delete trip.routeProgress;
      delete trip.schoolDepartedAt;
      delete trip.scheduledAt;
    } else if (!["arrived", "no_service", "scheduled"].includes(trip.state)) {
      const point = trip.arrival?.pointAt && Date.parse(trip.arrival.pointAt);
      const high = trip.arrival?.highAt && Date.parse(trip.arrival.highAt);
      const passed = high ? high <= now : point && point <= now;
      if (isStale || expired || passed) {
        trip.state = "stale";
        trip.notice = passed ? "arrival_unknown" : isStale ? "updates_paused" : "no_live_update";
      }
    }
    trips[direction] = trip;
  }
  const result = { ...snapshot, available: true, stale: isStale, trips };
  if (snapshot.vehicleObservation) {
    const observation = snapshot.vehicleObservation;
    if (observation.serviceDate !== localDate || !validVehicleObservation(observation, snapshot, now)) delete result.vehicleObservation;
  }
  if (result.nextTrip && Date.parse(result.nextTrip.scheduledAt) <= now) delete result.nextTrip;
  return result;
}
