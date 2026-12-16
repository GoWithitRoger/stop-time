"""Private morning lifecycle observations, separate from ETA and push events."""
from __future__ import annotations

import datetime as dt
import json
from stoptime.household import zone
from stoptime.adjudication import JourneyAdjudicationLedger

from stoptime.anchor_events import (
    Anchor, AnchorEventStore, _blank, _break_continuity, _coordinate,
    _distance, _hash, _iso, _time, advance,
    MAX_FIX_AGE_SECONDS, MAX_FIX_GAP_SECONDS, MIN_SCHOOL_DWELL_SECONDS,
)



def school_anchor(sample):
    # For a to_school trip the origin fields are the school end of the trip.
    # Never substitute an ETA planner's previous stop or learned route origin.
    latitude = _coordinate(sample.get("originLatitude"), 90)
    longitude = _coordinate(sample.get("originLongitude"), 180)
    pickup = (_coordinate(sample.get("targetLatitude"), 90),
              _coordinate(sample.get("targetLongitude"), 180))
    if latitude is None or longitude is None or None in pickup:
        return None
    if _distance((latitude, longitude), pickup) <= .10:
        return None
    return Anchor(_hash(["morning-school", latitude, longitude, sample.get("originStopTime")]),
                  latitude, longitude, "school_arrived", "unused", .06, .10)

def observe_school_campus(state, anchor, sample, now, previous_fix=None):
    """The school map point need not be the bus unloading bay.

    Preserve tight-point entry; confirm the existing outer campus envelope
    only after a witnessed dwell on distinct, ordered, fresh source fixes.
    """
    fix = _time(sample.get('gpsLastUpdate'))
    lat, lon = _coordinate(sample.get('busLatitude'), 90), _coordinate(sample.get('busLongitude'), 180)
    conflict = (sample.get('identityEvidenceState') in {'mismatch', 'mismatched', 'invalid', 'quarantined'}
                or any(sample.get(k) for k in ('assignmentChanged', 'targetChanged', 'invalidTelemetry', 'quarantined')))
    if conflict:
        state.pop('campusVisit', None)
        return None
    if (sample.get('telemetryState') != 'fresh' or sample.get('identityEvidenceState') != 'matched'
            or fix is None or lat is None or lon is None
            or not 0 <= (now-fix).total_seconds() <= MAX_FIX_AGE_SECONDS):
        return None
    visit = state.get('campusVisit') or {}
    previous = _time(visit.get('lastFixAt'))
    if previous_fix is not None:
        previous = max(previous, previous_fix) if previous is not None else previous_fix
    if previous is not None and fix <= previous:
        return None
    if previous is not None and (fix-previous).total_seconds() > MAX_FIX_GAP_SECONDS:
        visit = {}
    if _distance((lat, lon), (anchor.latitude, anchor.longitude)) > anchor.exit_miles:
        state.pop('campusVisit', None)
        return None
    first = _time(visit.get('firstFixAt')) or fix
    visit.update(firstFixAt=_iso(first), lastFixAt=_iso(fix), fixes=visit.get('fixes', 0)+1)
    state['campusVisit'] = visit
    if visit['fixes'] >= 3 and (fix-first).total_seconds() >= MIN_SCHOOL_DWELL_SECONDS:
        return first
    return None


class MorningStatusStore(AnchorEventStore):
    """Reuse journal safety checks, with a wholly separate morning cursor."""
    def __init__(self, path, *, read_only=False, initialize=False):
        super().__init__(path, read_only=read_only, initialize=initialize)
        self.adjudications = JourneyAdjudicationLedger(self.path.parent / "adjudications.jsonl")
        if initialize:
            self.db.execute("""CREATE TABLE IF NOT EXISTS morning_status_state (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                service_date TEXT NOT NULL, journey_id TEXT NOT NULL,
                assignment_hash TEXT NOT NULL, scope_key TEXT NOT NULL,
                state_json TEXT NOT NULL
            )""")
            self.db.commit()

    def _read(self, service_date, journey_id, assignment_hash):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='morning_status_state'").fetchone():
            return None
        row = self.db.execute("SELECT * FROM morning_status_state WHERE singleton=1").fetchone()
        if row and (row["service_date"], row["journey_id"], row["assignment_hash"]) == (service_date, journey_id, assignment_hash):
            return row
        return None

    def begin(self, sample, *, service_date, journey_id, assignment_hash, deadline):
        """Pin the original maximum clock; restarts can only shorten it."""
        dt.date.fromisoformat(service_date)
        limit = _time(deadline)
        if not journey_id or not assignment_hash or limit is None:
            raise ValueError("Exact morning scope and bounded deadline are required")
        anchor = school_anchor(sample)
        scope = _hash(["morning-status-v1", service_date, journey_id, assignment_hash,
                       anchor.identity if anchor else None])
        with self.db:
            row = self._read(service_date, journey_id, assignment_hash)
            state = json.loads(row["state_json"]) if row and row["scope_key"] == scope else {
                "detector": _blank(), "schoolArrivedAt": None,
            }
            prior = _time(state.get("deadline"))
            state["deadline"] = _iso(min(prior, limit) if prior else limit)
            self.db.execute("INSERT OR REPLACE INTO morning_status_state VALUES (1,?,?,?,?,?)",
                            (service_date, journey_id, assignment_hash, scope, json.dumps(state)))
        return _time(state["deadline"])

    def observation_deadline(self, *, service_date, journey_id, assignment_hash):
        row = self._read(service_date, journey_id, assignment_hash)
        return _time(json.loads(row["state_json"]).get("deadline")) if row else None

    def observation_pending(self, *, service_date, journey_id, assignment_hash, now):
        """An uncleanly stopped tail may resume only inside its original cap."""
        row = self._read(service_date, journey_id, assignment_hash)
        state = json.loads(row["state_json"]) if row else {}
        deadline = _time(state.get("deadline"))
        return bool(deadline and now < deadline and state.get("schoolArrivedAt") is None)

    def record_sample(self, sample, *, service_date, journey_id, assignment_hash,
                      pickup_at=None, departure_at=None, now=None):
        now = _time(now) or dt.datetime.now(dt.timezone.utc)
        with self.db:
            row = self._read(service_date, journey_id, assignment_hash)
            if row is None:
                return None
            state = json.loads(row["state_json"])
            anchor = school_anchor(sample)
            scope = _hash(["morning-status-v1", service_date, journey_id, assignment_hash,
                           anchor.identity if anchor else None])
            if scope != row["scope_key"]:
                return None
            pickup, departure = _time(pickup_at), _time(departure_at)
            fix, deadline = _time(sample.get("gpsLastUpdate")), _time(state.get("deadline"))
            # A school visit before the witnessed pickup/departure is irrelevant.
            ordered = (pickup is not None and departure is not None and pickup < departure
                       and fix is not None and departure < fix <= now
                       and fix.astimezone(zone()).date().isoformat() == service_date
                       and not self.adjudications.is_excluded(journey_id, service_date, "toSchool", _iso(fix)))
            if state.get("schoolArrivedAt") is None:
                if not ordered or not anchor or deadline is None or now >= deadline:
                    _break_continuity(state["detector"])
                    state.pop("campusVisit", None)
                else:
                    previous_fix = _time(state["detector"].get("lastFixAt"))
                    for kind, source_at in advance(state["detector"], anchor, sample, now):
                        if kind == "school_arrived" and source_at > departure:
                            state["schoolArrivedAt"] = _iso(source_at)
                    campus_at = observe_school_campus(state, anchor, sample, now, previous_fix)
                    if state["schoolArrivedAt"] is None and campus_at is not None:
                        state["schoolArrivedAt"] = _iso(campus_at)
                self.db.execute("UPDATE morning_status_state SET state_json=? WHERE singleton=1",
                                (json.dumps(state),))
        return state.get("schoolArrivedAt")

    def school_arrival(self, *, service_date, journey_id, assignment_hash,
                       pickup_at, departure_at, now):
        row = self._read(service_date, journey_id, assignment_hash)
        arrived = _time(json.loads(row["state_json"]).get("schoolArrivedAt")) if row else None
        pickup, departure = _time(pickup_at), _time(departure_at)
        if (arrived and pickup and departure and pickup < departure < arrived <= now
                and arrived.astimezone(zone()).date().isoformat() == service_date
                and not self.adjudications.is_excluded(journey_id, service_date, "toSchool", _iso(arrived))):
            return arrived
        return None
