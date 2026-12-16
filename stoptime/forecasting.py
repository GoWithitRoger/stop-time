"""Deterministic ETA result, issuance, and traffic contracts."""
from __future__ import annotations

import datetime as dt
import math
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Optional, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from stoptime.household import household
from stoptime.telemetry import parse_server_time

# Timing contract between traffic refresh, collector polling and the parent page.
# Evidence must still be inside its age limit when its replacement reaches a
# reader, or the page shows "Last estimate" for part of every refresh cycle:
# - the collector requests traffic one poll early, so the replacement is fetched
#   before the old response passes its age limit (traffic_refresh_lead_seconds);
# - the published expiry allows one publisher cycle plus one page refresh for
#   that replacement to arrive (PARENT_DELIVERY_ALLOWANCE_SECONDS).
POLL_OVERHEAD_SECONDS = 5.0
PARENT_DELIVERY_ALLOWANCE_SECONDS = 60.0


def traffic_refresh_lead_seconds(poll_interval_seconds: Optional[float]) -> float:
    """How early a refresh must be due for the poll that runs it to be in time."""
    if poll_interval_seconds is None or not math.isfinite(poll_interval_seconds) or poll_interval_seconds <= 0:
        return 0.0
    return float(poll_interval_seconds) + POLL_OVERHEAD_SECONDS



def _timestamp(value: Any) -> Optional[dt.datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def future_traffic_max_age_seconds(traffic: Any, now: dt.datetime) -> Optional[float]:
    """Bounded validity for a cached future-departure road forecast, never live GPS.

    The ordinary traffic clock remains unchanged. This exception is valid only
    while the exact explicitly modeled fixed-stop departure is still ahead.
    """
    if (not isinstance(traffic, Mapping) or traffic.get("phase") != "predeparture_forecast"
            or traffic.get("state") != "conditional" or traffic.get("sourceKind") != "fixed_stop"
            or traffic.get("sourceFixAt") is not None):
        return None
    refresh = traffic.get("refresh")
    age = refresh.get("maxAgeSeconds") if isinstance(refresh, Mapping) else None
    if isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age) or not 180 <= age <= 1800:
        return None
    requested = _timestamp(traffic.get("requestedAt"))
    fetched = _timestamp(traffic.get("fetchedAt"))
    departure = _timestamp(traffic.get("providerDepartureAt"))
    hypothesis = _timestamp(traffic.get("departureHypothesisAt"))
    current = _timestamp(now)
    if requested is None or fetched is None or departure is None or hypothesis is None or current is None:
        return None
    if not requested <= fetched <= current < departure or hypothesis != departure:
        return None
    return float(age)


def _required_timestamp(value: Any, name: str) -> dt.datetime:
    parsed = _timestamp(value)
    if parsed is None:
        raise ValueError(f"{name} must be an aware timestamp")
    return parsed


def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


@dataclass(frozen=True)
class OutlookResult:
    """Canonical outward outlook; optional absence is represented by null."""
    schema_version: int = 3
    outlook_id: Optional[str] = None
    record_kind: str = "forecast"
    outlook_kind: str = "insufficient_evidence"
    service_date: Optional[str] = None
    service_timezone: str = field(default_factory=lambda: household().timezone)
    direction: Optional[str] = None
    journey_id: Optional[str] = None
    target_event: str = "geofence"
    issued_at: Optional[dt.datetime] = None
    evidence_at: Optional[dt.datetime] = None
    current_state: str = "current"
    estimate_minutes: Optional[float] = None
    predicted_arrival_at: Optional[dt.datetime] = None
    predicted_arrival_low_at: Optional[dt.datetime] = None
    predicted_arrival_high_at: Optional[dt.datetime] = None
    method: str = "none"
    evidence_status: str = "not_applicable"
    status_reason: str = ""
    confidence_percent: None = None
    interval_state: Optional[str] = None
    calibration: Mapping[str, Any] = field(default_factory=lambda: {"state": "not_released", "version": None, "nominalCoveragePercent": None, "cohort": None})
    candidate_estimates: tuple[Mapping[str, Any], ...] = ()
    exclusion_reasons: tuple[str, ...] = ()
    provenance: Mapping[str, Any] = field(default_factory=dict)
    trigger: Mapping[str, Any] = field(default_factory=dict)
    source_outlook_id: Optional[str] = None
    evidence_reused: bool = False
    retrospective: bool = False

    def __post_init__(self) -> None:
        for name in ("issued_at", "evidence_at", "predicted_arrival_at", "predicted_arrival_low_at", "predicted_arrival_high_at"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _required_timestamp(value, name))
        object.__setattr__(self, "confidence_percent", None)

    @staticmethod
    def _iso(value: Optional[dt.datetime]) -> Optional[str]:
        return value.isoformat(timespec="seconds") if value is not None else None

    def to_dict(self, redact_coordinates: bool = True) -> dict[str, Any]:
        def copy_value(value: Any) -> Any:
            if isinstance(value, Mapping):
                return {
                    key: (None if redact_coordinates and key in {"sourceLatitude", "sourceLongitude"} else copy_value(item))
                    for key, item in value.items()
                }
            if isinstance(value, (list, tuple)):
                return [copy_value(item) for item in value]
            return value
        provenance = copy_value(self.provenance)
        if redact_coordinates and isinstance(provenance, dict):
            provenance["coordinatesRedacted"] = True
        current = self.current_state == "current"
        candidates = copy_value(self.candidate_estimates)
        if not current:
            for candidate in candidates:
                if isinstance(candidate, dict):
                    for key in ("estimateMinutes", "lowMinutes", "highMinutes", "arrivalAt", "lowAt", "highAt"):
                        if key in candidate:
                            candidate[key] = None
        return {
            "schemaVersion": self.schema_version, "outlookId": self.outlook_id,
            "recordKind": self.record_kind, "outlookKind": self.outlook_kind,
            "serviceDate": self.service_date, "serviceTimezone": self.service_timezone,
            "direction": self.direction, "journeyId": self.journey_id,
            "targetEvent": self.target_event, "issuedAt": self._iso(self.issued_at),
            "evidenceAt": self._iso(self.evidence_at), "currentState": self.current_state,
            "estimateMinutes": self.estimate_minutes if current else None,
            "predictedArrivalAt": self._iso(self.predicted_arrival_at) if current else None,
            "predictedArrivalLowAt": self._iso(self.predicted_arrival_low_at) if current else None,
            "predictedArrivalHighAt": self._iso(self.predicted_arrival_high_at) if current else None,
            "method": self.method, "evidenceStatus": self.evidence_status,
            "statusReason": self.status_reason, "confidencePercent": None,
            "intervalState": self.interval_state, "calibration": copy_value(self.calibration),
            "candidateEstimates": candidates,
            "exclusionReasons": list(self.exclusion_reasons), "provenance": provenance,
            "trigger": copy_value(self.trigger), "sourceOutlookId": self.source_outlook_id,
            "evidenceReused": self.evidence_reused, "retrospective": self.retrospective,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "OutlookResult":
        names = {"schemaVersion":"schema_version", "outlookId":"outlook_id", "recordKind":"record_kind", "outlookKind":"outlook_kind", "serviceDate":"service_date", "serviceTimezone":"service_timezone", "journeyId":"journey_id", "targetEvent":"target_event", "issuedAt":"issued_at", "evidenceAt":"evidence_at", "currentState":"current_state", "estimateMinutes":"estimate_minutes", "predictedArrivalAt":"predicted_arrival_at", "predictedArrivalLowAt":"predicted_arrival_low_at", "predictedArrivalHighAt":"predicted_arrival_high_at", "evidenceStatus":"evidence_status", "statusReason":"status_reason", "confidencePercent":"confidence_percent", "intervalState":"interval_state", "candidateEstimates":"candidate_estimates", "exclusionReasons":"exclusion_reasons", "sourceOutlookId":"source_outlook_id", "evidenceReused":"evidence_reused"}
        return cls(**{names.get(key, key): item for key, item in value.items()})


@dataclass(frozen=True)
class IssueDecision:
    should_issue: bool
    outlook_eligible: bool
    status_reason: Optional[str] = None
    primary_cause: Optional[str] = None
    causes: tuple[str, ...] = ()
    opportunity_key: Optional[str] = None
    evidence_reused: bool = False
    evidence_at: Optional[str] = None
    fix_at: Optional[str] = None
    interval_state: Optional[str] = None
    confidence_percent: None = None
    existing_outlook_id: Optional[str] = None

    def as_dict(self) -> dict[str, Any]:
        return {"shouldIssue": self.should_issue, "outlookEligible": self.outlook_eligible, "statusReason": self.status_reason, "primaryCause": self.primary_cause, "causes": list(self.causes), "opportunityKey": self.opportunity_key, "existingOutlookId": self.existing_outlook_id, "evidenceReused": self.evidence_reused, "evidenceAt": self.evidence_at, "fixAt": self.fix_at, "intervalState": self.interval_state, "confidencePercent": None}


class ForecastCheckpoint(TypedDict):
    """Existing private run-state wire format, owned by the issuance policy.

    ``previousOutlook`` is the coordinate-free subset of the canonical outlook
    payload needed for comparison; it never includes the full provenance.
    """

    lastIssuedAt: Optional[str]
    lastFixAt: Optional[str]
    issuedOpportunities: list[str]
    issuedOutlookIds: dict[str, Optional[str]]
    previousOutlook: Optional[dict[str, object]]
    journeyIdentity: list[Optional[str]]
    distanceInsideCounts: dict[str, int]
    timeInsideCounts: dict[str, int]
    distanceArmed: list[float]
    timeArmed: list[float]
    crossedDistance: list[float]
    crossedTime: list[float]
    revisionAnchor: list[Optional[str]]
    revisionDirection: Optional[int]
    revisionConfirmations: int
    lastRevisionAt: Optional[str]
    previousNow: Optional[str]
    crossedClock: list[float]
    lateStartEvaluated: bool


class ForecastIssuancePolicy:
    DISTANCE_THRESHOLDS_MILES = (2.0, 1.0, 0.5, 0.2)
    TIME_THRESHOLDS_MINUTES = (15.0, 10.0, 5.0, 2.0)
    CLOCK_THRESHOLDS_MINUTES = (30.0, 15.0)
    MAX_LATE_START_CAUSES = 4
    DISTANCE_REVISION_TOLERANCE = 0.10
    ETA_REVISION_MINUTES = 2.0
    INTERVAL_REVISION_MINUTES = 3.0

    def __init__(self, *, scheduled_interval_seconds: float = 60.0, previous_fix_at: Any = None) -> None:
        if not math.isfinite(scheduled_interval_seconds) or scheduled_interval_seconds < 0:
            raise ValueError("scheduled_interval_seconds must be finite and non-negative")
        self.scheduled_interval_seconds = float(scheduled_interval_seconds)
        self._last_issued_at: Optional[dt.datetime] = None
        self._last_fix_at = _timestamp(previous_fix_at)
        if previous_fix_at not in (None, "") and self._last_fix_at is None:
            raise ValueError("previous_fix_at must include a valid timezone")
        self._issued_opportunities: set[str] = set()
        self._issued_outlook_ids: dict[str, Optional[str]] = {}
        self._previous_outlook: Optional[OutlookResult] = None
        self._journey_identity: Optional[tuple[Optional[str], Optional[str], Optional[str]]] = None
        self._distance_inside_counts: dict[float, int] = {}
        self._time_inside_counts: dict[float, int] = {}
        self._distance_armed: set[float] = set()
        self._time_armed: set[float] = set()
        self._crossed_distance: set[float] = set()
        self._crossed_time: set[float] = set()
        self._crossed_clock: set[float] = set()
        self._late_start_evaluated = False
        self._revision_anchor: Optional[tuple[Optional[dt.datetime], Optional[dt.datetime], Optional[dt.datetime]]] = None
        self._revision_direction: Optional[int] = None
        self._revision_confirmations = 0
        self._last_revision_at: Optional[dt.datetime] = None
        self._previous_now: Optional[dt.datetime] = None

    def checkpoint(self) -> ForecastCheckpoint:
        """Return a detached, coordinate-free checkpoint for exact journey resume."""

        def iso(value: Optional[dt.datetime]) -> Optional[str]:
            return value.isoformat(timespec="seconds") if isinstance(value, dt.datetime) else None

        previous = self._previous_outlook
        # Policy restart needs only the typed fields used by ``_derive_causes``:
        # state/method transitions, target clock, distinct-fix identity, distance,
        # and arrival edges.  Keep this allowlist deliberately separate from the
        # full journal/output payload so raw coordinates and traffic provenance
        # never enter the coordinate-free active or archived run state.
        previous_restart: Optional[dict[str, object]] = None
        if isinstance(previous, OutlookResult):
            canonical = previous.to_dict()
            provenance = canonical.get("provenance")
            restart_provenance: dict[str, object] = {}
            if isinstance(provenance, dict):
                gps = provenance.get("gps")
                if isinstance(gps, dict):
                    restart_gps = {
                        key: gps.get(key)
                        for key in ("fixAt", "distanceMiles")
                        if gps.get(key) is not None
                    }
                    if restart_gps:
                        restart_provenance["gps"] = restart_gps
                route = provenance.get("route")
                if isinstance(route, dict) and route.get("distanceMiles") is not None:
                    restart_provenance["route"] = {
                        "distanceMiles": route.get("distanceMiles")
                    }
                for name in ("schedule", "baseline"):
                    nested = provenance.get(name)
                    if not isinstance(nested, dict):
                        continue
                    restart_clock = {
                        key: nested.get(key)
                        for key in ("targetClock", "targetClockMinutes")
                        if nested.get(key) is not None
                    }
                    if restart_clock:
                        restart_provenance[name] = restart_clock
            trigger = canonical.get("trigger")
            restart_trigger = {}
            if isinstance(trigger, dict):
                restart_trigger = {
                    key: trigger.get(key)
                    for key in ("targetClock", "targetClockMinutes")
                    if trigger.get(key) is not None
                }
            previous_restart = {
                key: canonical.get(key)
                for key in (
                    "schemaVersion", "outlookKind", "serviceDate", "serviceTimezone",
                    "direction", "journeyId", "targetEvent", "issuedAt", "evidenceAt",
                    "currentState", "estimateMinutes", "predictedArrivalAt",
                    "predictedArrivalLowAt", "predictedArrivalHighAt", "method",
                    "evidenceStatus", "statusReason", "intervalState",
                )
            }
            previous_restart["provenance"] = restart_provenance
            previous_restart["trigger"] = restart_trigger
        return {
            "lastIssuedAt": iso(self._last_issued_at),
            "lastFixAt": iso(self._last_fix_at),
            "issuedOpportunities": sorted(str(key) for key in self._issued_opportunities),
            "issuedOutlookIds": dict(self._issued_outlook_ids),
            "previousOutlook": previous_restart,
            "journeyIdentity": list(self._journey_identity or ()),
            "distanceInsideCounts": {str(key): value for key, value in self._distance_inside_counts.items()},
            "timeInsideCounts": {str(key): value for key, value in self._time_inside_counts.items()},
            "distanceArmed": sorted(self._distance_armed),
            "timeArmed": sorted(self._time_armed),
            "crossedDistance": sorted(self._crossed_distance),
            "crossedTime": sorted(self._crossed_time),
            "revisionAnchor": [iso(value) for value in self._revision_anchor or ()],
            "revisionDirection": self._revision_direction,
            "revisionConfirmations": int(self._revision_confirmations),
            "lastRevisionAt": iso(self._last_revision_at),
            "previousNow": iso(self._previous_now),
            "crossedClock": sorted(self._crossed_clock),
            "lateStartEvaluated": bool(self._late_start_evaluated),
        }

    def restore_checkpoint(self, state: object) -> None:
        """Restore a saved checkpoint after the caller verifies the journey scope."""

        if not isinstance(state, dict):
            return

        def parsed(value: object) -> Optional[dt.datetime]:
            return parse_server_time(value)

        self._last_issued_at = parsed(state.get("lastIssuedAt"))
        self._last_fix_at = parsed(state.get("lastFixAt"))
        self._issued_opportunities = {str(value) for value in state.get("issuedOpportunities", [])}
        self._issued_outlook_ids = {str(key): value for key, value in (state.get("issuedOutlookIds") or {}).items()}
        previous = state.get("previousOutlook")
        if isinstance(previous, dict):
            try:
                self._previous_outlook = OutlookResult.from_dict(previous)
            except (TypeError, ValueError):
                self._previous_outlook = None
        else:
            self._previous_outlook = None
        identity = state.get("journeyIdentity")
        self._journey_identity = (identity[0], identity[1], identity[2]) if isinstance(identity, list) and len(identity) == 3 else None

        def numeric_map(value: object) -> dict[float, int]:
            if not isinstance(value, dict):
                return {}
            result: dict[float, int] = {}
            for key, item in value.items():
                try:
                    number, count = float(key), int(item)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(number) and count >= 0:
                    result[number] = count
            return result

        self._distance_inside_counts = numeric_map(state.get("distanceInsideCounts"))
        self._time_inside_counts = numeric_map(state.get("timeInsideCounts"))

        def numeric_set(value: object) -> set[float]:
            return {float(item) for item in value} if isinstance(value, list) else set()

        self._distance_armed = numeric_set(state.get("distanceArmed"))
        self._time_armed = numeric_set(state.get("timeArmed"))
        self._crossed_distance = numeric_set(state.get("crossedDistance"))
        self._crossed_time = numeric_set(state.get("crossedTime"))
        anchor = state.get("revisionAnchor")
        self._revision_anchor = None
        if isinstance(anchor, list) and len(anchor) == 3:
            edges = (parsed(anchor[0]), parsed(anchor[1]), parsed(anchor[2]))
            # Point-only and bounds-only forecasts legitimately omit edges.
            # Reject malformed non-null timestamps rather than treating them
            # as absent, and do not create an anchor with no usable edge.
            if any(edge is not None for edge in edges) and all(
                raw is None or edge is not None for raw, edge in zip(anchor, edges)
            ):
                self._revision_anchor = edges
        self._revision_direction = state.get("revisionDirection") if state.get("revisionDirection") in {-1, 1, None} else None
        try:
            self._revision_confirmations = max(0, int(state.get("revisionConfirmations", 0)))
        except (TypeError, ValueError):
            self._revision_confirmations = 0
        self._last_revision_at = parsed(state.get("lastRevisionAt"))
        self._previous_now = parsed(state.get("previousNow"))
        self._crossed_clock = numeric_set(state.get("crossedClock"))
        self._late_start_evaluated = bool(state.get("lateStartEvaluated", False))


    @staticmethod
    def _fix_at(outlook: OutlookResult) -> Optional[dt.datetime]:
        gps = outlook.provenance.get("gps") if isinstance(outlook.provenance, Mapping) else None
        return _timestamp(gps.get("fixAt")) if isinstance(gps, Mapping) else None

    @staticmethod
    def _distance_miles(outlook: OutlookResult) -> Optional[float]:
        provenance = outlook.provenance if isinstance(outlook.provenance, Mapping) else {}
        for container in (provenance.get("gps"), provenance.get("route"), provenance):
            if isinstance(container, Mapping):
                value = _number(container.get("distanceMiles"))
                if value is not None and value >= 0:
                    return value
        return None

    @staticmethod
    def _remaining_minutes(outlook: OutlookResult) -> Optional[float]:
        if outlook.estimate_minutes is not None:
            return _number(outlook.estimate_minutes)
        if outlook.predicted_arrival_high_at is not None and outlook.issued_at is not None:
            return (outlook.predicted_arrival_high_at - outlook.issued_at).total_seconds() / 60.0
        return None

    @staticmethod
    def _arrival_edges(outlook: OutlookResult) -> tuple[Optional[dt.datetime], Optional[dt.datetime], Optional[dt.datetime]]:
        return (outlook.predicted_arrival_at, outlook.predicted_arrival_low_at, outlook.predicted_arrival_high_at)

    @staticmethod
    def _target_clock(outlook: OutlookResult) -> Optional[float]:
        values: list[object] = []
        if isinstance(outlook.trigger, Mapping):
            values.extend((outlook.trigger.get("targetClock"), outlook.trigger.get("targetClockMinutes")))
        if isinstance(outlook.provenance, Mapping):
            for name in ("schedule", "baseline"):
                nested = outlook.provenance.get(name)
                if isinstance(nested, Mapping):
                    values.extend((nested.get("targetClock"), nested.get("targetClockMinutes")))
        for value in values:
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= float(value) < 1440:
                return float(value)
            text = str(value or "").strip()
            if not text:
                continue
            try:
                hour, minute = (int(part) for part in text.split(":", 1))
            except (TypeError, ValueError):
                continue
            if 0 <= hour < 24 and 0 <= minute < 60:
                return float(hour * 60 + minute)
        return None

    @classmethod
    def _service_clock_remaining(cls, outlook: OutlookResult, now: dt.datetime) -> Optional[float]:
        target = cls._target_clock(outlook)
        if target is None:
            return None
        try:
            zone = ZoneInfo(outlook.service_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return None
        local = now.astimezone(zone)
        current = local.hour * 60 + local.minute + local.second / 60.0
        return (target - current + 720.0) % 1440.0 - 720.0

    def _reset_journey_state(self, identity: tuple[Optional[str], Optional[str], Optional[str]]) -> None:
        if self._journey_identity == identity:
            return
        self._journey_identity = identity
        self._distance_inside_counts.clear()
        self._time_inside_counts.clear()
        self._distance_armed.clear()
        self._time_armed.clear()
        self._crossed_distance.clear()
        self._crossed_time.clear()
        self._crossed_clock.clear()
        self._late_start_evaluated = False
        self._previous_outlook = None
        self._revision_anchor = None
        self._revision_direction = None
        self._revision_confirmations = 0
        self._last_revision_at = None
        self._previous_now = None

    def invalidate_prediction_state(self) -> None:
        """Drop untrusted comparison state while retaining journey issuance.

        A quarantine can interrupt a journey between two telemetry samples.
        The previous outlook, threshold hysteresis counters, and revision
        anchor therefore cannot be used to compare the first trusted sample
        after recovery.  Issued opportunity/slot identities and crossed
        once-per-journey markers are durable policy state and deliberately stay
        intact, so recovery cannot backfill or refire an event.
        """

        self._previous_outlook = None
        self._previous_now = None
        self._distance_inside_counts.clear()
        self._time_inside_counts.clear()
        self._distance_armed.clear()
        self._time_armed.clear()
        self._revision_anchor = None
        self._revision_direction = None
        self._revision_confirmations = 0
        self._last_revision_at = None

    def bind_persisted_outlook_id(self, opportunity_key: Any, outlook_id: Any) -> None:
        """Attach the journal ID to an opportunity accepted by this policy."""

        key = str(opportunity_key or "").strip()
        persisted_id = str(outlook_id or "").strip()
        if not key or key not in self._issued_opportunities:
            raise ValueError("opportunity_key must identify an accepted opportunity")
        if not persisted_id:
            raise ValueError("outlook_id must be non-empty")
        self._issued_outlook_ids[key] = persisted_id

    def issuance_state(self) -> dict[str, Any]:
        """Return the durable idempotency portion of policy state."""

        return {
            "issuedOpportunities": sorted(self._issued_opportunities),
            "issuedOutlookIds": dict(self._issued_outlook_ids),
        }

    def restore_issuance_state(self, state: Any) -> None:
        """Restore durable idempotency state without comparison state."""

        if not isinstance(state, Mapping):
            return
        values = state.get("issuedOpportunities")
        if isinstance(values, (list, tuple, set)):
            self._issued_opportunities = {str(value) for value in values if str(value)}
        ids = state.get("issuedOutlookIds")
        if isinstance(ids, Mapping):
            self._issued_outlook_ids = {str(key): value for key, value in ids.items()}

    def _derive_late_start_causes(
        self, outlook: OutlookResult, now: dt.datetime
    ) -> tuple[str, ...]:
        """Record bounded threshold catch-up on the first applicable outlook."""

        fresh = outlook.evidence_status in {"current", "limited"} and outlook.current_state == "current"
        if self._late_start_evaluated or not fresh:
            return ()

        distance = self._distance_miles(outlook)
        remaining = self._remaining_minutes(outlook)
        clock_remaining = self._service_clock_remaining(outlook, now)
        if distance is None and remaining is None and clock_remaining is None:
            return ()
        self._late_start_evaluated = True

        causes: list[str] = []
        if distance is not None and distance >= 0:
            for threshold in self.DISTANCE_THRESHOLDS_MILES:
                if distance <= threshold:
                    self._crossed_distance.add(threshold)
                    causes.append(f"distance_already_inside_{threshold:g}miles")
        if remaining is not None and 0 <= remaining:
            for threshold in self.TIME_THRESHOLDS_MINUTES:
                if remaining <= threshold:
                    self._crossed_time.add(threshold)
                    causes.append(f"eta_already_inside_{threshold:g}m")
        if clock_remaining is not None and 0 <= clock_remaining:
            for threshold in self.CLOCK_THRESHOLDS_MINUTES:
                if clock_remaining <= threshold:
                    self._crossed_clock.add(threshold)
                    causes.append(f"clock_already_inside_{threshold:g}m")
        return tuple(causes[: self.MAX_LATE_START_CAUSES])

    def _derive_causes(self, outlook: OutlookResult, now: dt.datetime) -> tuple[str, ...]:
        identity = (outlook.journey_id, outlook.target_event, outlook.service_date)
        self._reset_journey_state(identity)
        previous = self._previous_outlook
        if previous is None:
            causes = list(self._derive_late_start_causes(outlook, now))
            self._previous_outlook = outlook
            self._previous_now = now
            return tuple(causes)
        causes = list(self._derive_late_start_causes(outlook, now))
        current_fix = self._fix_at(outlook)
        previous_fix = self._fix_at(previous)
        distinct_fix = current_fix is not None and (previous_fix is None or current_fix > previous_fix)
        fresh = outlook.evidence_status in {"current", "limited"} and outlook.current_state == "current"
        previous_fresh = previous.evidence_status in {"current", "limited"} and previous.current_state == "current"

        if (outlook.outlook_kind, outlook.status_reason, outlook.current_state) != (
            previous.outlook_kind, previous.status_reason, previous.current_state
        ):
            causes.append("state_transition")
        if outlook.method != previous.method:
            causes.append("method_transition")

        if fresh and previous_fresh and self._previous_now is not None:
            clock_remaining = self._service_clock_remaining(outlook, now)
            previous_clock_remaining = self._service_clock_remaining(previous, self._previous_now)
            clock_gap = (now - self._previous_now).total_seconds()
            if (
                clock_remaining is not None
                and previous_clock_remaining is not None
                and 0 <= clock_gap <= 90
            ):
                for threshold in self.CLOCK_THRESHOLDS_MINUTES:
                    if threshold in self._crossed_clock:
                        continue
                    if previous_clock_remaining > threshold >= clock_remaining:
                        self._crossed_clock.add(threshold)
                        causes.append(f"clock_crossing_{threshold:g}m")

        distance = self._distance_miles(outlook)
        previous_distance = self._distance_miles(previous)
        if fresh and distinct_fix and distance is not None:
            for threshold in self.DISTANCE_THRESHOLDS_MILES:
                if threshold in self._crossed_distance:
                    continue
                margin = max(self.DISTANCE_REVISION_TOLERANCE, threshold * 0.10)
                if previous_distance is not None and previous_distance > threshold + margin:
                    self._distance_armed.add(threshold)
                if threshold in self._distance_armed:
                    if distance <= threshold:
                        self._distance_inside_counts[threshold] = self._distance_inside_counts.get(threshold, 0) + 1
                    else:
                        self._distance_inside_counts[threshold] = 0
                    if self._distance_inside_counts.get(threshold, 0) >= 2:
                        self._crossed_distance.add(threshold)
                        causes.append(f"distance_crossing_{threshold:g}miles")

        remaining = self._remaining_minutes(outlook)
        previous_remaining = self._remaining_minutes(previous)
        if fresh and distinct_fix and remaining is not None:
            for threshold in self.TIME_THRESHOLDS_MINUTES:
                if threshold in self._crossed_time:
                    continue
                if previous_remaining is not None and previous_remaining > threshold + 2.0:
                    self._time_armed.add(threshold)
                if threshold in self._time_armed:
                    if remaining <= threshold:
                        self._time_inside_counts[threshold] = self._time_inside_counts.get(threshold, 0) + 1
                    else:
                        self._time_inside_counts[threshold] = 0
                    if self._time_inside_counts.get(threshold, 0) >= 2:
                        self._crossed_time.add(threshold)
                        causes.append(f"eta_crossing_{threshold:g}m")

        current_edges = self._arrival_edges(outlook)
        if self._revision_anchor is None and any(edge is not None for edge in current_edges):
            self._revision_anchor = current_edges
        elif fresh and distinct_fix and self._revision_anchor is not None:
            anchor = self._revision_anchor
            changes = []
            for old, new in zip(anchor, current_edges):
                if old is not None and new is not None:
                    changes.append((new - old).total_seconds() / 60.0)
            point_change = next((value for value in changes if abs(value) >= self.ETA_REVISION_MINUTES), None)
            interval_change = max((abs(value) for value in changes[1:]), default=0.0)
            change = point_change if point_change is not None else (changes[1] if interval_change >= self.INTERVAL_REVISION_MINUTES and len(changes) > 1 else None)
            if change is not None:
                direction = 1 if change > 0 else -1
                self._revision_confirmations = self._revision_confirmations + 1 if direction == self._revision_direction else 1
                self._revision_direction = direction
                if self._revision_confirmations >= 2 and (
                    self._last_revision_at is None or (now - self._last_revision_at).total_seconds() >= 60
                ):
                    causes.append("eta_revision")
                    self._revision_anchor = current_edges
                    self._last_revision_at = now
                    self._revision_confirmations = 0

        self._previous_outlook = outlook
        self._previous_now = now
        return tuple(causes)

    @staticmethod
    def _event_opportunity_key(
        *, journey_id: Optional[str], target_event: str, fix_at: dt.datetime,
        causes: Iterable[str], provider_evidence_id: Optional[str] = None,
    ) -> str:
        event_causes = sorted({str(cause) for cause in causes if str(cause)})
        anchor = (
            f"evidence:{provider_evidence_id}"
            if provider_evidence_id and "traffic_evidence_transition" in event_causes
            else fix_at.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
        )
        return f"event:{journey_id}:{target_event}:{anchor}:{','.join(event_causes)}"

    def decide_observation(
        self,
        outlook: OutlookResult,
        now: dt.datetime,
        *,
        watch: bool,
        previous_observation: bool,
        provider_evidence_id: Optional[str] = None,
        previous_provider_evidence_id: Optional[str] = None,
        alert_causes: Iterable[str] = (),
        distance_miles: Any = None,
        target_clock: Any = None,
    ) -> tuple[OutlookResult, IssueDecision]:
        """Choose an opportunity and decide it for one collected observation.

        The comparison copy carries private distance and target-clock inputs;
        the returned outlook retains its original public provenance.
        """
        if not isinstance(outlook, OutlookResult):
            raise TypeError("outlook must be OutlookResult")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must include a timezone")

        journey_id = outlook.journey_id
        target_event = outlook.target_event
        trigger_causes = []
        if not watch:
            trigger_causes.append("on_demand")
        elif not previous_observation:
            trigger_causes.append("state_transition")
        else:
            trigger_causes.append("scheduled")

        provider_already_issued = False
        if provider_evidence_id:
            provider_prefix = (
                f"event:{journey_id}:geofence:evidence:{provider_evidence_id}:"
            )
            provider_already_issued = any(
                key.startswith(provider_prefix)
                for key in self.issuance_state()["issuedOpportunities"]
            )
        if (
            provider_evidence_id
            and provider_evidence_id != previous_provider_evidence_id
            and not provider_already_issued
        ):
            trigger_causes.append("traffic_evidence_transition")
        trigger_causes.extend(str(cause) for cause in alert_causes if str(cause))
        trigger_causes = [cause for cause in trigger_causes if cause]

        fix = self._fix_at(outlook) or now
        if watch:
            event_causes = sorted({
                cause for cause in trigger_causes
                if cause not in {"scheduled", "state_transition"}
            })
            if event_causes:
                opportunity_key = self._event_opportunity_key(
                    journey_id=journey_id, target_event=target_event, fix_at=fix,
                    causes=event_causes,
                    provider_evidence_id=provider_evidence_id,
                )
            else:
                minute = int(now.astimezone(dt.timezone.utc).timestamp() // 60)
                opportunity_key = f"sched:{journey_id}:{target_event}:{minute}"
        else:
            opportunity_key = f"demand:{journey_id}:{uuid.uuid4()}"

        # Preserve the existing preview/restore sequence. Checkpoint restoration
        # normalizes timestamps and can affect causes in the final decision.
        comparison = self._with_observation_metrics(outlook, distance_miles, target_clock)
        preview_state = self.checkpoint()
        derived_causes = list(self._derive_causes(comparison, now))
        self.restore_checkpoint(preview_state)
        trigger_causes = list(dict.fromkeys(trigger_causes + derived_causes))
        event_causes = sorted({
            cause for cause in trigger_causes
            if cause not in {"scheduled", "state_transition"}
        })
        if watch and event_causes:
            opportunity_key = self._event_opportunity_key(
                journey_id=journey_id, target_event=target_event, fix_at=fix,
                causes=event_causes,
                provider_evidence_id=provider_evidence_id,
            )

        final_outlook = replace(outlook, trigger={
            "primary": trigger_causes[0] if trigger_causes else "scheduled",
            "causes": trigger_causes,
            "opportunityKey": opportunity_key,
        })
        comparison = self._with_observation_metrics(final_outlook, distance_miles, target_clock)
        decision = self.decide(comparison, trigger_causes, now)
        return final_outlook, decision

    @staticmethod
    def _with_observation_metrics(
        outlook: OutlookResult, distance_miles: Any, target_clock: Any
    ) -> OutlookResult:
        provenance = dict(outlook.provenance)
        gps = dict(provenance.get("gps") or {})
        distance = _number(distance_miles)
        if distance is not None and distance >= 0:
            gps["distanceMiles"] = distance
        provenance["gps"] = gps
        baseline = dict(provenance.get("baseline") or {})
        if target_clock not in (None, ""):
            baseline["targetClock"] = target_clock
        provenance["baseline"] = baseline
        return replace(outlook, provenance=provenance)

    def decide_inherited_opportunity(
        self,
        outlook: OutlookResult,
        causes: Iterable[str],
        now: dt.datetime,
    ) -> tuple[OutlookResult, IssueDecision]:
        """Add this target's derived causes to an inherited opportunity.

        Curb opportunities inherit their geofence key, while their separate
        policy still derives and checkpoints target-specific comparison state.
        """
        if not isinstance(outlook, OutlookResult):
            raise TypeError("outlook must be OutlookResult")
        preview_state = self.checkpoint()
        derived_causes = list(self._derive_causes(outlook, now))
        self.restore_checkpoint(preview_state)
        cause_values = list(dict.fromkeys(
            [str(value) for value in causes if str(value)] + derived_causes
        ))
        inherited_key = (
            outlook.trigger.get("opportunityKey")
            if isinstance(outlook.trigger, Mapping) else None
        )
        prepared = replace(outlook, trigger={
            "primary": cause_values[0] if cause_values else "scheduled",
            "causes": cause_values,
            "opportunityKey": inherited_key,
        })
        return prepared, self.decide(prepared, cause_values, now)

    def decide(self, outlook: OutlookResult, causes: Iterable[str], now: dt.datetime) -> IssueDecision:
        if not isinstance(outlook, OutlookResult):
            raise TypeError("outlook must be OutlookResult")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must include a timezone")
        explicit_causes = [str(item) for item in causes if str(item)]
        derived_causes = list(self._derive_causes(outlook, now))
        cause_values = list(dict.fromkeys(explicit_causes + derived_causes))
        evidence = outlook.evidence_at
        gps = outlook.provenance.get("gps") if isinstance(outlook.provenance, Mapping) else None
        fix = _timestamp(gps.get("fixAt")) if isinstance(gps, Mapping) else None
        current = now.astimezone(dt.timezone.utc)
        eligible = outlook.current_state != "expired"
        reason = None if eligible else "outlook_expired"
        interval_state = outlook.interval_state
        if not eligible:
            return IssueDecision(False, False, reason, causes=tuple(cause_values), evidence_at=OutlookResult._iso(evidence), fix_at=OutlookResult._iso(fix))

        def cause_rank(cause: str) -> int:
            if cause == "on_demand":
                return 0
            if cause == "state_transition" or cause.startswith("state_"):
                return 1
            if cause == "method_transition" or cause.startswith("method_"):
                return 1
            if cause in {"distance_threshold", "time_threshold", "eta_revision"}:
                return 2
            if cause.startswith((
                "distance_crossing_", "eta_crossing_", "clock_crossing_",
                "schedule_crossing_", "distance_already_inside_",
                "eta_already_inside_", "clock_already_inside_",
            )):
                return 2
            if "revision" in cause:
                return 2
            if cause == "route_event" or cause.startswith("route_"):
                return 3
            if cause == "scheduled":
                return 4
            return 5

        primary = min(cause_values, key=lambda cause: (cause_rank(cause), cause)) if cause_values else None
        if primary is None:
            return IssueDecision(False, True, "no_issue_cause", causes=tuple(cause_values), evidence_at=OutlookResult._iso(evidence), fix_at=OutlookResult._iso(fix), interval_state=interval_state)
        opportunity_key = outlook.trigger.get("opportunityKey") if isinstance(outlook.trigger, Mapping) else None
        if not opportunity_key:
            return IssueDecision(False, True, "missing_opportunity_key", primary_cause=primary, causes=tuple(cause_values), evidence_at=OutlookResult._iso(evidence), fix_at=OutlookResult._iso(fix), interval_state=interval_state)
        reused = fix is not None and self._last_fix_at is not None and fix <= self._last_fix_at
        # Idempotency is checked before the ordinary cadence gate so a
        # same-slot restart is explicitly a duplicate rather than a cadence
        # or integrity failure, even when it carries a newer fix.
        if opportunity_key and str(opportunity_key) in self._issued_opportunities:
            key = str(opportunity_key)
            return IssueDecision(False, True, "duplicate_opportunity", primary_cause=primary, causes=tuple(cause_values), opportunity_key=key, evidence_reused=reused, evidence_at=OutlookResult._iso(evidence), fix_at=OutlookResult._iso(fix), interval_state=interval_state, existing_outlook_id=self._issued_outlook_ids.get(key) or outlook.outlook_id)
        self._last_issued_at = current
        if fix is not None:
            self._last_fix_at = max(self._last_fix_at, fix) if self._last_fix_at is not None else fix
        key = str(opportunity_key)
        self._issued_opportunities.add(key)
        self._issued_outlook_ids[key] = outlook.outlook_id
        return IssueDecision(True, True, primary_cause=primary, causes=tuple(cause_values), opportunity_key=key, evidence_reused=reused, evidence_at=OutlookResult._iso(evidence), fix_at=OutlookResult._iso(fix), interval_state=interval_state)
