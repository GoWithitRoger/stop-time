"""Live-sample construction and arrival/departure detection."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import replace
from typing import Any, Dict, List, Optional

from stoptime.household import household
from stoptime.clock import parse_clock_minutes as _parse_clock_minutes
from stoptime.eta_policy import as_float
from stoptime.forecasting import OutlookResult
from stoptime.history import (
    _target_identity as history_target_identity,
    ARRIVAL_APPROACH_RADIUS_MILES,
    ARRIVAL_MAX_EARLY_MINUTES,
    ARRIVAL_RADIUS_MILES,
)
from stoptime.telemetry import parse_server_time, sample_telemetry_state
from stoptime.trips import (
    _timestamp_clock_minutes,
    _trip_origin_stop,
    _trip_target_stop,
    as_coordinate,
    haversine_miles,
)


ETA_BEARING_FIELDS = (
    "trendEtaMinutes",
)


def build_sample(
    trip: Dict[str, Any],
    live: Dict[str, Any],
    *,
    traffic: Optional[Dict[str, float]] = None,
    traffic_age_seconds: Optional[float] = None,
    trend_eta: Optional[float] = None,
) -> Dict[str, Any]:
    bus_lat = as_coordinate(live.get("latitude"), latitude=True)
    bus_lon = as_coordinate(live.get("longitude"), latitude=False)
    target = _trip_target_stop(trip)
    origin = _trip_origin_stop(trip)
    target_lat = as_coordinate(target.get("latitude"), latitude=True)
    target_lon = as_coordinate(target.get("longitude"), latitude=False)
    origin_lat = as_coordinate(origin.get("latitude"), latitude=True)
    origin_lon = as_coordinate(origin.get("longitude"), latitude=False)

    straight = None
    if None not in (bus_lat, bus_lon, target_lat, target_lon):
        straight = haversine_miles(bus_lat, bus_lon, target_lat, target_lon)  # type: ignore[arg-type]

    observed_at = dt.datetime.now().astimezone()
    gps_dt = parse_server_time(live.get("reported_at"))
    age = None
    if gps_dt:
        age = max(0.0, (observed_at.astimezone(dt.timezone.utc) - gps_dt).total_seconds())

    vehicle = trip.get("bus") if isinstance(trip.get("bus"), dict) else {}
    identity = (
        live.get("_vehicle_identity")
        if isinstance(live.get("_vehicle_identity"), dict)
        else {}
    )
    assigned_vehicle_id = identity.get("assigned_vehicle_id") or vehicle.get("bus_id")
    observed_vehicle_id = (
        identity.get("observed_vehicle_id")
        if identity
        else live.get("bus_id")
    )
    inferred_identity_state = (
        "missing"
        if observed_vehicle_id in (None, "")
        else "matched"
        if str(observed_vehicle_id).casefold()
        == str(assigned_vehicle_id or "").casefold()
        else "mismatch"
    )
    identity_state = str(identity.get("state") or inferred_identity_state).strip().casefold()
    if identity_state not in {"matched", "missing", "mismatch"}:
        identity_state = "missing"
    route_progress_miles, route_progress_compatible, route_progress_evidence = None, None, None
    sample = {
        "observedAt": observed_at.isoformat(timespec="seconds"),
        "route_label": trip.get("route_label"),
        "run_label": trip.get("run_label"),
        "tripType": trip.get("direction"),
        "vehicle": vehicle.get("bus_label") or observed_vehicle_id,
        # Never substitute the requested assignment for the observed live ID.
        "bus_id": observed_vehicle_id,
        "assignedVehicleId": assigned_vehicle_id,
        "observedVehicleId": observed_vehicle_id,
        "identityEvidenceState": identity_state,
        "busLatitude": bus_lat,
        "busLongitude": bus_lon,
        "gpsLastUpdate": gps_dt.isoformat() if gps_dt else live.get("reported_at"),
        "gpsAgeSeconds": age,
        "targetStopTime": target.get("scheduled_time"),
        "targetLatitude": target_lat,
        "targetLongitude": target_lon,
        # Learning and current matching use the same exact geographic/time
        # identity.  Assignment hashes identify durable run state only and
        # must never be used as a traffic destination identity.
        "_targetIdentity": history_target_identity(
            target_lat, target_lon, target.get("scheduled_time")
        ),
        "originLatitude": origin_lat,
        "originLongitude": origin_lon,
        "originStopTime": origin.get("scheduled_time"),
        "straightLineMiles": straight,
        "trafficEtaMinutes": traffic.get("minutes") if traffic else None,
        "trafficRoadMiles": traffic.get("miles") if traffic else None,
        "trafficAgeSeconds": traffic_age_seconds if traffic else None,
        # Reserve private CSV columns from the first sample. Traffic evidence
        # normally arrives after the header is written, so adding these keys
        # only on a provider response would fail against the open-file schema.
        "trafficRequestDepartureAt": None,
        "trafficFetchedAt": None,
        "trafficSourceFixAt": None,
        "trafficSourceLatitude": None,
        "trafficSourceLongitude": None,
        "trafficDurationSeconds": None,
        "trafficProvider": None,
        "trafficMethod": None,
        "trafficDestinationIdentity": None,
        "trendEtaMinutes": trend_eta,
        "learnedStopPositionBeforeTarget": None,
        "learnedStopEvidenceState": None,
        "learnedStopMedianDwellSeconds": None,
        "routeProgressState": None,
        "routeProgressEvidence": route_progress_evidence,
        "routeProgressMiles": route_progress_miles,
        "routeProgressCompatible": route_progress_compatible,
        "departureBaselineJourneys": None,
        "typicalDepartureTime": None,
        "departureWindowStart": None,
        "departureWindowEnd": None,
        "observedDepartureAt": None,
        "telemetryState": None,
        "routeBaselineJourneys": None,
        "routeDistanceMiles": None,
        "predictionState": "warming",
        "outlookStatusReason": "insufficient_route_baseline",
        "alertCodes": None,
        "newAlertCodes": None,
        "newArrivalNoticeCodes": None,
        "arrivalNoticeQualityState": None,
        "arrivalNoticeReadyThresholds": None,
        "arrivalConfirmed": False,
        "collectionPhase": "pre_arrival",
        "geofenceDepartureObserved": False,
    }
    sample["telemetryState"] = sample_telemetry_state(sample)
    return sample


def clear_eta_outputs(sample: Dict[str, Any]) -> None:
    """Withhold every estimate-bearing field while retaining raw evidence."""

    for field in ETA_BEARING_FIELDS:
        sample[field] = None
    sample["outlookStatusReason"] = sample.get("outlookStatusReason") or "insufficient_evidence"


def merge_event_codes(*values: Any) -> str:
    codes: List[str] = []
    for value in values:
        for code in str(value or "").split(";"):
            code = code.strip()
            if code and code not in codes:
                codes.append(code)
    return ";".join(codes)


class ArrivalDetector:
    """Confirm target arrival from consecutive fresh, distinct GPS fixes."""

    def __init__(
        self,
        *,
        radius_miles: float = ARRIVAL_RADIUS_MILES,
        approach_radius_miles: float = ARRIVAL_APPROACH_RADIUS_MILES,
        max_early_minutes: float = ARRIVAL_MAX_EARLY_MINUTES,
    ):
        self.radius_miles = radius_miles
        self.approach_radius_miles = approach_radius_miles
        self.max_early_minutes = max_early_minutes
        self._last_near_fix: Optional[dt.datetime] = None
        self._seen_outside_approach = False

    def update(self, sample: Dict[str, Any]) -> bool:
        distance = as_float(sample.get("straightLineMiles"))
        raw_age = str(sample.get("gpsAgeSeconds") or "").strip()
        age = as_float(raw_age) if raw_age else None
        fix_at = parse_server_time(sample.get("gpsLastUpdate"))
        observed_at = parse_server_time(sample.get("observedAt"))
        if (
            distance is None
            or distance < 0
            or fix_at is None
            or observed_at is None
            or (raw_age and age is None)
            or (age is not None and not 0 <= age <= 120)
            or not -30 <= (observed_at - fix_at).total_seconds() <= 120
        ):
            self._last_near_fix = None
            return False
        if distance > self.approach_radius_miles:
            self._seen_outside_approach = True
        if distance > self.radius_miles:
            self._last_near_fix = None
            return False

        scheduled_minutes = _parse_clock_minutes(sample.get("targetStopTime"))
        if scheduled_minutes is not None:
            observed_minutes = _timestamp_clock_minutes(sample.get("observedAt"))
            if observed_minutes is None:
                self._last_near_fix = None
                return False
            minutes_from_schedule = (
                observed_minutes - scheduled_minutes + 720.0
            ) % 1440.0 - 720.0
            if minutes_from_schedule < -self.max_early_minutes:
                self._last_near_fix = None
                return False
        elif not self._seen_outside_approach:
            self._last_near_fix = None
            return False
        if self._last_near_fix is None:
            self._last_near_fix = fix_at
            return False
        elapsed = (fix_at - self._last_near_fix).total_seconds()
        if elapsed <= 0:
            return False
        self._last_near_fix = fix_at
        return 10 <= elapsed <= 180


class GeofenceDepartureDetector:
    """Flag departure after two fresh, distinct fixes outside the stop radius."""

    def __init__(self, *, radius_miles: float = ARRIVAL_RADIUS_MILES):
        self.radius_miles = radius_miles
        self._last_fix_at: Optional[dt.datetime] = None
        self._outside_fixes = 0
        self._departed = False

    def update(self, sample: Dict[str, Any]) -> bool:
        if self._departed:
            return False
        distance = as_float(sample.get("straightLineMiles"))
        raw_age = str(sample.get("gpsAgeSeconds") or "").strip()
        age = as_float(raw_age) if raw_age else None
        fix_at = parse_server_time(sample.get("gpsLastUpdate"))
        observed_at = parse_server_time(sample.get("observedAt"))
        if (
            sample.get("telemetryState") != "fresh"
            or sample.get("identityEvidenceState") != "matched"
            or any(sample.get(key) for key in ("assignmentChanged", "targetChanged", "invalidTelemetry", "quarantined"))
            or distance is None
            or distance < 0
            or fix_at is None
            or observed_at is None
            or (raw_age and age is None)
            or (age is not None and not 0 <= age <= 120)
            or not -30 <= (observed_at - fix_at).total_seconds() <= 120
        ):
            self._outside_fixes = 0
            return False
        if self._last_fix_at is not None and fix_at <= self._last_fix_at:
            return False
        if distance <= self.radius_miles:
            self._last_fix_at = fix_at
            self._outside_fixes = 0
            return False
        if self._last_fix_at is not None:
            elapsed = (fix_at - self._last_fix_at).total_seconds()
            if elapsed <= 0:
                return False
            if elapsed > 180:
                self._outside_fixes = 0
        self._last_fix_at = fix_at
        self._outside_fixes += 1
        if self._outside_fixes < 2:
            return False
        self._departed = True
        return True


def canonical_telemetry(
    sample: Dict[str, Any], *, direction: str, journey_id: Optional[str],
    service_date: str, received_at: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Build the bounded Journal telemetry record from an operational sample."""
    observed = sample.get("observedAt")
    fix_at = sample.get("gpsLastUpdate")
    lifecycle = {
        key: bool(sample.get(key))
        for key in ("quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry")
        if key in sample
    }
    provenance = {
        "serviceTimezone": household().timezone,
        "gps": {"state": sample.get("telemetryState", "unknown"), "observedAt": observed, "fixAt": fix_at, "ageSeconds": sample.get("gpsAgeSeconds")},
        "identity": {"state": sample.get("identityEvidenceState", "missing")},
        "route": {"state": sample.get("routeEvidenceState", "unknown"), "incompatible": bool(sample.get("incompatibleRoute", False))},
    }
    if lifecycle:
        provenance["lifecycle"] = lifecycle
    receipt = received_at or dt.datetime.now(dt.timezone.utc)
    if receipt.tzinfo is None or receipt.utcoffset() is None:
        raise ValueError("received_at must include a timezone")
    receipt = receipt.astimezone(dt.timezone.utc)
    return {
        "schemaVersion": 3, "recordKind": "telemetry", "serviceDate": service_date,
        "serviceTimezone": household().timezone, "direction": direction, "journeyId": journey_id,
        "targetEvent": "geofence", "observedAt": observed, "receivedAt": receipt.isoformat(timespec="seconds"),
        "fixAt": fix_at, "telemetryState": sample.get("telemetryState"),
        "collectionPhase": sample.get("collectionPhase"), "geofenceDepartureObserved": bool(sample.get("geofenceDepartureObserved", False)),
        "arrivalConfirmed": bool(sample.get("arrivalConfirmed", False)), "predictionState": sample.get("predictionState"),
        "predictionBlockedReason": sample.get("outlookStatusReason"),
        "identityEvidenceState": sample.get("identityEvidenceState"), "busLatitude": sample.get("busLatitude"),
        "busLongitude": sample.get("busLongitude"), "provenance": provenance,
        "routeEvidenceState": sample.get("routeEvidenceState"), "quarantined": bool(sample.get("quarantined", False)),
        "assignmentChanged": bool(sample.get("assignmentChanged", False)), "targetChanged": bool(sample.get("targetChanged", False)),
        "invalidTelemetry": sample.get("telemetryState") == "invalid", "incompatibleRoute": bool(sample.get("incompatibleRoute", False)),
    }


def _curb_outlook(outlook: OutlookResult, adjustment: Dict[str, Any]) -> OutlookResult:
    """Shift a geofence outlook by the exact learned curb adjustment."""

    offset = float(adjustment.get("median", 0.0))
    if not math.isfinite(offset) or not 0 <= offset <= 20:
        raise ValueError("curb adjustment is invalid")
    delta = dt.timedelta(minutes=offset)
    provenance = dict(outlook.provenance)
    history = dict(provenance.get("history") or {})
    history["residualJourneys"] = int(adjustment.get("days", 0))
    provenance["history"] = history
    # A re-read geofence outlook can be qualified as "limited" for aged
    # evidence while its stored provenance keeps the status as issued. The
    # journal rejects a record whose two statuses differ.
    if "evidenceStatus" in provenance:
        provenance["evidenceStatus"] = outlook.evidence_status
    low = outlook.predicted_arrival_low_at + delta if outlook.predicted_arrival_low_at else None
    high = outlook.predicted_arrival_high_at + delta if outlook.predicted_arrival_high_at else None
    arrival = outlook.predicted_arrival_at + delta if outlook.predicted_arrival_at else None
    estimate = outlook.estimate_minutes + offset if outlook.estimate_minutes is not None else None
    trigger = dict(outlook.trigger)
    key = str(trigger.get("opportunityKey") or "")
    if key.startswith("event:") or key.startswith("sched:"):
        key = key.replace(":geofence:", ":curb:", 1)
    elif key.startswith("demand:"):
        key = key + ":curb"
    trigger["opportunityKey"] = key or None
    return replace(
        outlook,
        outlook_id=None,
        target_event="curb",
        estimate_minutes=estimate,
        predicted_arrival_at=arrival,
        predicted_arrival_low_at=low,
        predicted_arrival_high_at=high,
        provenance=provenance,
        trigger=trigger,
    )
