"""Canonical observed anchor transitions, beside the collector's ETA model.

Only matched, distinct, fresh provider fixes can establish a visit/departure.
The same private journal persists the small detector cursor and sanitized
outbox atomically. The parent publisher only relays these emitted events.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from stoptime.household import zone
from stoptime.route_plan import _explicit_entry
from stoptime.route_matching import afternoon_progress_bucket
from stoptime.telemetry import MAX_FRESH_FIX_AGE_SECONDS, MAX_ANCHOR_FIX_GAP_SECONDS

UTC = dt.timezone.utc
KINDS = (
    "afternoon_school_departure",
    "morning_previous_stop_arrival",
    "morning_previous_stop_departure",
)
REMINDER_KINDS = ("morning_scheduled_reminder", "afternoon_scheduled_reminder")
EVENT_TTL_SECONDS = 120
# Observed-position events outlive a slow provider feed: fixes the collector
# still accepts as fresh can already be up to 180 seconds old when recorded.
OBSERVED_EVENT_TTL_SECONDS = 300
MAX_FIX_AGE_SECONDS = MAX_FRESH_FIX_AGE_SECONDS
MAX_FIX_GAP_SECONDS = MAX_ANCHOR_FIX_GAP_SECONDS
MIN_SCHOOL_DWELL_SECONDS = 120
AFTERNOON_STATES = {"at_school", "not_at_school", "departed_school", "approaching_dropoff"}


def record_afternoon_position(state, anchor, sample, now):
    """Observe location status alongside the existing school departure detector.

    This never estimates an arrival time or emits a new push notification.
    Historical milestones retain their event clock; position claims retain GPS time.
    """
    fix = _time(sample.get("gpsLastUpdate"))
    lat, lon = _coordinate(sample.get("busLatitude"), 90), _coordinate(sample.get("busLongitude"), 180)
    if (sample.get("telemetryState") != "fresh" or sample.get("identityEvidenceState") != "matched"
            or any(sample.get(key) for key in ("assignmentChanged", "targetChanged", "invalidTelemetry", "quarantined"))
            or fix is None or lat is None or lon is None or not 0 <= (now-fix).total_seconds() <= MAX_FIX_AGE_SECONDS):
        return
    previous = _time(state.get("afternoonPositionFixAt"))
    if previous is not None and fix <= previous:
        return
    target = (_coordinate(sample.get("targetLatitude"), 90), _coordinate(sample.get("targetLongitude"), 180))
    distance = _distance((lat, lon), target) if None not in target else None
    last_distance = state.get("afternoonTargetDistance")
    near = (state.get("departed") and distance is not None and distance <= .5
            and isinstance(last_distance, (int, float)) and distance <= last_distance
            and previous is not None and (fix-previous).total_seconds() <= MAX_FIX_GAP_SECONDS)
    if state.get("departed") and not state.get("afternoonDepartedAt"):
        state["afternoonDepartedAt"] = _iso(_time(state.get("outsideAt")) or fix)
    if near:
        status, at = "approaching_dropoff", fix
    elif state.get("departed"):
        status, at = "departed_school", _time(state["afternoonDepartedAt"])
    elif _distance((lat, lon), (anchor.latitude, anchor.longitude)) <= anchor.exit_miles:
        status, at = "at_school", fix
    else:
        status, at = "not_at_school", fix
    state["afternoonPosition"] = {"state": status, "updatedAt": _iso(at)}
    state["afternoonPositionFixAt"] = _iso(fix)
    state["afternoonTargetDistance"] = distance


def record_route_progress(state, sample, current_match, now):
    """Keep the last accepted coarse position on distinct observed GPS time."""
    fix = _time(sample.get("gpsLastUpdate"))
    previous = _time(state.get("routeProgressFixAt"))
    invalid = (sample.get("identityEvidenceState") in {"mismatch", "invalid", "quarantined"}
               or sample.get("telemetryState") in {"invalid", "quarantined"}
               or any(sample.get(key) for key in (
                   "assignmentChanged", "targetChanged", "invalidTelemetry", "quarantined", "arrivalConfirmed")))
    if invalid:
        state.pop("routeProgress", None)
        if fix is not None and fix <= now and (previous is None or fix > previous):
            state["routeProgressFixAt"] = _iso(fix)
        return
    if (sample.get("telemetryState") != "fresh" or sample.get("identityEvidenceState") != "matched"
            or fix is None or not 0 <= (now - fix).total_seconds() <= MAX_FIX_AGE_SECONDS
            or previous is not None and fix <= previous):
        return
    # Even an unmatched observation consumes its fix. Rebuilding history or
    # republishing an unchanged GPS fix cannot advance the display later.
    state["routeProgressFixAt"] = _iso(fix)
    bucket = afternoon_progress_bucket(sample, current_match)
    if bucket is not None:
        state["routeProgress"] = {"bucket": bucket, "updatedAt": _iso(fix)}


def _time(value):
    if isinstance(value, dt.datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return result.astimezone(UTC) if result.utcoffset() is not None else None


def _iso(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _coordinate(value, bound):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and -bound <= number <= bound else None


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _distance(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2
    return 3958.7613 * 2 * math.asin(math.sqrt(min(1, h)))


@dataclass(frozen=True)
class Anchor:
    identity: str
    latitude: float
    longitude: float
    arrival_kind: str | None
    departure_kind: str
    enter_miles: float
    exit_miles: float


def select_anchor(sample: Mapping[str, Any], direction: str,
                  explicit_entries: Sequence[Mapping[str, Any]] = ()) -> Anchor | None:
    """Use authenticated school origin or an explicitly verified predecessor.

    A route's learned/earliest dwell is deliberately never a notification anchor.
    Morning adjacency must be positively configured against the exact private
    route/run/trip/target scope, and name the last explicit origin/stop.
    """
    if direction == "fromSchool":
        lat = _coordinate(sample.get("originLatitude"), 90)
        lon = _coordinate(sample.get("originLongitude"), 180)
        if lat is not None and lon is not None:
            return Anchor(_hash(["school", lat, lon]), lat, lon, None,
                          KINDS[0], .08, .10)
        return None
    if direction != "toSchool":
        return None
    entry = _explicit_entry(explicit_entries, sample)
    if entry is None or not isinstance(entry.get("alerts"), Mapping):
        return None
    alerts = entry["alerts"]
    if alerts.get("immediatelyPrecedesTarget") is not True:
        return None
    # Omitted stops retain a learned order in the ETA planner; that is not a
    # fully explicit notification order and cannot certify adjacency here.
    stops = entry.get("stops")
    if not isinstance(stops, list):
        return None
    ordered = ([entry["origin"]] if isinstance(entry.get("origin"), Mapping) else []) + stops
    if not ordered or any(not isinstance(item, Mapping) for item in ordered):
        return None
    identifiers = [item.get("id") for item in ordered]
    if any(not isinstance(identifier, str) or not identifier.strip() for identifier in identifiers):
        return None
    if len(set(identifiers)) != len(identifiers) or alerts.get("previousStopId") != identifiers[-1]:
        return None
    final = ordered[-1]
    lat, lon = _coordinate(final.get("latitude"), 90), _coordinate(final.get("longitude"), 180)
    target = (_coordinate(sample.get("targetLatitude"), 90), _coordinate(sample.get("targetLongitude"), 180))
    if lat is None or lon is None or None in target or _distance((lat, lon), target) <= .06:
        return None
    if any(_coordinate(item.get("latitude"), 90) is None or _coordinate(item.get("longitude"), 180) is None
           for item in ordered):
        return None
    return Anchor(_hash(["previous", identifiers[-1], lat, lon]), lat, lon,
                  KINDS[1], KINDS[2], .03, .06)


def _blank():
    return {"lastFixAt": None, "region": "unknown", "insideAt": None,
            "outsideAt": None, "outsideCount": 0, "arrived": False, "departed": False}


def _break_continuity(state):
    state.update(region="unknown", insideAt=None, outsideAt=None, outsideCount=0)


def advance(state: dict, anchor: Anchor, sample: Mapping[str, Any], now: dt.datetime):
    """Return canonical (kind, source fix) transitions, without estimating ETA.

    Entry uses two distinct fixes: outside then inside, or two inside fixes.
    Exit requires two distinct fixes outside the larger hysteresis radius after
    a witnessed inside fix. Ordinary missed polls preserve the visit; an actual
    identity conflict or a long interval between usable fixes breaks continuity.
    """
    fix = _time(sample.get("gpsLastUpdate"))
    lat, lon = _coordinate(sample.get("busLatitude"), 90), _coordinate(sample.get("busLongitude"), 180)
    valid = (sample.get("telemetryState") == "fresh" and sample.get("identityEvidenceState") == "matched"
             and not any(sample.get(key) for key in ("assignmentChanged", "targetChanged", "invalidTelemetry", "quarantined"))
             and fix is not None and lat is not None and lon is not None
             and 0 <= (now-fix).total_seconds() <= MAX_FIX_AGE_SECONDS)
    if not valid:
        # A missing response is not evidence that the witnessed visit stopped.
        # Explicit identity/lifecycle conflicts do invalidate continuity.
        if (sample.get("identityEvidenceState") in {"mismatch", "mismatched", "invalid", "quarantined"}
                or sample.get("telemetryState") == "quarantined"
                or any(sample.get(key) for key in ("assignmentChanged", "targetChanged", "quarantined"))):
            _break_continuity(state)
        return []
    previous = _time(state.get("lastFixAt"))
    if previous is not None and fix <= previous:
        return []
    if previous is not None and (fix-previous).total_seconds() > MAX_FIX_GAP_SECONDS:
        _break_continuity(state)
    state["lastFixAt"] = _iso(fix)
    if state["departed"]:
        return []
    distance = _distance((lat, lon), (anchor.latitude, anchor.longitude))
    events = []
    if distance <= anchor.enter_miles:
        earlier_region = state["region"]
        first_inside = _time(state["insideAt"])
        if first_inside is None:
            state["insideAt"] = _iso(fix)
        if not state["arrived"] and (earlier_region == "outside" or first_inside is not None):
            state["arrived"] = True
            if anchor.arrival_kind:
                events.append((anchor.arrival_kind, first_inside or fix))
        state.update(region="inside", outsideAt=None, outsideCount=0)
    elif distance >= anchor.exit_miles:
        if state["insideAt"] is not None:
            state["outsideCount"] += 1
            if state["outsideAt"] is None:
                state["outsideAt"] = _iso(fix)
            if state["outsideCount"] >= 2:
                if anchor.departure_kind == KINDS[0]:
                    inside_at, outside_at = _time(state["insideAt"]), _time(state["outsideAt"])
                    dwell = ((outside_at - inside_at).total_seconds()
                             if inside_at is not None and outside_at is not None else 0)
                    if dwell < MIN_SCHOOL_DWELL_SECONDS:
                        state.update(region="outside", insideAt=None, outsideAt=None,
                                     outsideCount=0, arrived=False)
                        return events
                if not state["arrived"]:
                    state["arrived"] = True
                    if anchor.arrival_kind:
                        events.append((anchor.arrival_kind, _time(state["insideAt"])))
                state["departed"] = True
                events.append((anchor.departure_kind, _time(state["outsideAt"])))
        else:
            state.update(region="outside", outsideAt=None, outsideCount=0)
    else:
        # The hysteresis band cannot confirm either boundary. Returning to it
        # breaks an outside candidate while retaining the witnessed visit.
        state.update(outsideAt=None, outsideCount=0)
    return events


class AnchorEventStore:
    """Two small tables in the existing private journal, no new service."""
    def __init__(self, path: Path, *, read_only=False, initialize=False):
        self.path = Path(path)
        if initialize:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise ValueError("Unsafe anchor journal")
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
        info = os.lstat(self.path)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Anchor journal must be an owner-only regular file")
        uri = self.path.resolve().as_uri() + ("?mode=ro" if read_only else "?mode=rw")
        self.db = sqlite3.connect(uri, uri=True, timeout=5)
        self.db.row_factory = sqlite3.Row
        if initialize:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS anchor_states (
                  direction TEXT PRIMARY KEY, scope_key TEXT NOT NULL,
                  service_date TEXT NOT NULL, assignment_hash TEXT NOT NULL,
                  available INTEGER NOT NULL, state_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS anchor_events (
                  id TEXT PRIMARY KEY, scope_key TEXT NOT NULL, kind TEXT NOT NULL,
                  observed_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                  created_at TEXT NOT NULL, acknowledged_at TEXT
                );
                CREATE TRIGGER IF NOT EXISTS anchor_events_no_delete BEFORE DELETE ON anchor_events
                  BEGIN SELECT RAISE(ABORT, 'anchor events are append-only'); END;
                CREATE TRIGGER IF NOT EXISTS anchor_events_immutable BEFORE UPDATE OF
                  id, scope_key, kind, observed_at, expires_at, created_at ON anchor_events
                  BEGIN SELECT RAISE(ABORT, 'anchor events are immutable'); END;
                CREATE TABLE IF NOT EXISTS scheduled_reminder_events (
                  id TEXT PRIMARY KEY, kind TEXT NOT NULL, service_date TEXT NOT NULL,
                  observed_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                  eta_json TEXT NOT NULL, created_at TEXT NOT NULL, acknowledged_at TEXT
                );
                CREATE TRIGGER IF NOT EXISTS scheduled_reminders_no_delete BEFORE DELETE ON scheduled_reminder_events
                  BEGIN SELECT RAISE(ABORT, 'reminder events are append-only'); END;
                CREATE TRIGGER IF NOT EXISTS scheduled_reminders_immutable BEFORE UPDATE OF
                  id, kind, service_date, observed_at, expires_at, eta_json, created_at ON scheduled_reminder_events
                  BEGIN SELECT RAISE(ABORT, 'reminder events are immutable'); END;
                CREATE TABLE IF NOT EXISTS reminder_scheduler_state (
                  singleton INTEGER PRIMARY KEY CHECK(singleton=1), updated_at TEXT NOT NULL
                );
            """)
            self.db.commit()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            if sidecar.exists() and not read_only:
                sidecar.chmod(0o600)

    def close(self):
        self.db.close()

    def record_sample(self, sample: Mapping[str, Any], *, direction: str,
                      service_date: str, journey_id: str, assignment_hash: str,
                      explicit_entries=(), current_match=None, now=None):
        if direction not in {"toSchool", "fromSchool"} or not journey_id or not assignment_hash:
            raise ValueError("Exact anchor event scope is required")
        dt.date.fromisoformat(service_date)
        now = (now or dt.datetime.now(UTC)).astimezone(UTC)
        anchor = select_anchor(sample, direction, explicit_entries)
        scope = _hash(["anchor-v1", service_date, direction, journey_id, assignment_hash,
                       anchor.identity if anchor else None])
        emitted = []
        with self.db:
            previous = self.db.execute("SELECT * FROM anchor_states WHERE direction=?", (direction,)).fetchone()
            state = json.loads(previous["state_json"]) if previous and previous["scope_key"] == scope else _blank()
            state["anchorIdentity"] = anchor.identity if anchor else None
            if anchor:
                for kind, source_at in advance(state, anchor, sample, now):
                    event_id = _hash(["anchor-event-v1", scope, kind])
                    event = {"id": event_id, "kind": kind, "observedAt": _iso(source_at),
                             "expiresAt": _iso(source_at + dt.timedelta(seconds=OBSERVED_EVENT_TTL_SECONDS))}
                    self.db.execute("INSERT OR IGNORE INTO anchor_events VALUES (?,?,?,?,?,?,NULL)",
                                    (event_id, scope, kind, event["observedAt"], event["expiresAt"], _iso(now)))
                    emitted.append(event)
                if direction == "fromSchool":
                    record_afternoon_position(state, anchor, sample, now)
                    record_route_progress(state, sample, current_match, now)
            self.db.execute("INSERT OR REPLACE INTO anchor_states VALUES (?,?,?,?,?,?)",
                            (direction, scope, service_date, assignment_hash, int(anchor is not None), json.dumps(state)))
        return emitted

    def afternoon_status(self, *, service_date, journey_id, assignment_hash, now):
        """Return the app's observed status, without coordinates or identifiers."""
        row = self.db.execute("SELECT * FROM anchor_states WHERE direction='fromSchool'").fetchone()
        if not row or row["service_date"] != service_date or row["assignment_hash"] != assignment_hash:
            return None
        state = json.loads(row["state_json"])
        scope = _hash(["anchor-v1", service_date, "fromSchool", journey_id, assignment_hash,
                       state.get("anchorIdentity")])
        if row["scope_key"] != scope:
            return None
        status = state.get("afternoonPosition")
        if not isinstance(status, dict) or status.get("state") not in AFTERNOON_STATES:
            return None
        at = _time(status.get("updatedAt"))
        if at is None or at > now or at.astimezone(zone()).date().isoformat() != service_date:
            return None
        from stoptime.adjudication import JourneyAdjudicationLedger
        if JourneyAdjudicationLedger(self.path.parent / "adjudications.jsonl").is_excluded(
                journey_id, service_date, "fromSchool", _iso(at)):
            return None
        return {"state": status["state"], "updatedAt": _iso(at)}

    def school_departed_at(self, *, service_date, journey_id, assignment_hash, now):
        """Read the confirmed school-exit event, independently of push expiry."""
        row = self.db.execute("SELECT * FROM anchor_states WHERE direction='fromSchool'").fetchone()
        if not row or row["service_date"] != service_date or row["assignment_hash"] != assignment_hash:
            return None
        state = json.loads(row["state_json"])
        scope = _hash(["anchor-v1", service_date, "fromSchool", journey_id, assignment_hash,
                       state.get("anchorIdentity")])
        if row["scope_key"] != scope:
            return None
        event_id = _hash(["anchor-event-v1", scope, KINDS[0]])
        event = self.db.execute("""SELECT observed_at,created_at FROM anchor_events
                                   WHERE id=? AND scope_key=? AND kind=?""",
                                (event_id, scope, KINDS[0])).fetchone()
        if not event:
            return None
        at, confirmed = _time(event["observed_at"]), _time(event["created_at"])
        if (at is None or confirmed is None or not at <= confirmed <= now
                or at.astimezone(zone()).date().isoformat() != service_date):
            return None
        from stoptime.adjudication import JourneyAdjudicationLedger
        if JourneyAdjudicationLedger(self.path.parent / "adjudications.jsonl").is_excluded(
                journey_id, service_date, "fromSchool", _iso(at)):
            return None
        return _iso(at)

    def route_progress(self, *, service_date, journey_id, assignment_hash, now):
        """Project only a scoped coarse position and its original source clock."""
        row = self.db.execute("SELECT * FROM anchor_states WHERE direction='fromSchool'").fetchone()
        if not row or row["service_date"] != service_date or row["assignment_hash"] != assignment_hash:
            return None
        state = json.loads(row["state_json"])
        scope = _hash(["anchor-v1", service_date, "fromSchool", journey_id, assignment_hash,
                       state.get("anchorIdentity")])
        if row["scope_key"] != scope:
            return None
        progress = state.get("routeProgress")
        if not isinstance(progress, dict) or set(progress) != {"bucket", "updatedAt"}:
            return None
        bucket, at = progress.get("bucket"), _time(progress.get("updatedAt"))
        if (type(bucket) is not int or not 0 <= bucket <= 4 or at is None or at > now
                or at.astimezone(zone()).date().isoformat() != service_date):
            return None
        from stoptime.adjudication import JourneyAdjudicationLedger
        if JourneyAdjudicationLedger(self.path.parent / "adjudications.jsonl").is_excluded(
                journey_id, service_date, "fromSchool", _iso(at)):
            return None
        return {"bucket": bucket, "updatedAt": _iso(at)}

    def previous_stop_status(self, *, service_date, journey_id, assignment_hash, now):
        """Read the existing emitted morning events, independent of push TTL."""
        row = self.db.execute("SELECT * FROM anchor_states WHERE direction='toSchool'").fetchone()
        if not row or row["service_date"] != service_date or row["assignment_hash"] != assignment_hash:
            return None
        state = json.loads(row["state_json"])
        scope = _hash(["anchor-v1", service_date, "toSchool", journey_id, assignment_hash,
                       state.get("anchorIdentity")])
        if row["scope_key"] != scope:
            return None
        from stoptime.adjudication import JourneyAdjudicationLedger
        ledger = JourneyAdjudicationLedger(self.path.parent / "adjudications.jsonl")
        names = {KINDS[1]: "previous_stop_arrived", KINDS[2]: "previous_stop_departed"}
        events = self.db.execute("SELECT kind,observed_at FROM anchor_events WHERE scope_key=? ORDER BY observed_at DESC", (scope,))
        for event in events:
            at = _time(event["observed_at"])
            if (event["kind"] in names and at is not None and at <= now
                    and at.astimezone(zone()).date().isoformat() == service_date
                    and not ledger.is_excluded(journey_id, service_date, "toSchool", _iso(at))):
                return {"state": names[event["kind"]], "updatedAt": _iso(at)}
        return None

    def pending_events(self, now=None):
        now = (now or dt.datetime.now(UTC)).astimezone(UTC)
        rows = self.db.execute("""SELECT e.* FROM anchor_events e JOIN anchor_states s ON e.scope_key=s.scope_key
                                 WHERE e.acknowledged_at IS NULL AND s.available=1 AND e.expires_at>?
                                 ORDER BY e.observed_at,e.kind LIMIT 3""", (_iso(now),)).fetchall()
        # Literal projection, never any scope, route, target, label or coordinate.
        events = [{"id": row["id"], "kind": row["kind"], "observedAt": row["observed_at"],
                 "expiresAt": row["expires_at"]} for row in rows
                if row["kind"] in KINDS and _time(row["observed_at"]) is not None
                and 0 <= (now-_time(row["observed_at"])).total_seconds() < OBSERVED_EVENT_TTL_SECONDS]
        if self._has_reminders():
            day = now.astimezone(zone()).date().isoformat()
            for row in self.db.execute("""SELECT * FROM scheduled_reminder_events
                                         WHERE acknowledged_at IS NULL AND service_date=? AND expires_at>?
                                         ORDER BY observed_at,kind LIMIT 2""", (day, _iso(now))):
                observed = _time(row["observed_at"])
                if row["kind"] in REMINDER_KINDS and observed and 0 <= (now-observed).total_seconds() < EVENT_TTL_SECONDS:
                    events.append({"id": row["id"], "kind": row["kind"], "observedAt": row["observed_at"],
                                   "expiresAt": row["expires_at"], "eta": json.loads(row["eta_json"])})
        return sorted(events, key=lambda event: (event["observedAt"], event["kind"]))[:3]

    def _has_reminders(self):
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduled_reminder_events'").fetchone() is not None

    def reminder_heartbeat(self, now):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO reminder_scheduler_state VALUES (1,?)", (_iso(now),))

    def reminder_availability(self, now=None):
        """Configured readiness survives sleep; it is not a live-source signal."""
        if not self._has_reminders():
            return {}
        row = self.db.execute("SELECT updated_at FROM reminder_scheduler_state WHERE singleton=1").fetchone()
        if row is None:
            return {}
        now = (now or dt.datetime.now(UTC)).astimezone(UTC)
        updated = _time(row["updated_at"])
        ready = updated is not None and 0 <= (now-updated).total_seconds() <= 7*86400
        return dict.fromkeys(REMINDER_KINDS, ready)

    def record_reminder(self, kind, service_date, observed_at, eta, *, now):
        """Persist one literal application capture per date/direction, even after restart."""
        if kind not in REMINDER_KINDS:
            raise ValueError("Unknown scheduled reminder kind")
        dt.date.fromisoformat(service_date)
        event_id = _hash(["scheduled-reminder-v1", service_date, kind])
        expires = observed_at + dt.timedelta(seconds=EVENT_TTL_SECONDS)
        event = {"id": event_id, "kind": kind, "observedAt": _iso(observed_at),
                 "expiresAt": _iso(expires), "eta": eta}
        with self.db:
            inserted = self.db.execute("INSERT OR IGNORE INTO scheduled_reminder_events VALUES (?,?,?,?,?,?,?,NULL)",
                                       (event_id, kind, service_date, event["observedAt"], event["expiresAt"],
                                        json.dumps(eta, separators=(",", ":"), allow_nan=False), _iso(now))).rowcount
        return event if inserted else None

    def acknowledge(self, identifiers, now=None):
        now = (now or dt.datetime.now(UTC)).astimezone(UTC)
        with self.db:
            self.db.executemany("UPDATE anchor_events SET acknowledged_at=COALESCE(acknowledged_at,?) WHERE id=?",
                                [(_iso(now), identifier) for identifier in identifiers])
            if self._has_reminders():
                self.db.executemany("UPDATE scheduled_reminder_events SET acknowledged_at=COALESCE(acknowledged_at,?) WHERE id=?",
                                    [(_iso(now), identifier) for identifier in identifiers])

    def set_capability(self, sample, *, direction, assignment_hash, explicit_entries=(),
                       readiness_source=None, now=None):
        """Initialize configured options from private verified scope, never GPS.

        Keep the active detector cursor when its exact assignment/anchor is
        unchanged; configuration initialization cannot erase a witnessed visit.
        """
        if direction not in {"toSchool", "fromSchool"} or not assignment_hash:
            raise ValueError("Exact capability scope is required")
        now = (now or dt.datetime.now(UTC)).astimezone(UTC)
        day = now.astimezone(zone()).date().isoformat()
        anchor = select_anchor(sample, direction, explicit_entries)
        identity = anchor.identity if anchor else None
        with self.db:
            previous = self.db.execute("SELECT * FROM anchor_states WHERE direction=?", (direction,)).fetchone()
            state = json.loads(previous["state_json"]) if previous else _blank()
            if previous and previous["assignment_hash"] == assignment_hash and state.get("anchorIdentity") == identity:
                if readiness_source is not None:
                    state["readinessSource"] = readiness_source
                self.db.execute("UPDATE anchor_states SET available=?,state_json=? WHERE direction=?",
                                (int(anchor is not None), json.dumps(state), direction))
                return
            state = _blank()
            state["anchorIdentity"] = identity
            if readiness_source is not None:
                state["readinessSource"] = readiness_source
            # No fictitious journey/fix or event is supplied to advance(). This
            # capability-only scope is replaced by the next owning collector.
            scope = _hash(["configured-anchor-v1", direction, assignment_hash, identity])
            self.db.execute("INSERT OR REPLACE INTO anchor_states VALUES (?,?,?,?,?,?)",
                            (direction, scope, day, assignment_hash, int(anchor is not None), json.dumps(state)))

    def availability(self, service_date=None, assignment_hashes=None):
        result = dict.fromkeys(KINDS, False)
        for row in self.db.execute("SELECT direction,available,service_date,assignment_hash FROM anchor_states"):
            if (service_date is not None and row["service_date"] != service_date) or not row["available"]:
                continue
            if assignment_hashes is not None and row["assignment_hash"] != assignment_hashes.get(row["direction"]):
                continue
            for kind in ([KINDS[0]] if row["direction"] == "fromSchool" else KINDS[1:]):
                result[kind] = True
        return result


def verified_contexts(data_dir: Path, now=None):
    """Bound capability to the collector's existing, recent authenticated context."""
    from stoptime.predeparture_service import read_private, NAMES
    from stoptime.run_state import read_run_state
    now = (now or dt.datetime.now(UTC)).astimezone(UTC)
    contexts = {}
    for direction, name in NAMES.items():
        try:
            context = read_private(Path(data_dir) / f"{name}-prediction-context.json")
            verified = _time(context.get("verifiedAt"))
            assignment = context.get("assignmentTargetHash")
            saved = context.get("sample")
            if (context.get("direction") != direction or not isinstance(assignment, str) or not assignment
                    or not isinstance(saved, dict) or verified is None
                    or not 0 <= (now-verified).total_seconds() <= 7*86400
                    or "".join(c for c in str(saved.get("tripType") or "").lower() if c.isalnum()) != direction.lower()):
                continue
            run = (read_run_state(Path(data_dir) / f"{name}-state.json")
                   or read_run_state(Path(data_dir) / f"{direction}-state.json"))
            if run and (run.get("direction") != direction or run.get("assignmentTargetHash") != assignment):
                # A later authenticated context can restore readiness after an
                # unauthenticated startup failure with no assignment evidence.
                updated = _time(run.get("updatedAt"))
                superseded_startup_failure = (
                    run.get("direction") == direction
                    and not run.get("assignmentTargetHash")
                    and run.get("phase") == "failed"
                    and run.get("exitReason") in {"fatal_error", "credentials_unavailable", "startup_timeout"}
                    and run.get("apiResponses") == 0
                    and run.get("lastSuccessfulApiAt") is None
                    and updated is not None and updated < verified
                )
                if not superseded_startup_failure:
                    continue
            contexts[direction] = context
        except (OSError, ValueError):
            continue
    return contexts


def _recent_morning_run(data_dir, now):
    from stoptime.run_state import read_run_state
    run = (read_run_state(Path(data_dir) / "morning-state.json")
           or read_run_state(Path(data_dir) / "toSchool-state.json"))
    successful = _time((run or {}).get("lastSuccessfulApiAt"))
    if (not run or run.get("direction") != "toSchool" or not run.get("assignmentTargetHash")
            or successful is None or not 0 <= (now-successful).total_seconds() <= 7*86400):
        return None
    return run


def capability_assignment_hashes(data_dir, store, now=None):
    """Read configuration eligibility, independently of live feed freshness."""
    now = (now or dt.datetime.now(UTC)).astimezone(UTC)
    hashes = {direction: value["assignmentTargetHash"]
              for direction, value in verified_contexts(data_dir, now).items()}
    if "toSchool" not in hashes:
        row = store.db.execute("SELECT assignment_hash,state_json FROM anchor_states WHERE direction='toSchool'").fetchone()
        if row and json.loads(row["state_json"]).get("readinessSource") == "confirmed_private_anchor":
            run = _recent_morning_run(data_dir, now)
            if run and row["assignment_hash"] == run["assignmentTargetHash"]:
                hashes["toSchool"] = row["assignment_hash"]
    return hashes


def initialize_capabilities(data_dir: Path, *, explicit_entries=(), now=None):
    """Offline installation helper: verified configuration in, flags only out.

    Before the first prediction context exists, an explicitly confirmed morning
    anchor may bind to a recent existing run hash. This creates configuration
    readiness only, never an authenticated context, source fix or transition.
    """
    now = (now or dt.datetime.now(UTC)).astimezone(UTC)
    contexts = verified_contexts(data_dir, now)
    store = AnchorEventStore(Path(data_dir) / "observations.sqlite3", initialize=True)
    try:
        for direction, context in contexts.items():
            store.set_capability(context["sample"], direction=direction,
                                 assignment_hash=context["assignmentTargetHash"],
                                 explicit_entries=explicit_entries, now=now)
        if "toSchool" not in contexts:
            run = _recent_morning_run(data_dir, now)
            if run:
                matches = [entry for entry in explicit_entries
                           if isinstance(entry.get("alerts"), Mapping)
                           and entry["alerts"].get("assignmentTargetHash") == run["assignmentTargetHash"]
                           and "".join(c for c in str(entry.get("tripType") or "").lower() if c.isalnum()) == "toschool"]
                configured = {}
                if len(matches) == 1 and isinstance(matches[0].get("target"), Mapping):
                    entry, target = matches[0], matches[0]["target"]
                    configured = {key: entry.get(key) for key in ("route_label", "run_label", "tripType")}
                    configured.update(targetLatitude=target.get("latitude"), targetLongitude=target.get("longitude"),
                                      targetStopTime=target.get("time"))
                anchor = select_anchor(configured, "toSchool", matches if len(matches) == 1 else ())
                store.set_capability(configured, direction="toSchool", assignment_hash=run["assignmentTargetHash"],
                                     explicit_entries=matches if len(matches) == 1 else (),
                                     readiness_source="confirmed_private_anchor" if anchor else None, now=now)
        return store.availability(assignment_hashes=capability_assignment_hashes(data_dir, store, now))
    finally:
        store.close()


def main():
    from stoptime.route_plan import load_private_route_plans
    parser = argparse.ArgumentParser(description="Initialize alert options from saved context or explicitly confirmed private morning configuration; no provider requests or transition events")
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".local/share/stop-time")
    parser.add_argument("--route-plan", type=Path)
    args = parser.parse_args()
    flags = initialize_capabilities(args.data_dir, explicit_entries=load_private_route_plans(args.route_plan))
    print(json.dumps(flags, separators=(",", ":")))


if __name__ == "__main__":
    main()
