"""Private append-only journal for outlooks, telemetry, outcomes, and lifecycle.

The outward outlook contract is the one defined by :class:`OutlookResult`.
SQLite keeps the established scalar columns for queryability and stores the
bounded diagnostic/provenance objects as validated JSON.  Older databases are
read through a small nullable-column migration; old rows retain unknown
provenance and are never rewritten.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sqlite3
import stat
import statistics
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from stoptime.household import household
from stoptime.adjudication import JourneyAdjudicationLedger
from stoptime.forecasting import IssueDecision, OutlookResult, future_traffic_max_age_seconds


CANONICAL_DIRECTIONS = {"toSchool", "fromSchool"}
_LEGACY_DIRECTION_MAP = {"morning": "toSchool", "afternoon": "fromSchool"}
_TARGET_EVENTS = {"curb", "geofence", "departure", "handoff"}
_OUTLOOK_KINDS = {
    "point_forecast",
    "bounds_only",
    "declared_schedule",
    "overdue_arrival_unknown",
    "observed_arrival",
    "no_service",
    "insufficient_evidence",
}
_METHODS = {
    "google_traffic",
    "origin_google_traffic",
    "traffic_plus_stop_dwell",
    "traffic_adjusted_route",
    "movement_adjusted_route",
    "historical_route",
    "cold_start_movement",
    "historical_arrival_baseline",
    "declared_schedule",
    "observed_arrival",
    "route_traffic_current",
    "route_history_current",
    "route_traffic_conditional",
    "remaining_journey_historical",
    "none",
}
_EVIDENCE_STATUS = {"current", "limited", "degraded", "not_applicable", "conditional", "expired"}
_CURRENT_STATES = {"current", "expired"}
_RECORD_KINDS = {"forecast", "telemetry"}

_OUTLOOK_KEYS = {
    "schemaVersion", "outlookId", "recordKind", "outlookKind", "serviceDate",
    "serviceTimezone", "direction", "journeyId", "targetEvent", "issuedAt",
    "evidenceAt", "currentState", "estimateMinutes", "predictedArrivalAt",
    "predictedArrivalLowAt", "predictedArrivalHighAt", "method", "evidenceStatus",
    "statusReason", "confidencePercent", "intervalState", "calibration",
    "candidateEstimates", "exclusionReasons", "provenance", "trigger",
    "sourceOutlookId", "evidenceReused", "retrospective",
}
_REQUIRED_OUTLOOK_KEYS = {
    "schemaVersion", "recordKind", "outlookKind", "serviceDate", "serviceTimezone",
    "direction", "journeyId", "targetEvent", "issuedAt", "evidenceAt", "currentState",
    "estimateMinutes", "predictedArrivalAt", "predictedArrivalLowAt",
    "predictedArrivalHighAt", "method", "evidenceStatus", "statusReason",
    "confidencePercent", "intervalState", "calibration", "candidateEstimates",
    "exclusionReasons", "provenance", "trigger", "sourceOutlookId", "evidenceReused",
    "retrospective",
}
_TELEMETRY_KEYS = {
    "schemaVersion", "recordKind", "serviceDate", "serviceTimezone", "direction",
    "journeyId", "targetEvent", "observedAt", "receivedAt", "fixAt", "telemetryState",
    "collectionPhase", "geofenceDepartureObserved", "arrivalConfirmed", "predictionState",
    "predictionBlockedReason", "identityEvidenceState",
    "busLatitude", "busLongitude", "provenance", "routeEvidenceState", "quarantined",
    "assignmentChanged", "targetChanged", "invalidTelemetry", "incompatibleRoute",
}
_CANDIDATE_KEYS = {
    "name", "disposition", "kind", "estimateMinutes", "arrivalAt", "lowAt", "highAt",
    "reasonCodes", "provenanceRef",
}
_CANDIDATE_KINDS = _OUTLOOK_KINDS - {"no_service", "observed_arrival", "overdue_arrival_unknown", "insufficient_evidence"}
_PROVENANCE_KEYS = {
    "serviceTimezone", "evidenceAt", "evidenceStatus", "calibration", "retrospective",
    "exclusionReasons", "coordinatesRedacted", "gps", "traffic", "history", "baseline",
    "route", "identity", "target", "lifecycle", "remainingJourney",
}
_CALIBRATION_KEYS = {
    "state", "version", "nominalCoveragePercent", "cohort", "policyVersion",
    "bundleVersion", "scope", "cutoffs", "finalLegOffsetApplied", "intervalApplied",
}
_CALIBRATION_SCOPE_KEYS = {"direction", "targetEvent", "targetIdentity"}
_CALIBRATION_CUTOFF_KEYS = {"training", "feature"}
_TARGET_KEYS = {"identityHash"}
_GPS_KEYS = {"state", "observedAt", "fixAt", "ageSeconds"}
_TRAFFIC_KEYS = {
    # ``state`` is the provider collection state (fresh, disabled, degraded,
    # etc.).  ``disposition`` records whether that evidence actually drove the
    # outlook; these are deliberately separate facts.
    "state", "collectionState", "disposition", "reasonCodes", "provider", "method",
    "requestDepartureAt", "requestedAt", "fetchedAt", "sourceFixAt", "sourceLatitude",
    "sourceLongitude", "destinationIdentity", "durationSeconds", "staticDurationSeconds", "roadMiles",
    "ageSeconds", "influenceWeight", "coordinatesRedacted", "budget", "refresh", "attempts",
    "maxRequests", "remainingRequests", "lastAttemptAt", "nextAllowedAt",
    "consecutiveFailures", "coverageGapExpected", "requestShape", "sourceKind",
    "stageAtSource", "representedLegs", "projectedLegs", "unsupportedLegs",
    "expectedDepartureAt", "departureBucket", "originArrivalAt", "coverageState",
    "departureHorizonSeconds", "refreshLatencySeconds",
    "phase", "nextRequestAt", "trafficAgeSeconds",
    "departureHypothesisAt", "providerDepartureAt", "downstreamTrafficApproximation",
    "sourceWaitSeconds", "sourceWaitEvidence",
}
_TRAFFIC_DISPOSITIONS = {"used", "excluded", "unavailable"}
_TRAFFIC_BUDGET_KEYS = {
    "attempts", "maxAttempts", "consecutiveFailures", "lastAttemptAt",
    "nextAllowedAt", "remaining", "exhausted",
}
_TRAFFIC_REFRESH_KEYS = {"intervalSeconds", "maxAgeSeconds", "dueAt", "lastAt", "nextAt"}
_HISTORY_KEYS = {"cutoffDate", "comparableJourneys", "routeVariantState", "residualJourneys", "weekdayJourneys", "weekdayUsed"}
_BASELINE_KEYS = {"applicability", "vehicleEvidenceUsed"}
_ROUTE_KEYS = {"state", "incompatible", "variant"}
_IDENTITY_KEYS = {"state", "assignment", "target"}
_LIFECYCLE_KEYS = {"quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry"}
_REMAINING_JOURNEY_KEYS = {
    "compositionVersion", "sampleJourneys", "conditionalDwellJourneys", "legJourneys",
    "anchorAt", "selectedRemainingSeconds", "aggregationRule", "departureBasis",
    "includedComponents", "unsupportedComponents", "coveredLegs", "uncoveredLegs",
    "trafficCoverage", "correlation", "uncertaintyState",
    "medianPathRatio", "medianDwellMinutes", "googleDrivingMinutes",
    "censoredGapJourneys", "medianCensoredGapMinutes", "maxCensoredGapMinutes",
    "trafficBaselineJourneys", "medianTrafficBaselineMinutes", "trafficDeltaMinutes",
    "trafficBaselineSpreadMinutes",
    "originPrefixJourneys", "originPrefixWaitAbsorbedJourneys", "originTrafficArrivalAt",
    "legDiagnostics", "geofenceMapping",
    "validUntil", "routePlanSource", "departureAssumedAt", "departureEvidence", "precedingStopWait", "roadTrafficUsed", "coverageState", "status",
}
_TRAFFIC_COVERAGE_KEYS = {"state", "percent", "coveredLegs", "uncoveredLegs"}
_EVENT_TYPES = {
    "collector_failure", "journal_failure", "telemetry_gap", "arrival_unconfirmed",
    "schema_rejected", "collection_started", "collection_ended",
}
_REASON_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_MAX_JSON_BYTES = 32_768
_MAX_CANDIDATES = 64
_MAX_REASON_CODES = 32
_MAX_CAUSES = 32
_MAX_METADATA_KEYS = 32
_MAX_PROVENANCE_ARRAY = 64
_MAX_PROVENANCE_TEXT = 128


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _number(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _timestamp(value: Any) -> Optional[str]:
    """Normalize an aware instant to UTC, rejecting naive timestamps."""

    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"invalid timestamp: {value}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _parse_timestamp(value: Any) -> Optional[dt.datetime]:
    normalized = _timestamp(value)
    return dt.datetime.fromisoformat(normalized) if normalized else None


def _validated_timestamp(value: Any) -> dt.datetime:
    """Parse a timestamp already validated or read from a validated record."""
    return cast(dt.datetime, _parse_timestamp(value))


def _direction(value: Any, *, allow_legacy: bool = False) -> Optional[str]:
    text = _text(value)
    if text in CANONICAL_DIRECTIONS:
        return text
    if allow_legacy:
        return _LEGACY_DIRECTION_MAP.get(text or "")
    return None


def _service_date(value: Any) -> Optional[str]:
    value = _text(value)
    if value is None:
        return None
    try:
        return dt.date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ValueError("serviceDate must be an ISO calendar date") from exc


def _json_bytes(value: Any) -> bytes:
    try:
        data = json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
    except (TypeError, ValueError) as exc:
        raise ValueError("JSON value must be finite and serializable") from exc
    if len(data) > _MAX_JSON_BYTES:
        raise ValueError("JSON value exceeds bounded journal size")
    return data


def _bounded_reason(value: Any, name: str = "reason") -> str:
    text = _text(value)
    if text is None or not _REASON_RE.fullmatch(text):
        raise ValueError(f"{name} must be a bounded stable code")
    return text


def _bounded_transition_key(value: Any) -> str:
    text = _text(value)
    if text is None or len(text) > 256 or any(ord(char) < 0x20 for char in text):
        raise ValueError("transition_key must be a bounded opaque identifier")
    return text


def _transition_key(journey_id: str, service_date: str, direction: str, target_event: str) -> str:
    """Stable, opaque event identity used for automatic transition idempotency."""

    import hashlib

    payload = json.dumps(
        [journey_id, service_date, direction, target_event],
        ensure_ascii=True, separators=(",", ":"),
    ).encode("utf-8")
    return "transition-" + hashlib.sha256(payload).hexdigest()


def _validate_iso_or_none(value: Any, name: str) -> Optional[str]:
    if value is None:
        return None
    return _timestamp(value)


def _validate_calibration(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not set(value) <= _CALIBRATION_KEYS:
        raise ValueError("calibration contains unknown fields")
    result = {key: value.get(key) for key in _CALIBRATION_KEYS}
    state = _text(result.get("state"))
    if state is None or not _REASON_RE.fullmatch(state):
        raise ValueError("calibration state is required")
    result["state"] = state
    for key in ("version", "policyVersion", "bundleVersion"):
        if result[key] is not None:
            text = _text(result[key])
            if text is None or len(text) > 128 or any(ord(char) < 0x20 or char.isspace() for char in text):
                raise ValueError(f"calibration {key} is invalid")
            if re.search(r"[-+]?\d{1,3}\.\d+\s*,\s*[-+]?\d{1,3}\.\d+", text):
                raise ValueError(f"calibration {key} cannot contain coordinates")
            if key == "bundleVersion" and not re.fullmatch(r"bundle-[0-9a-fA-F]{64}", text):
                raise ValueError("calibration bundleVersion is invalid")
            result[key] = text
    if result["nominalCoveragePercent"] is not None:
        coverage = _number(result["nominalCoveragePercent"])
        if coverage is None or not 0 <= coverage <= 100:
            raise ValueError("nominal coverage is invalid")
        if state != "released":
            raise ValueError("nominal coverage must remain null until calibration is released")
        result["nominalCoveragePercent"] = coverage
    if result["cohort"] is not None:
        result["cohort"] = _bounded_text_value(result["cohort"], "calibration cohort")
    if result["scope"] is not None:
        scope = result["scope"]
        if not isinstance(scope, Mapping) or set(scope) != _CALIBRATION_SCOPE_KEYS:
            raise ValueError("calibration scope is invalid")
        scope_result = {}
        direction = _direction(scope.get("direction"))
        if direction is None:
            raise ValueError("calibration scope direction is invalid")
        scope_result["direction"] = direction
        event = _text(scope.get("targetEvent"))
        if event not in _TARGET_EVENTS:
            raise ValueError("calibration scope targetEvent is invalid")
        scope_result["targetEvent"] = event
        identity = _bounded_text_value(scope.get("targetIdentity"), "calibration scope targetIdentity")
        if not re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", identity):
            raise ValueError("calibration scope targetIdentity must be a bounded SHA-256 hash")
        scope_result["targetIdentity"] = identity
        result["scope"] = scope_result
    if result["cutoffs"] is not None:
        cutoffs = result["cutoffs"]
        if not isinstance(cutoffs, Mapping) or set(cutoffs) != _CALIBRATION_CUTOFF_KEYS:
            raise ValueError("calibration cutoffs are invalid")
        result["cutoffs"] = {
            "training": _service_date(cutoffs.get("training")) if cutoffs.get("training") is not None else None,
            "feature": _timestamp(cutoffs.get("feature")) if cutoffs.get("feature") is not None else None,
        }
    for key in ("finalLegOffsetApplied", "intervalApplied"):
        if result[key] is not None and not isinstance(result[key], bool):
            raise ValueError(f"calibration {key} must be boolean")
    if state == "released":
        required = ("policyVersion", "bundleVersion", "scope", "cutoffs", "finalLegOffsetApplied", "intervalApplied")
        if any(result[key] is None for key in required):
            raise ValueError("released calibration requires runtime provenance")
    return result


def _validate_candidate(item: Any) -> dict[str, Any]:
    if not isinstance(item, Mapping) or not set(item) <= _CANDIDATE_KEYS:
        raise ValueError("candidate contains unknown fields")
    result = {key: item.get(key) for key in _CANDIDATE_KEYS}
    name = _text(result["name"])
    if name is None or len(name) > 64 or any(ord(char) < 0x20 or char.isspace() for char in name):
        raise ValueError("candidate name is invalid")
    if result["disposition"] not in {"selected", "excluded"}:
        raise ValueError("candidate disposition is invalid")
    if result["kind"] not in _CANDIDATE_KINDS:
        raise ValueError("candidate kind is invalid")
    for key in ("estimateMinutes",):
        if result[key] is not None and _number(result[key]) is None:
            raise ValueError(f"candidate {key} must be finite")
        result[key] = _number(result[key])
    for key in ("arrivalAt", "lowAt", "highAt"):
        result[key] = _validate_iso_or_none(result[key], key)
    reasons = result["reasonCodes"]
    if reasons is None:
        reasons = []
    if not isinstance(reasons, (list, tuple)) or len(reasons) > _MAX_REASON_CODES:
        raise ValueError("candidate reasonCodes is not bounded")
    result["reasonCodes"] = [_bounded_reason(reason, "reasonCode") for reason in reasons]
    if result["provenanceRef"] is not None:
        ref = _text(result["provenanceRef"])
        if ref is None or len(ref) > 64 or not _REASON_RE.fullmatch(ref):
            raise ValueError("candidate provenanceRef is invalid")
        result["provenanceRef"] = ref
    if result["lowAt"] and result["highAt"]:
        if _validated_timestamp(result["lowAt"]) > _validated_timestamp(result["highAt"]):
            raise ValueError("candidate bounds are inverted")
    return result


def _validate_candidates(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)) or len(value) > _MAX_CANDIDATES:
        raise ValueError("candidateEstimates is not bounded")
    result = [_validate_candidate(item) for item in value]
    _json_bytes(result)
    return result


def _bounded_code_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, (list, tuple)) or len(value) > _MAX_PROVENANCE_ARRAY:
        raise ValueError(f"{name} must be a bounded array")
    return [_bounded_text_value(item, f"{name} item") for item in value]


def _bounded_text_value(value: Any, name: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= _MAX_PROVENANCE_TEXT or any(ord(char) < 0x20 for char in value):
        raise ValueError(f"{name} is invalid")
    if re.search(r"[-+]?\d{1,3}\.\d+\s*,\s*[-+]?\d{1,3}\.\d+", value):
        raise ValueError(f"{name} cannot contain coordinates")
    return value


def _validate_traffic_coverage(value: Any) -> Any:
    if isinstance(value, str):
        return _bounded_reason(value, "remainingJourney.trafficCoverage")
    if not isinstance(value, Mapping) or not set(value) <= _TRAFFIC_COVERAGE_KEYS:
        raise ValueError("remainingJourney.trafficCoverage is invalid")
    result = dict(value)
    if "state" in result:
        result["state"] = _bounded_reason(result["state"], "trafficCoverage.state")
    if "percent" in result and result["percent"] is not None:
        percent = _number(result["percent"])
        if percent is None or not 0 <= percent <= 100:
            raise ValueError("trafficCoverage.percent is invalid")
        result["percent"] = percent
    for key in ("coveredLegs", "uncoveredLegs"):
        if key in result:
            result[key] = _bounded_code_list(result[key], f"trafficCoverage.{key}")
    return result


def _validate_remaining_journey(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not set(value) <= _REMAINING_JOURNEY_KEYS:
        raise ValueError("remainingJourney contains unknown fields")
    result = dict(value)
    if "anchorAt" in result:
        result["anchorAt"] = _timestamp(result["anchorAt"])
        if result["anchorAt"] is None:
            raise ValueError("remainingJourney.anchorAt is invalid")
    if "selectedRemainingSeconds" in result:
        number = _number(result["selectedRemainingSeconds"])
        if isinstance(result["selectedRemainingSeconds"], bool) or number is None or number < 0:
            raise ValueError("remainingJourney.selectedRemainingSeconds is invalid")
        result["selectedRemainingSeconds"] = number
    if "aggregationRule" in result and result["aggregationRule"] != "weighted_quantile_adjusted_v4":
        raise ValueError("remainingJourney.aggregationRule is invalid")
    if "departureBasis" in result and result["departureBasis"] not in {"selected_assumption", "not_used", "unknown"}:
        raise ValueError("remainingJourney.departureBasis is invalid")
    if "compositionVersion" in result:
        if result["compositionVersion"] is not None:
            result["compositionVersion"] = _bounded_text_value(result["compositionVersion"], "remainingJourney.compositionVersion")
    for key in ("sampleJourneys", "conditionalDwellJourneys", "legJourneys", "censoredGapJourneys", "trafficBaselineJourneys",
                "originPrefixJourneys", "originPrefixWaitAbsorbedJourneys"):
        if key not in result or result[key] is None:
            continue
        number = _number(result[key])
        if number is None or number < 0 or number != int(number) or number > 1_000_000:
            raise ValueError(f"remainingJourney.{key} is invalid")
        result[key] = int(number)
    for key in ("includedComponents", "unsupportedComponents", "coveredLegs", "uncoveredLegs"):
        if key in result:
            result[key] = _bounded_code_list(result[key], f"remainingJourney.{key}")
    for key in ("medianPathRatio", "medianDwellMinutes", "googleDrivingMinutes",
                "medianCensoredGapMinutes", "maxCensoredGapMinutes",
                "medianTrafficBaselineMinutes", "trafficBaselineSpreadMinutes", "trafficDeltaMinutes"):
        if key in result and result[key] is not None:
            number = _number(result[key])
            if number is None or not -180 <= number <= 180 or (key != "trafficDeltaMinutes" and number < 0):
                raise ValueError(f"remainingJourney.{key} is invalid")
            result[key] = number
    if "trafficCoverage" in result:
        result["trafficCoverage"] = _validate_traffic_coverage(result["trafficCoverage"])
    for key in ("correlation", "uncertaintyState"):
        if key in result:
            result[key] = _bounded_reason(result[key], f"remainingJourney.{key}")
    if "legDiagnostics" in result:
        diagnostics = result["legDiagnostics"]
        if not isinstance(diagnostics, (list, tuple)) or len(diagnostics) > 12:
            raise ValueError("remainingJourney.legDiagnostics is invalid")
        allowed = {"legIndex", "matchedJourneys", "endpointJourneys", "pathJourneys",
                   "corridorJourneys", "gapJourneys", "movingJourneys", "reasonCode"}
        diagnostic_rows = []
        for item in diagnostics:
            if not isinstance(item, Mapping) or set(item) != allowed:
                raise ValueError("remainingJourney.legDiagnostics item is invalid")
            row: dict[str, Any] = {}
            for name in allowed - {"reasonCode"}:
                number = _number(item[name])
                if number is None or number < 0 or number > 1_000_000 or number != int(number):
                    raise ValueError(f"remainingJourney.legDiagnostics.{name} is invalid")
                row[name] = int(number)
            row["reasonCode"] = _bounded_reason(item["reasonCode"], "legDiagnostics.reasonCode")
            diagnostic_rows.append(row)
        result["legDiagnostics"] = diagnostic_rows
    if "geofenceMapping" in result:
        mapping = result["geofenceMapping"]
        allowed = {"version", "method", "radiusMeters", "entryLegIndex",
                   "entryLegDistanceFraction", "suffixDrivingSeconds", "suffixDwellSeconds"}
        if not isinstance(mapping, Mapping) or set(mapping) != allowed:
            raise ValueError("remainingJourney.geofenceMapping is invalid")
        mapping_out = dict(mapping)
        if type(mapping["version"]) is not int or mapping["version"] != 1:
            raise ValueError("geofenceMapping.version is invalid")
        if mapping["method"] not in {"polyline_circle_intersection", "ordered_distance_radius_approximation"}:
            raise ValueError("geofenceMapping.method is invalid")
        for key, maximum in (("radiusMeters", 1000), ("entryLegIndex", 25),
                             ("entryLegDistanceFraction", 1),
                             ("suffixDrivingSeconds", 86400), ("suffixDwellSeconds", 86400)):
            number = _number(mapping[key])
            if isinstance(mapping[key], bool) or number is None or not 0 <= number <= maximum:
                raise ValueError(f"geofenceMapping.{key} is invalid")
            if key == "entryLegIndex" and number != int(number):
                raise ValueError("geofenceMapping.entryLegIndex is invalid")
            mapping_out[key] = int(number) if key == "entryLegIndex" else number
        if abs(mapping_out["radiusMeters"] - 321.8688) > 0.001:
            raise ValueError("geofenceMapping.radiusMeters differs from arrival boundary")
        result["geofenceMapping"] = mapping_out
    if result.get("originTrafficArrivalAt") is not None:
        result["originTrafficArrivalAt"] = _timestamp(result["originTrafficArrivalAt"])
        if result["originTrafficArrivalAt"] is None:
            raise ValueError("remainingJourney.originTrafficArrivalAt is invalid")
    for key in ("routePlanSource", "coverageState", "status"):
        if key in result and result[key] is not None:
            result[key] = _bounded_reason(result[key], f"remainingJourney.{key}")
    if result.get("validUntil") is not None:
        result["validUntil"] = _timestamp(result["validUntil"])
    if result.get("departureAssumedAt") is not None:
        result["departureAssumedAt"] = _timestamp(result["departureAssumedAt"])
    if "departureEvidence" in result:
        evidence = result["departureEvidence"]
        allowed = {"officialAt", "officialSource", "historicalMedianAt",
                   "supportingJourneys", "selectedSource", "selectedDepartureAt"}
        if not isinstance(evidence, Mapping) or set(evidence) != allowed:
            raise ValueError("remainingJourney.departureEvidence is invalid")
        evidence_out = dict(evidence)
        for key in ("officialAt", "historicalMedianAt", "selectedDepartureAt"):
            if evidence_out[key] is not None:
                evidence_out[key] = _timestamp(evidence_out[key])
                if evidence_out[key] is None:
                    raise ValueError(f"departureEvidence.{key} is invalid")
        for key in ("officialSource", "selectedSource"):
            if evidence_out[key] is not None:
                evidence_out[key] = _bounded_reason(evidence_out[key], f"departureEvidence.{key}")
        count = _number(evidence_out["supportingJourneys"])
        if count is None or count < 0 or count > 1_000_000 or count != int(count):
            raise ValueError("departureEvidence.supportingJourneys is invalid")
        evidence_out["supportingJourneys"] = int(count)
        result["departureEvidence"] = evidence_out
    if "precedingStopWait" in result:
        wait = result["precedingStopWait"]
        allowed = {"rule", "departureJourneys", "laterDepartureJourneys", "departureHighAt",
                   "driveHighMinutes", "baseHighAt", "fallback"}
        if not isinstance(wait, Mapping) or set(wait) != allowed:
            raise ValueError("remainingJourney.precedingStopWait is invalid")
        wait_out: dict[str, Any] = {}
        for key in ("rule", "fallback"):
            wait_out[key] = _bounded_reason(wait[key], f"precedingStopWait.{key}")
        for key in ("departureHighAt", "baseHighAt"):
            wait_out[key] = _timestamp(wait[key])
            if wait_out[key] is None:
                raise ValueError(f"precedingStopWait.{key} is invalid")
        for key in ("departureJourneys", "laterDepartureJourneys"):
            number = _number(wait[key])
            if isinstance(wait[key], bool) or number is None or number < 0 or number > 1_000_000 or number != int(number):
                raise ValueError(f"precedingStopWait.{key} is invalid")
            wait_out[key] = int(number)
        number = _number(wait["driveHighMinutes"])
        if isinstance(wait["driveHighMinutes"], bool) or number is None or not 0 <= number <= 180:
            raise ValueError("precedingStopWait.driveHighMinutes is invalid")
        wait_out["driveHighMinutes"] = number
        result["precedingStopWait"] = wait_out
    if "roadTrafficUsed" in result and not isinstance(result["roadTrafficUsed"], bool):
        raise ValueError("remainingJourney.roadTrafficUsed is invalid")
    return result


def _validate_target(value: Any) -> dict[str, Any]:
    """Validate coordinate-private target scope metadata.

    A target hash is the only target identity admitted in outward provenance;
    raw stop coordinates, route identifiers, and vehicle/student identifiers
    remain private to the collector/calibration store.
    """

    if not isinstance(value, Mapping) or set(value) != _TARGET_KEYS:
        raise ValueError("target provenance contains unknown fields")
    identity_hash = _text(value.get("identityHash"))
    if identity_hash is None or not re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", identity_hash):
        raise ValueError("target identityHash must be a bounded SHA-256 hash")
    return {"identityHash": identity_hash.lower()}


def _validate_provenance(value: Any, *, service_timezone: Optional[str] = None,
                         evidence_at: Optional[str] = None,
                         evidence_status: Optional[str] = None,
                         calibration: Optional[Mapping[str, Any]] = None,
                         retrospective: Optional[bool] = None,
                         exclusion_reasons: Optional[Iterable[str]] = None) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, Mapping) or not set(value) <= _PROVENANCE_KEYS:
        raise ValueError("provenance contains unknown fields")
    result: dict[str, Any] = dict(value)
    if service_timezone is not None:
        if "serviceTimezone" in result and _text(result["serviceTimezone"]) != service_timezone:
            raise ValueError("provenance serviceTimezone conflicts with outlook")
        result["serviceTimezone"] = service_timezone
    if evidence_at is not None:
        if "evidenceAt" in result and _timestamp(result["evidenceAt"]) != evidence_at:
            raise ValueError("provenance evidenceAt conflicts with outlook")
        result["evidenceAt"] = evidence_at
    if evidence_status is not None:
        if "evidenceStatus" in result and result["evidenceStatus"] != evidence_status:
            raise ValueError("provenance evidenceStatus conflicts with outlook")
        result["evidenceStatus"] = evidence_status
    if calibration is not None:
        if "calibration" in result and _validate_calibration(result["calibration"]) != dict(calibration):
            raise ValueError("provenance calibration conflicts with outlook")
        result["calibration"] = dict(calibration)
    if retrospective is not None:
        if "retrospective" in result and result["retrospective"] != bool(retrospective):
            raise ValueError("provenance retrospective conflicts with outlook")
        result["retrospective"] = bool(retrospective)
    if exclusion_reasons is not None:
        expected_reasons = sorted({_bounded_reason(reason, "exclusionReason") for reason in exclusion_reasons})
        if "exclusionReasons" in result:
            if not isinstance(result["exclusionReasons"], (list, tuple)):
                raise ValueError("exclusionReasons is not bounded")
            existing_reasons = sorted({_bounded_reason(reason, "exclusionReason") for reason in result["exclusionReasons"]})
            if existing_reasons != expected_reasons:
                raise ValueError("provenance exclusionReasons conflicts with outlook")
        result["exclusionReasons"] = expected_reasons
    if "serviceTimezone" in result:
        tz = _text(result["serviceTimezone"])
        if tz is None or len(tz) > 64:
            raise ValueError("serviceTimezone is invalid")
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("serviceTimezone is unknown") from exc
        result["serviceTimezone"] = tz
    if "evidenceAt" in result:
        result["evidenceAt"] = _timestamp(result["evidenceAt"])
    if "evidenceStatus" in result and result["evidenceStatus"] not in _EVIDENCE_STATUS:
        raise ValueError("provenance evidenceStatus is invalid")
    if "calibration" in result:
        result["calibration"] = _validate_calibration(result["calibration"])
    if "retrospective" in result and not isinstance(result["retrospective"], bool):
        raise ValueError("retrospective must be boolean")
    if "exclusionReasons" in result:
        reasons = result["exclusionReasons"]
        if not isinstance(reasons, (list, tuple)) or len(reasons) > _MAX_REASON_CODES:
            raise ValueError("exclusionReasons is not bounded")
        result["exclusionReasons"] = sorted({_bounded_reason(reason, "exclusionReason") for reason in reasons})
    if "remainingJourney" in result:
        result["remainingJourney"] = _validate_remaining_journey(result["remainingJourney"])
    if "target" in result:
        result["target"] = _validate_target(result["target"])
    for key, allowed, validator in (
        ("gps", _GPS_KEYS, "gps"), ("traffic", _TRAFFIC_KEYS, "traffic"),
        ("history", _HISTORY_KEYS, "history"), ("baseline", _BASELINE_KEYS, "baseline"),
    ):
        if key not in result:
            continue
        nested = result[key]
        if not isinstance(nested, Mapping) or not set(nested) <= allowed:
            raise ValueError(f"{key} provenance contains unknown fields")
        nested = dict(nested)
        if key in {"gps", "traffic"}:
            for stamp_name in (
                "observedAt", "fixAt", "requestDepartureAt", "requestedAt", "fetchedAt", "sourceFixAt",
                "expectedDepartureAt", "originArrivalAt", "departureHypothesisAt", "providerDepartureAt",
            ):
                if stamp_name in nested:
                    nested[stamp_name] = _timestamp(nested[stamp_name])
            for number_name in (
                "ageSeconds", "influenceWeight", "durationSeconds", "staticDurationSeconds", "roadMiles", "sourceLatitude", "sourceLongitude",
                "departureHorizonSeconds", "refreshLatencySeconds",
                "sourceWaitSeconds",
            ):
                if number_name in nested and nested[number_name] is not None:
                    nested[number_name] = _number(nested[number_name])
                    if nested[number_name] is None:
                        raise ValueError(f"{key} numeric provenance is invalid")
            if key == "traffic":
                if nested.get("influenceWeight") is not None and not 0 <= nested["influenceWeight"] <= 1:
                    raise ValueError("traffic influenceWeight is invalid")
                # Schema-v3 traffic provenance is a complete, bounded
                # disposition record.  Keep ``state`` for compatibility with
                # the existing provider snapshot vocabulary, while accepting
                # the explicit collectionState spelling used by consumers.
                state = nested.get("collectionState", nested.get("state"))
                if state is None or not isinstance(state, str) or not _REASON_RE.fullmatch(state):
                    raise ValueError("traffic collection state is required")
                if "collectionState" in nested and "state" in nested and nested["collectionState"] != nested["state"]:
                    raise ValueError("traffic collection state conflicts with state")
                nested["state"] = state
                disposition = nested.get("disposition")
                if disposition not in _TRAFFIC_DISPOSITIONS:
                    raise ValueError("traffic disposition is required and invalid")
                reasons = nested.get("reasonCodes")
                if not isinstance(reasons, (list, tuple)) or len(reasons) > _MAX_REASON_CODES:
                    raise ValueError("traffic reasonCodes are not bounded")
                nested["reasonCodes"] = sorted({_bounded_reason(item, "traffic reasonCode") for item in reasons})
                # A selected traffic hypothesis is meaningful only when it is
                # the selected method.  Conversely, fresh evidence that was
                # not selected must be explicit rather than silently omitted.
                if disposition == "used" and nested.get("method") is None:
                    raise ValueError("used traffic requires provider method")
                if disposition in {"excluded", "unavailable"} and not nested["reasonCodes"]:
                    raise ValueError("non-used traffic requires reasonCodes")
                for metadata_name, allowed in (("budget", _TRAFFIC_BUDGET_KEYS), ("refresh", _TRAFFIC_REFRESH_KEYS)):
                    if metadata_name not in nested:
                        continue
                    metadata = nested[metadata_name]
                    if not isinstance(metadata, Mapping) or not set(metadata) <= allowed:
                        raise ValueError(f"traffic {metadata_name} metadata is invalid")
                    metadata = dict(metadata)
                    for stamp_name in ("lastAttemptAt", "nextAllowedAt", "dueAt", "lastAt", "nextAt"):
                        if stamp_name in metadata and metadata[stamp_name] is not None:
                            metadata[stamp_name] = _timestamp(metadata[stamp_name])
                    for number_name in ("attempts", "maxAttempts", "consecutiveFailures", "remaining", "intervalSeconds", "maxAgeSeconds"):
                        if number_name in metadata and metadata[number_name] is not None:
                            number = _number(metadata[number_name])
                            if number is None or number < 0 or number != int(number):
                                raise ValueError(f"traffic {metadata_name} numeric metadata is invalid")
                            metadata[number_name] = int(number)
                    if "exhausted" in metadata and not isinstance(metadata["exhausted"], bool):
                        raise ValueError(f"traffic {metadata_name}.exhausted must be boolean")
                    nested[metadata_name] = metadata
                # The collector currently emits these budget fields alongside
                # the provider snapshot.  Keep that established flat form
                # readable as well as accepting the nested form above.
                for number_name in ("attempts", "maxRequests", "remainingRequests", "consecutiveFailures"):
                    if number_name in nested and nested[number_name] is not None:
                        number = _number(nested[number_name])
                        if number is None or number < 0 or number != int(number):
                            raise ValueError(f"traffic {number_name} is invalid")
                        nested[number_name] = int(number)
                for stamp_name in ("lastAttemptAt", "nextAllowedAt", "nextRequestAt"):
                    if stamp_name in nested and nested[stamp_name] is not None:
                        nested[stamp_name] = _timestamp(nested[stamp_name])
                if "coverageGapExpected" in nested and not isinstance(nested["coverageGapExpected"], bool):
                    raise ValueError("traffic coverageGapExpected must be boolean")
                for text_name in ("requestShape", "sourceKind", "stageAtSource", "coverageState", "phase", "downstreamTrafficApproximation", "sourceWaitEvidence"):
                    if text_name in nested and nested[text_name] is not None:
                        nested[text_name] = _bounded_reason(nested[text_name], f"traffic.{text_name}")
                if "departureBucket" in nested and nested["departureBucket"] is not None:
                    nested["departureBucket"] = _bounded_text_value(nested["departureBucket"], "traffic.departureBucket")
                for list_name in ("representedLegs", "projectedLegs", "unsupportedLegs"):
                    if list_name in nested:
                        nested[list_name] = _bounded_code_list(nested[list_name], f"traffic.{list_name}")
                if nested.get("departureHorizonSeconds") is not None and (
                    nested["departureHorizonSeconds"] < 0 or nested["departureHorizonSeconds"] > 86_400
                ):
                    raise ValueError("traffic departureHorizonSeconds is invalid")
                if nested.get("refreshLatencySeconds") is not None and (
                    nested["refreshLatencySeconds"] < 0 or nested["refreshLatencySeconds"] > 86_400
                ):
                    raise ValueError("traffic refreshLatencySeconds is invalid")
                if nested.get("sourceLatitude") is not None and not -90 <= nested["sourceLatitude"] <= 90:
                    raise ValueError("traffic latitude is out of range")
                if nested.get("sourceLongitude") is not None and not -180 <= nested["sourceLongitude"] <= 180:
                    raise ValueError("traffic longitude is out of range")
                for text_name in ("provider", "method", "destinationIdentity", "state", "collectionState", "disposition"):
                    if text_name in nested and nested[text_name] is not None and (not isinstance(nested[text_name], str) or len(nested[text_name]) > 128):
                        raise ValueError("traffic text provenance is invalid")
        elif key == "history":
            if nested.get("cutoffDate") is not None:
                nested["cutoffDate"] = _service_date(nested["cutoffDate"])
            for number_name in ("comparableJourneys", "residualJourneys", "weekdayJourneys"):
                if nested.get(number_name) is not None:
                    number = _number(nested[number_name])
                    if number is None or number < 0 or number != int(number):
                        raise ValueError("history counts are invalid")
                    nested[number_name] = int(number)
            if nested.get("routeVariantState") is not None and not isinstance(nested["routeVariantState"], str):
                raise ValueError("routeVariantState is invalid")
            if "weekdayUsed" in nested and not isinstance(nested["weekdayUsed"], bool):
                raise ValueError("weekdayUsed must be boolean")
        elif key == "baseline":
            if nested.get("applicability") is not None and not isinstance(nested["applicability"], str):
                raise ValueError("baseline applicability is invalid")
            if nested.get("vehicleEvidenceUsed") is not None and not isinstance(nested["vehicleEvidenceUsed"], bool):
                raise ValueError("baseline vehicleEvidenceUsed is invalid")
        result[key] = nested
    for key, allowed in (("route", _ROUTE_KEYS), ("identity", _IDENTITY_KEYS), ("lifecycle", _LIFECYCLE_KEYS)):
        if key not in result:
            continue
        nested = result[key]
        if not isinstance(nested, Mapping) or not set(nested) <= allowed:
            raise ValueError(f"{key} provenance contains unknown fields")
        for nested_key, nested_value in nested.items():
            if isinstance(nested_value, (dict, list, tuple)):
                raise ValueError(f"{key} provenance must contain scalar values")
            if isinstance(nested_value, str) and len(nested_value) > 128:
                raise ValueError(f"{key} provenance text is too long")
            if nested_key == "state" and nested_value is not None:
                _bounded_reason(nested_value, f"{key}.state")
            if nested_key in {"incompatible", "quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry"} and not isinstance(nested_value, bool):
                raise ValueError(f"{key}.{nested_key} must be boolean")
        result[key] = dict(nested)
    for key in ("coordinatesRedacted",):
        if key in result and not isinstance(result[key], bool):
            raise ValueError(f"{key} must be boolean")
    _json_bytes(result)
    return result


def _validate_trigger(value: Any) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, Mapping) or not set(value) <= {"primary", "causes", "opportunityKey"}:
        raise ValueError("trigger contains unknown fields")
    primary = value.get("primary")
    if primary is not None:
        primary = _bounded_reason(primary, "trigger primary")
    causes = value.get("causes") or ([] if primary is None else [primary])
    if not isinstance(causes, (list, tuple)) or len(causes) > _MAX_CAUSES:
        raise ValueError("trigger causes are not bounded")
    causes = [_bounded_reason(item, "trigger cause") for item in causes]
    key = value.get("opportunityKey")
    if key is not None:
        key = _text(key)
        if key is None or len(key) > 256 or any(ord(char) < 0x20 or char.isspace() for char in key):
            raise ValueError("opportunityKey is invalid")
    return {"primary": primary, "causes": causes, "opportunityKey": key}


def _validate_outlook(value: Any) -> dict[str, Any]:
    if isinstance(value, OutlookResult):
        value = value.to_dict(redact_coordinates=False)
    if not isinstance(value, Mapping):
        raise TypeError("record_outlook requires OutlookResult or canonical mapping")
    unknown = set(value) - _OUTLOOK_KEYS
    if unknown:
        raise ValueError(f"unknown outlook fields: {', '.join(sorted(unknown))}")
    missing = _REQUIRED_OUTLOOK_KEYS - set(value)
    if missing:
        raise ValueError(f"outlook is missing required fields: {', '.join(sorted(missing))}")
    result = dict(value)
    schema = _number(result["schemaVersion"])
    if schema is None or int(schema) != schema or int(schema) != 3:
        raise ValueError("schemaVersion must be 3")
    result["schemaVersion"] = 3
    if result["recordKind"] != "forecast":
        raise ValueError("recordKind must be forecast")
    if result["outlookKind"] not in _OUTLOOK_KINDS:
        raise ValueError("outlookKind is invalid")
    result["serviceDate"] = _service_date(result["serviceDate"])
    tz = _text(result["serviceTimezone"])
    if tz is None or len(tz) > 64:
        raise ValueError("serviceTimezone is invalid")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("serviceTimezone is unknown") from exc
    result["serviceTimezone"] = tz
    if result["direction"] is not None and _direction(result["direction"]) is None:
        raise ValueError("direction must be canonical toSchool/fromSchool")
    result["direction"] = _direction(result["direction"])
    if result["journeyId"] is not None:
        journey = _text(result["journeyId"])
        if journey is None or len(journey) > 128 or any(ord(char) < 0x20 or char.isspace() for char in journey):
            raise ValueError("journeyId is invalid")
        result["journeyId"] = journey
    target = _text(result["targetEvent"])
    if target not in _TARGET_EVENTS:
        raise ValueError("targetEvent is invalid")
    result["targetEvent"] = target
    for key in ("issuedAt", "evidenceAt", "predictedArrivalAt", "predictedArrivalLowAt", "predictedArrivalHighAt"):
        result[key] = _timestamp(result[key]) if result[key] is not None else None
    if result["issuedAt"] is None:
        raise ValueError("issuedAt is required")
    if result["currentState"] not in _CURRENT_STATES:
        raise ValueError("currentState is invalid")
    for key in ("estimateMinutes",):
        if result[key] is not None:
            result[key] = _number(result[key])
            if result[key] is None:
                raise ValueError(f"{key} must be finite")
            if result[key] < 0:
                raise ValueError(f"{key} must be non-negative")
    if result["predictedArrivalLowAt"] and result["predictedArrivalHighAt"]:
        if _validated_timestamp(result["predictedArrivalLowAt"]) > _validated_timestamp(result["predictedArrivalHighAt"]):
            raise ValueError("predicted arrival bounds are inverted")
    if (result["predictedArrivalLowAt"] is None) != (result["predictedArrivalHighAt"] is None):
        raise ValueError("predicted arrival bounds require both edges")
    if result["method"] not in _METHODS or result["evidenceStatus"] not in _EVIDENCE_STATUS:
        raise ValueError("method or evidenceStatus is invalid")
    kind = result["outlookKind"]
    estimate = result["estimateMinutes"]
    arrival = result["predictedArrivalAt"]
    low = result["predictedArrivalLowAt"]
    high = result["predictedArrivalHighAt"]
    point_methods = {"google_traffic", "origin_google_traffic", "traffic_plus_stop_dwell", "traffic_adjusted_route", "route_traffic_current", "route_history_current", "route_traffic_conditional", "remaining_journey_historical", "movement_adjusted_route", "historical_route", "cold_start_movement", "historical_arrival_baseline"}
    if kind == "point_forecast":
        if result["method"] not in point_methods or estimate is None or arrival is None:
            raise ValueError("point_forecast requires a supported method, estimate, and arrival")
    elif kind == "bounds_only":
        if result["method"] not in point_methods or estimate is not None or arrival is not None or low is None or high is None:
            raise ValueError("bounds_only requires only a complete arrival window")
    elif kind == "declared_schedule":
        if result["method"] != "declared_schedule" or estimate is not None or arrival is None:
            raise ValueError("declared_schedule requires a schedule arrival and no estimate")
    elif kind == "overdue_arrival_unknown":
        if result["method"] not in point_methods | {"declared_schedule", "none"} or estimate is not None:
            raise ValueError("overdue_arrival_unknown cannot carry a numeric estimate")
    elif kind == "observed_arrival":
        if result["method"] != "observed_arrival" or estimate is not None:
            raise ValueError("observed_arrival cannot carry a numeric estimate")
    elif kind in {"no_service", "insufficient_evidence"}:
        if result["method"] != "none" or any(value is not None for value in (estimate, arrival, low, high)):
            raise ValueError(f"{kind} cannot carry forecast numerics")
    reason = _text(result["statusReason"])
    if reason is None:
        raise ValueError("statusReason is required")
    result["statusReason"] = _bounded_reason(reason, "statusReason")
    if result["confidencePercent"] is not None:
        raise ValueError("confidencePercent must remain null until calibration is released")
    if result["intervalState"] is not None and (not isinstance(result["intervalState"], str) or len(result["intervalState"]) > 64):
        raise ValueError("intervalState is invalid")
    result["calibration"] = _validate_calibration(result["calibration"])
    result["candidateEstimates"] = _validate_candidates(result["candidateEstimates"])
    reasons = result["exclusionReasons"]
    if not isinstance(reasons, (list, tuple)) or len(reasons) > _MAX_REASON_CODES:
        raise ValueError("exclusionReasons is not bounded")
    result["exclusionReasons"] = sorted({_bounded_reason(item, "exclusionReason") for item in reasons})
    candidate_reasons = {
        reason
        for candidate in result["candidateEstimates"]
        if candidate["disposition"] == "excluded"
        for reason in candidate["reasonCodes"]
    }
    result["exclusionReasons"] = sorted(set(result["exclusionReasons"]) | candidate_reasons)
    result["provenance"] = _validate_provenance(
        result["provenance"], service_timezone=tz, evidence_at=result["evidenceAt"],
        evidence_status=result["evidenceStatus"], calibration=result["calibration"],
        retrospective=bool(result["retrospective"]), exclusion_reasons=result["exclusionReasons"],
    )
    traffic = result["provenance"].get("traffic")
    if not isinstance(traffic, Mapping):
        raise ValueError("schema-v3 outlook requires provenance.traffic")
    disposition = traffic.get("disposition")
    state = traffic.get("state")
    if traffic.get("phase") == "predeparture_forecast" and (
            result["method"] not in {"route_traffic_conditional", "historical_arrival_baseline"}
            or (result["method"] == "historical_arrival_baseline" and traffic.get("disposition") != "excluded")
            or future_traffic_max_age_seconds(traffic, _validated_timestamp(result["issuedAt"])) is None):
        raise ValueError("future traffic forecast requires an exact future fixed-stop departure")
    if disposition == "used":
        if result["method"] not in {"traffic_adjusted_route", "google_traffic", "origin_google_traffic", "traffic_plus_stop_dwell", "route_traffic_current", "route_traffic_conditional"}:
            raise ValueError("traffic disposition used requires a traffic method")
        if state not in ({"fresh", "aged_stationary"} if result["method"] == "origin_google_traffic" else {"fresh", "aged_moving", "projected", "limited", "conditional", "stale"}):
            raise ValueError("used traffic must have a valid evidence state")
    elif result["method"] in {"traffic_adjusted_route", "origin_google_traffic", "traffic_plus_stop_dwell", "route_traffic_current", "route_traffic_conditional"}:
        raise ValueError("traffic method requires used traffic disposition")
    if state == "fresh" and disposition != "used" and disposition != "excluded":
        raise ValueError("fresh non-used traffic must be excluded")
    result["trigger"] = _validate_trigger(result["trigger"])
    if result["outlookId"] is not None:
        identifier = _text(result["outlookId"])
        if identifier is None or len(identifier) > 128 or any(ord(char) < 0x20 or char.isspace() for char in identifier):
            raise ValueError("outlookId must be a bounded opaque identifier")
        result["outlookId"] = identifier
    if result["sourceOutlookId"] is not None:
        source_id = _text(result["sourceOutlookId"])
        if source_id is None or len(source_id) > 128 or any(ord(char) < 0x20 or char.isspace() for char in source_id):
            raise ValueError("sourceOutlookId must be a bounded opaque identifier")
        result["sourceOutlookId"] = source_id
    if not isinstance(result["evidenceReused"], bool) or not isinstance(result["retrospective"], bool):
        raise ValueError("evidenceReused and retrospective must be boolean")
    return result


def _validate_metadata(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping) or len(value) > _MAX_METADATA_KEYS:
        raise ValueError("lifecycle metadata must be a bounded object")
    # Lifecycle metadata is intentionally scalar/short.  No raw API payloads or
    # free-form details belong in the journal.
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not re.fullmatch(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$", key):
            raise ValueError("lifecycle metadata key is invalid")
        if isinstance(item, (dict, list, tuple)):
            raise ValueError("lifecycle metadata must contain scalar values")
        if isinstance(item, bool) or item is None:
            result[key] = item
        elif isinstance(item, (str, int, float)):
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError("lifecycle metadata contains non-finite value")
            if isinstance(item, str) and len(item) > 256:
                raise ValueError("lifecycle metadata text is too long")
            result[key] = item
        else:
            raise ValueError("lifecycle metadata contains unsupported value")
    _json_bytes(result)
    return result


def _private_regular(path: Path) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OSError("journal database must be a regular file")
    if path.parent.is_symlink() or path.parent.stat().st_mode & 0o077:
        raise OSError("journal requires an owner-only directory")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.is_symlink() or (sidecar.exists() and not sidecar.is_file()):
            raise OSError("unsafe journal sidecar")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise OSError("unsafe journal file")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _private_regular_read_only(path: Path) -> None:
    """Validate an existing private journal without changing filesystem state."""

    if path.is_symlink() or not path.is_file():
        raise OSError("read-only journal database must be an existing regular file")
    if path.parent.is_symlink() or path.parent.stat().st_mode & 0o077:
        raise OSError("journal requires an owner-only directory")
    info = path.stat()
    if info.st_nlink != 1 or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise OSError("read-only journal database must be an owner-only file")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.is_symlink() or (sidecar.exists() and not sidecar.is_file()):
            raise OSError("unsafe journal sidecar")
        if sidecar.exists():
            sidecar_info = sidecar.stat()
            if sidecar_info.st_uid != os.getuid() or stat.S_IMODE(sidecar_info.st_mode) & 0o077:
                raise OSError("journal sidecars must be owner-only files")


_ROUTE_BASELINE_METHODS = {"route_traffic_current", "route_history_current", "route_traffic_conditional"}


@dataclass(frozen=True)
class _RetentionInvalidations:
    """Latest hard boundaries for the two supported retention method classes."""

    observation: Optional[tuple[str, int]]
    route_observation: Optional[tuple[str, int]]
    forecast: Optional[tuple[str, int]]
    event_at: Optional[str]

    def blocks(self, row: sqlite3.Row, method: str) -> bool:
        order = (row["issued_at"], row["_rowid"])
        observation = self.route_observation if method in _ROUTE_BASELINE_METHODS else self.observation
        return bool(
            observation is not None and observation > order
            or self.forecast is not None and self.forecast > order
            or self.event_at is not None and self.event_at >= row["issued_at"]
        )


class Journal:
    """Append-only local SQLite evidence journal."""

    def __init__(
        self,
        path: str | Path,
        local_timezone: str | dt.tzinfo | None = None,
        *,
        read_only: bool = False,
    ):
        self.path = Path(path)
        if local_timezone is None:
            local_timezone = household().timezone
        if isinstance(local_timezone, dt.tzinfo):
            self.local_timezone = local_timezone
            self.timezone_name = getattr(local_timezone, "key", str(local_timezone))
        else:
            try:
                self.local_timezone = ZoneInfo(str(local_timezone))
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(f"Unknown local timezone: {local_timezone}") from exc
            self.timezone_name = str(local_timezone)
        if read_only:
            _private_regular_read_only(self.path)
            self._db = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro", uri=True
            )
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _private_regular(self.path)
            self._db = sqlite3.connect(self.path)
        self._db.row_factory = sqlite3.Row
        self.adjudications_path = self.path.parent / "adjudications.jsonl"
        self._adjudications = JourneyAdjudicationLedger(self.adjudications_path)
        if read_only:
            try:
                self._validate_read_schema()
            except Exception:
                self._db.close()
                raise
            return
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS forecasts (
              id TEXT PRIMARY KEY, issued_at TEXT NOT NULL, fix_at TEXT,
              service_date TEXT, direction TEXT, target_event TEXT,
              model_version TEXT, estimate_minutes REAL, lower_minutes REAL,
              upper_minutes REAL, telemetry_state TEXT, candidates_json TEXT,
              collection_phase TEXT, geofence_departure_observed INTEGER,
              arrival_confirmed INTEGER, predicted_arrival_at TEXT,
              target_latitude REAL, target_longitude REAL, schema_version INTEGER,
              bus_latitude REAL, bus_longitude REAL, record_kind TEXT,
              forecast_eligible INTEGER, abstention_reason TEXT, issue_trigger TEXT,
              evidence_reused INTEGER, history_cutoff_date TEXT, interval_state TEXT,
              confidence_percent REAL, source_forecast_id TEXT,
              comparable_journeys INTEGER, prediction_method TEXT,
              journey_id TEXT, prediction_state TEXT, prediction_blocked_reason TEXT,
              identity_evidence_state TEXT, outlook_kind TEXT, status_reason TEXT,
              opportunity_key TEXT, provenance_json TEXT, trigger_causes_json TEXT,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outcomes (
              id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, service_date TEXT,
              direction TEXT, target_event TEXT, actual_at TEXT NOT NULL,
              source TEXT NOT NULL, uncertainty_minutes REAL, correction_of TEXT,
              journey_id TEXT, prediction_state TEXT, prediction_blocked_reason TEXT,
              identity_evidence_state TEXT, actual_low_at TEXT, actual_high_at TEXT,
              unmatched_reason TEXT, transition_key TEXT, target_identity_hash TEXT, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS operational_events (
              id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, event_type TEXT NOT NULL,
              detail TEXT, journey_id TEXT, service_date TEXT, direction TEXT,
              metadata_json TEXT, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS evidence_snapshots (
              id TEXT PRIMARY KEY, kind TEXT NOT NULL, schema_version INTEGER NOT NULL,
              recorded_at TEXT NOT NULL, payload_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS prediction_attempts (
              id TEXT PRIMARY KEY, producer TEXT NOT NULL, attempted_at TEXT NOT NULL,
              recorded_at TEXT NOT NULL, service_date TEXT, direction TEXT, journey_id TEXT,
              target_event TEXT, target_identity_hash TEXT,
              input_snapshot_id TEXT, history_snapshot_id TEXT, runtime_snapshot_id TEXT,
              config_snapshot_id TEXT, outlook_json TEXT, decision_json TEXT NOT NULL,
              reconstruction_scope TEXT NOT NULL, limitations_json TEXT NOT NULL,
              FOREIGN KEY(input_snapshot_id) REFERENCES evidence_snapshots(id),
              FOREIGN KEY(history_snapshot_id) REFERENCES evidence_snapshots(id),
              FOREIGN KEY(runtime_snapshot_id) REFERENCES evidence_snapshots(id),
              FOREIGN KEY(config_snapshot_id) REFERENCES evidence_snapshots(id)
            );
            CREATE TRIGGER IF NOT EXISTS forecasts_no_update BEFORE UPDATE ON forecasts BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS forecasts_no_delete BEFORE DELETE ON forecasts BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS outcomes_no_update BEFORE UPDATE ON outcomes BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS outcomes_no_delete BEFORE DELETE ON outcomes BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON operational_events BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON operational_events BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS evidence_snapshots_no_update BEFORE UPDATE ON evidence_snapshots BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS evidence_snapshots_no_delete BEFORE DELETE ON evidence_snapshots BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_attempts_no_update BEFORE UPDATE ON prediction_attempts BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_attempts_no_delete BEFORE DELETE ON prediction_attempts BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            """
        )
        self._migrate_schema()
        index_name = "forecasts_opportunity_uq"
        self._db.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} "
            "ON forecasts(opportunity_key) WHERE opportunity_key IS NOT NULL"
        )
        # Current views and their invalidation checks stay inside one journey
        # and service day. Index the common scope/time prefix without rewriting
        # append-only evidence or requiring a migration on read-only opens.
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS forecasts_scope_time "
            "ON forecasts(journey_id,service_date,issued_at)"
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS operational_events_scope_time "
            "ON operational_events(journey_id,service_date,occurred_at)"
        )
        self._db.commit()
        os.chmod(self.path, 0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            if sidecar.exists():
                os.chmod(sidecar, 0o600)

    def _validate_read_schema(self) -> None:
        """Fail clearly when a legacy journal needs an explicit writer migration."""

        required = {
            "forecasts": {
                "id", "issued_at", "fix_at", "service_date", "direction", "target_event",
                "model_version", "estimate_minutes", "lower_minutes", "upper_minutes",
                "telemetry_state", "candidates_json", "collection_phase",
                "geofence_departure_observed", "arrival_confirmed", "predicted_arrival_at",
                "target_latitude", "target_longitude", "schema_version", "bus_latitude",
                "bus_longitude", "record_kind", "forecast_eligible", "abstention_reason",
                "issue_trigger", "evidence_reused", "history_cutoff_date", "interval_state",
                "confidence_percent", "source_forecast_id", "comparable_journeys",
                "prediction_method", "journey_id", "prediction_state",
                "prediction_blocked_reason", "identity_evidence_state", "outlook_kind",
                "status_reason", "opportunity_key", "provenance_json", "trigger_causes_json",
                "created_at",
            },
            "operational_events": {
                "occurred_at", "event_type", "journey_id", "service_date",
                "direction", "metadata_json", "created_at",
            },
        }
        for table, expected in required.items():
            try:
                columns = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}
            except sqlite3.DatabaseError as exc:
                raise OSError(f"read-only journal schema is unavailable: {exc}") from exc
            missing = sorted(expected - columns)
            if missing:
                raise OSError(
                    "read-only journal schema is incompatible; run the explicit "
                    f"journal migration first (missing {table}: {', '.join(missing)})"
                )

    def record_prediction_attempt(
        self, *, producer: str, attempted_at: Any, scope: Mapping[str, Any],
        snapshots: Mapping[str, Mapping[str, Any]], outlook: Any, decision: Any,
        reconstruction_scope: str, limitations: Iterable[str] = (),
    ) -> str:
        """Append a bounded record of an evaluation, including suppressed issues."""
        from stoptime.evidence import normalize_snapshot, canonical_json

        if not isinstance(attempted_at, dt.datetime) or attempted_at.tzinfo is None or attempted_at.utcoffset() is None:
            raise ValueError("attempted_at must be timezone-aware")
        attempted = attempted_at.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")
        if not isinstance(scope, Mapping) or set(scope) != {
            "serviceDate", "direction", "journeyId", "targetEvent", "targetIdentityHash"
        }:
            raise ValueError("scope must use the exact prediction identity fields")
        if scope["direction"] not in CANONICAL_DIRECTIONS:
            raise ValueError("scope direction must be canonical")
        if scope["targetEvent"] not in _TARGET_EVENTS:
            raise ValueError("scope targetEvent is unsupported")
        if scope["targetIdentityHash"] is not None and not re.fullmatch(r"[a-f0-9]{64}", scope["targetIdentityHash"]):
            raise ValueError("targetIdentityHash must be a canonical SHA-256 digest")
        if not isinstance(snapshots, Mapping) or set(snapshots) - {"inputs", "history", "runtime", "config"}:
            raise ValueError("snapshots contains an unsupported kind")
        normalized = {kind: normalize_snapshot(kind, value) for kind, value in snapshots.items()}
        recorded_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")
        snapshot_ids = {}
        outlook_value: Optional[Mapping[str, Any]]
        if isinstance(outlook, OutlookResult):
            outlook_value = outlook.to_dict(redact_coordinates=False)
        elif outlook is None or isinstance(outlook, Mapping):
            outlook_value = outlook
        else:
            raise TypeError("outlook must be OutlookResult, mapping, or None")
        if isinstance(decision, IssueDecision):
            decision_value = decision.as_dict()
        elif isinstance(decision, Mapping):
            decision_value = dict(decision)
        else:
            raise TypeError("decision must be IssueDecision or mapping")
        producer = _bounded_reason(producer, "producer")
        reconstruction_scope = _bounded_reason(reconstruction_scope, "reconstruction_scope")
        limits = list(limitations)
        outlook_json = canonical_json(outlook_value) if outlook_value is not None else None
        decision_json = canonical_json(decision_value)
        limitations_json = canonical_json(limits)
        identifier = str(uuid.uuid4())
        try:
            self._db.execute("BEGIN IMMEDIATE")
            for kind, (snapshot_id, payload_json) in normalized.items():
                self._db.execute(
                    "INSERT OR IGNORE INTO evidence_snapshots(id,kind,schema_version,recorded_at,payload_json) VALUES(?,?,?,?,?)",
                    (snapshot_id, kind, 1, recorded_at, payload_json),
                )
                snapshot_ids[kind] = snapshot_id
            self._db.execute(
                "INSERT INTO prediction_attempts(id,producer,attempted_at,recorded_at,service_date,direction,journey_id,target_event,target_identity_hash,input_snapshot_id,history_snapshot_id,runtime_snapshot_id,config_snapshot_id,outlook_json,decision_json,reconstruction_scope,limitations_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (identifier, producer, attempted, recorded_at, _service_date(scope["serviceDate"]),
                 scope["direction"], _text(scope["journeyId"]), scope["targetEvent"], scope["targetIdentityHash"],
                 snapshot_ids.get("inputs"), snapshot_ids.get("history"), snapshot_ids.get("runtime"),
                 snapshot_ids.get("config"), outlook_json, decision_json, reconstruction_scope, limitations_json),
            )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return identifier

    def prediction_evidence(self, *, as_of: Any) -> dict[str, Any]:
        """Export retained evidence up to a receipt-time cutoff."""
        if not isinstance(as_of, dt.datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        cutoff = as_of.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")
        tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        limitations = []
        if not {"evidence_snapshots", "prediction_attempts"} <= tables:
            return {"schemaVersion": 1, "asOf": cutoff, "snapshots": [], "attempts": [],
                    "forecasts": [], "outcomes": [], "events": [],
                    "limitations": ["evidence_tables_unavailable"]}
        snapshots = []
        for row in self._db.execute("SELECT * FROM evidence_snapshots WHERE recorded_at<=? ORDER BY recorded_at,rowid", (cutoff,)):
            snapshots.append({"id": row["id"], "kind": row["kind"], "schemaVersion": row["schema_version"],
                              "recordedAt": row["recorded_at"], "payload": json.loads(row["payload_json"])})
        attempts = []
        rows = self._db.execute("SELECT * FROM prediction_attempts WHERE recorded_at<=? ORDER BY attempted_at,rowid", (cutoff,)).fetchall()
        for row in rows:
            decision = json.loads(row["decision_json"])
            key = decision.get("opportunityKey") if isinstance(decision, Mapping) else None
            candidate_receipt = None
            if key:
                candidate_receipt = self._db.execute(
                    "SELECT id,created_at,provenance_json FROM forecasts WHERE opportunity_key=? AND journey_id IS ? "
                    "AND service_date IS ? AND direction IS ? AND target_event IS ? AND created_at<=? "
                    "ORDER BY rowid LIMIT 1",
                    (key, row["journey_id"], row["service_date"], row["direction"], row["target_event"], cutoff),
                ).fetchone()
            receipt = None
            receipt_target_hash = None
            if candidate_receipt is not None:
                try:
                    provenance = json.loads(candidate_receipt["provenance_json"] or "{}")
                    receipt_target_hash = ((provenance.get("target") or {}).get("identityHash")
                                           if isinstance(provenance, Mapping) else None)
                except (TypeError, ValueError, json.JSONDecodeError):
                    receipt_target_hash = None
                if row["target_identity_hash"] is not None and receipt_target_hash == row["target_identity_hash"]:
                    receipt = candidate_receipt
                else:
                    limitations.append("receipt_target_identity_unverified")
            existed_at_attempt = bool(receipt and receipt["created_at"] <= row["attempted_at"])
            state = ("suppressed" if not decision.get("shouldIssue") else
                     "persisted_before_attempt" if existed_at_attempt else
                     "persisted_after_attempt" if receipt else "persistence_unconfirmed")
            attempts.append({
                "attemptId": row["id"], "producer": row["producer"], "attemptedAt": row["attempted_at"],
                "recordedAt": row["recorded_at"],
                "scope": {"serviceDate": row["service_date"], "direction": row["direction"],
                          "journeyId": row["journey_id"], "targetEvent": row["target_event"],
                          "targetIdentityHash": row["target_identity_hash"]},
                "snapshotIds": {"inputs": row["input_snapshot_id"], "history": row["history_snapshot_id"],
                                "runtime": row["runtime_snapshot_id"], "config": row["config_snapshot_id"]},
                "outlook": json.loads(row["outlook_json"]) if row["outlook_json"] else None,
                "decision": decision, "reconstructionScope": row["reconstruction_scope"],
                "limitations": json.loads(row["limitations_json"]),
                "persistence": {"state": state, "receiptId": receipt["id"] if receipt else None,
                                "receiptCreatedAt": receipt["created_at"] if receipt else None,
                                "existedAtAttempt": existed_at_attempt,
                                "persistedLater": bool(receipt and not existed_at_attempt),
                                "receiptTargetIdentityHash": receipt_target_hash if receipt else None},
            })
        forecasts = [dict(row) for row in self._db.execute("SELECT * FROM forecasts WHERE created_at<=? ORDER BY created_at,rowid", (cutoff,))]
        outcomes = [dict(row) for row in self._db.execute("SELECT * FROM outcomes WHERE created_at<=? ORDER BY created_at,rowid", (cutoff,))]
        events = [dict(row) for row in self._db.execute("SELECT * FROM operational_events WHERE created_at<=? ORDER BY created_at,rowid", (cutoff,))]
        for event in events:
            if event.get("event_type") != "journal_failure":
                continue
            try:
                metadata = json.loads(event.get("metadata_json") or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                metadata = {}
            if isinstance(metadata, Mapping) and metadata.get("reason") == "prediction_evidence_capture_failed":
                limitations.append("prediction_attempt_capture_incomplete")
                break
        return {"schemaVersion": 1, "asOf": cutoff, "snapshots": snapshots, "attempts": attempts,
                "forecasts": forecasts, "outcomes": outcomes, "events": events, "limitations": limitations}

    def _migrate_schema(self) -> None:
        # Only nullable additions are allowed: existing rows remain byte-for-byte
        # untouched and decode as legacy/unknown where provenance is absent.
        migrations = {
            "record_kind": "TEXT", "forecast_eligible": "INTEGER", "abstention_reason": "TEXT",
            "issue_trigger": "TEXT", "evidence_reused": "INTEGER", "history_cutoff_date": "TEXT",
            "interval_state": "TEXT", "confidence_percent": "REAL", "source_forecast_id": "TEXT",
            "comparable_journeys": "INTEGER", "prediction_method": "TEXT", "journey_id": "TEXT",
            "prediction_state": "TEXT", "prediction_blocked_reason": "TEXT",
            "identity_evidence_state": "TEXT", "outlook_kind": "TEXT", "status_reason": "TEXT",
            "opportunity_key": "TEXT", "provenance_json": "TEXT", "trigger_causes_json": "TEXT",
        }
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(forecasts)")}
        for name, declaration in migrations.items():
            if name not in columns:
                self._db.execute(f"ALTER TABLE forecasts ADD COLUMN {name} {declaration}")
        outcome_columns = {row[1] for row in self._db.execute("PRAGMA table_info(outcomes)")}
        for name, declaration in {
            "journey_id": "TEXT", "prediction_state": "TEXT", "prediction_blocked_reason": "TEXT",
            "identity_evidence_state": "TEXT", "actual_low_at": "TEXT", "actual_high_at": "TEXT",
            "unmatched_reason": "TEXT", "transition_key": "TEXT", "target_identity_hash": "TEXT",
        }.items():
            if name not in outcome_columns:
                self._db.execute(f"ALTER TABLE outcomes ADD COLUMN {name} {declaration}")
        event_columns = {row[1] for row in self._db.execute("PRAGMA table_info(operational_events)")}
        for name, declaration in {
            "journey_id": "TEXT", "service_date": "TEXT", "direction": "TEXT", "metadata_json": "TEXT",
        }.items():
            if name not in event_columns:
                self._db.execute(f"ALTER TABLE operational_events ADD COLUMN {name} {declaration}")

    def close(self) -> None:
        self._db.close()

    @staticmethod
    def _bool(value: Any) -> Optional[int]:
        if value is None:
            return None
        if not isinstance(value, bool):
            raise ValueError("boolean field must be boolean")
        return int(value)

    def _identity_key(self, outlook: Mapping[str, Any]) -> tuple[Optional[str], str, Optional[str], str]:
        journey = _text(outlook.get("journeyId"))
        service = _service_date(outlook.get("serviceDate"))
        direction = _direction(outlook.get("direction"))
        target = _text(outlook.get("targetEvent"))
        if not service or target not in _TARGET_EVENTS:
            raise ValueError("outlook requires serviceDate and targetEvent")
        return journey, service, direction, target

    @staticmethod
    def _check_opportunity_identity(key: Optional[str], journey: Optional[str], target: str) -> None:
        if not key:
            return
        parts = key.split(":")
        if parts[0] in {"sched", "event"} and len(parts) >= 3:
            if parts[1] != (journey or "unmatched") or parts[2] != target:
                raise sqlite3.IntegrityError("opportunity key identity conflicts with outlook")
        elif parts[0] == "demand" and len(parts) >= 2 and parts[1] not in {journey, "unmatched"}:
            raise sqlite3.IntegrityError("opportunity key identity conflicts with outlook")

    def record_outlook(self, outlook: OutlookResult, decision: IssueDecision) -> dict[str, Any]:
        """Insert one immutable canonical outlook, idempotently by opportunity key."""

        # The issuance policy owns whether an opportunity should be issued.  It
        # supplies only the immutable decision metadata here; the journal still
        # validates and persists the canonical OutlookResult itself.
        if not isinstance(outlook, OutlookResult):
            raise TypeError("record_outlook requires OutlookResult")
        if not isinstance(decision, IssueDecision):
            raise TypeError("record_outlook requires IssueDecision")
        canonical = outlook.to_dict(redact_coordinates=False)
        trigger = dict(canonical.get("trigger") or {})
        trigger["primary"] = decision.primary_cause or trigger.get("primary")
        trigger["causes"] = list(decision.causes or trigger.get("causes") or [])
        trigger["opportunityKey"] = decision.opportunity_key or trigger.get("opportunityKey")
        canonical["trigger"] = trigger
        canonical["evidenceReused"] = bool(decision.evidence_reused)
        if canonical.get("evidenceAt") is None:
            canonical["evidenceAt"] = decision.evidence_at
        value = _validate_outlook(canonical)
        journey, service, direction, target = self._identity_key(value)
        trigger = value["trigger"]
        opportunity_key = trigger.get("opportunityKey")
        self._check_opportunity_identity(opportunity_key, journey, target)
        if value["evidenceReused"] and value["sourceOutlookId"] is None:
            prior = self._db.execute(
                "SELECT id FROM forecasts WHERE (record_kind='forecast' OR record_kind IS NULL) "
                "AND journey_id=? AND service_date=? AND direction IN (?,?) AND target_event=? "
                "AND issued_at<=? ORDER BY issued_at DESC,rowid DESC LIMIT 1",
                (journey, service, direction, "morning" if direction == "toSchool" else "afternoon", target, value["issuedAt"],),
            ).fetchone()
            if prior is not None:
                value["sourceOutlookId"] = prior["id"]
        identifier = value.get("outlookId") or str(uuid.uuid4())
        provenance = value["provenance"]
        calibration = provenance.get("calibration")
        model_version = calibration.get("version") if isinstance(calibration, Mapping) else None
        issued_at = value["issuedAt"]
        issued = _validated_timestamp(issued_at)
        low = _parse_timestamp(value["predictedArrivalLowAt"])
        high = _parse_timestamp(value["predictedArrivalHighAt"])
        lower_minutes = (low - issued).total_seconds() / 60.0 if low else None
        upper_minutes = (high - issued).total_seconds() / 60.0 if high else None
        candidates_json = _json_bytes({"version": 1, "items": value["candidateEstimates"]}).decode()
        provenance_json = _json_bytes(provenance).decode()
        trigger_causes_json = _json_bytes({"version": 1, "causes": trigger["causes"]}).decode()
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")
        columns = (
            "id,issued_at,fix_at,service_date,direction,target_event,model_version,estimate_minutes,"
            "lower_minutes,upper_minutes,telemetry_state,candidates_json,collection_phase,"
            "geofence_departure_observed,arrival_confirmed,predicted_arrival_at,target_latitude,"
            "target_longitude,schema_version,bus_latitude,bus_longitude,record_kind,forecast_eligible,"
            "abstention_reason,issue_trigger,evidence_reused,history_cutoff_date,interval_state,"
            "confidence_percent,source_forecast_id,comparable_journeys,prediction_method,journey_id,"
            "prediction_state,prediction_blocked_reason,identity_evidence_state,outlook_kind,status_reason,"
            "opportunity_key,provenance_json,trigger_causes_json,created_at"
        )
        row = (
            identifier, issued_at, _text(provenance.get("gps", {}).get("fixAt")) if isinstance(provenance.get("gps"), Mapping) else None,
            service, direction, target, model_version, value["estimateMinutes"], lower_minutes, upper_minutes,
            value["evidenceStatus"], candidates_json, None, None, None,
            value["predictedArrivalAt"], None, None, 3, None, None, "forecast", None, None, trigger.get("primary"),
            int(value["evidenceReused"]), _text(provenance.get("history", {}).get("cutoffDate")) if isinstance(provenance.get("history"), Mapping) else None,
            value["intervalState"], None, value["sourceOutlookId"],
            int(provenance.get("history", {}).get("comparableJourneys")) if isinstance(provenance.get("history"), Mapping) and _number(provenance["history"].get("comparableJourneys")) is not None else None,
            value["method"], journey, None, None,
            _text(provenance.get("identity", {}).get("state")) if isinstance(provenance.get("identity"), Mapping) else None,
            value["outlookKind"], value["statusReason"], opportunity_key, provenance_json, trigger_causes_json, now,
        )
        try:
            self._db.execute(
                f"INSERT INTO forecasts ({columns}) VALUES ({','.join('?' for _ in row)})", row
            )
            self._db.commit()
            return {"id": identifier, "outlookId": identifier, "inserted": True}
        except sqlite3.IntegrityError:
            self._db.rollback()
            if opportunity_key:
                existing = self._db.execute(
                    "SELECT id,journey_id,service_date,direction,target_event FROM forecasts WHERE opportunity_key=?",
                    (opportunity_key,),
                ).fetchone()
                if existing and (existing["journey_id"], existing["service_date"], _direction(existing["direction"], allow_legacy=True), existing["target_event"]) == (journey, service, direction, target):
                    return {"id": existing["id"], "outlookId": existing["id"], "inserted": False}
            raise

    def record_telemetry(self, telemetry: Mapping[str, Any], *, direction: Optional[str] = None) -> str:
        """Insert one strict canonical telemetry observation.

        ``receivedAt`` is the journal receipt order; upstream ``observedAt`` is
        retained separately in GPS provenance.  ``fixAt`` is independently
        retained for GPS ordering and may be older.
        """

        if not isinstance(telemetry, Mapping):
            raise TypeError("record_telemetry requires a canonical mapping")
        unknown = set(telemetry) - _TELEMETRY_KEYS
        if unknown:
            raise ValueError(f"unknown telemetry fields: {', '.join(sorted(unknown))}")
        value = dict(telemetry)
        if direction is not None:
            if _direction(direction) is None:
                raise ValueError("direction must be canonical toSchool/fromSchool")
            if value.get("direction") is not None and value.get("direction") != direction:
                raise ValueError("direction argument conflicts with telemetry")
            value["direction"] = direction
        if value.get("recordKind", "telemetry") != "telemetry":
            raise ValueError("recordKind must be telemetry")
        if value.get("schemaVersion") is not None:
            schema = _number(value.get("schemaVersion"))
            if schema is None or int(schema) != schema or int(schema) != 3:
                raise ValueError("schemaVersion must be 3")
        observed_timestamp = _timestamp(value.get("observedAt")) if value.get("observedAt") is not None else None
        received_timestamp = _timestamp(value.get("receivedAt")) if value.get("receivedAt") is not None else None
        # ``receivedAt`` is the journal receipt order.  If the caller does not
        # provide it, use this write's UTC instant rather than promoting an
        # upstream observation time to receipt time.
        observed_at = received_timestamp or _timestamp(dt.datetime.now(dt.timezone.utc))
        fix_at = _timestamp(value.get("fixAt")) if value.get("fixAt") is not None else None
        service_date = _service_date(value.get("serviceDate"))
        if service_date is None:
            service_date = _validated_timestamp(observed_at).astimezone(self.local_timezone).date().isoformat()
        direction = value.get("direction")
        if direction is not None and _direction(direction) is None:
            raise ValueError("direction must be canonical toSchool/fromSchool")
        direction = _direction(direction)
        target = _text(value.get("targetEvent")) if "targetEvent" in value else "geofence"
        if target not in _TARGET_EVENTS:
            raise ValueError("targetEvent is invalid")
        tz = _text(value.get("serviceTimezone")) or self.timezone_name
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("serviceTimezone is unknown") from exc
        bus_latitude = _number(value.get("busLatitude"))
        bus_longitude = _number(value.get("busLongitude"))
        if bus_latitude is not None and not -90 <= bus_latitude <= 90:
            raise ValueError("busLatitude is out of range")
        if bus_longitude is not None and not -180 <= bus_longitude <= 180:
            raise ValueError("busLongitude is out of range")
        provenance = _validate_provenance(value.get("provenance"), service_timezone=tz)
        if observed_timestamp is not None:
            gps = dict(provenance.get("gps", {}))
            if gps.get("observedAt") is not None and _timestamp(gps["observedAt"]) != observed_timestamp:
                raise ValueError("provenance gps observedAt conflicts with telemetry")
            gps["observedAt"] = observed_timestamp
            provenance["gps"] = gps
            provenance = _validate_provenance(provenance, service_timezone=tz)
        if "routeEvidenceState" in value or "quarantined" in value or "assignmentChanged" in value or "targetChanged" in value or "invalidTelemetry" in value or "incompatibleRoute" in value:
            route = dict(provenance.get("route", {}))
            identity = dict(provenance.get("identity", {}))
            lifecycle = dict(provenance.get("lifecycle", {}))
            if "routeEvidenceState" in value:
                route["state"] = value["routeEvidenceState"]
            for key in ("quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry"):
                if key in value:
                    lifecycle[key] = self._bool(value[key]) == 1
            if "incompatibleRoute" in value:
                route["incompatible"] = self._bool(value["incompatibleRoute"]) == 1
            # ``route``/``identity``/``lifecycle`` are intentionally compact;
            # validate their scalar values before persisting.
            if route:
                provenance["route"] = route
            if identity:
                provenance["identity"] = identity
            if lifecycle:
                provenance["lifecycle"] = lifecycle
            provenance = _validate_provenance(provenance, service_timezone=tz)
        identifier = str(uuid.uuid4())
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")
        columns = (
            "id,issued_at,fix_at,service_date,direction,target_event,model_version,estimate_minutes,"
            "lower_minutes,upper_minutes,telemetry_state,candidates_json,collection_phase,"
            "geofence_departure_observed,arrival_confirmed,predicted_arrival_at,target_latitude,"
            "target_longitude,schema_version,bus_latitude,bus_longitude,record_kind,forecast_eligible,"
            "abstention_reason,issue_trigger,evidence_reused,history_cutoff_date,interval_state,"
            "confidence_percent,source_forecast_id,comparable_journeys,prediction_method,journey_id,"
            "prediction_state,prediction_blocked_reason,identity_evidence_state,outlook_kind,status_reason,"
            "opportunity_key,provenance_json,trigger_causes_json,created_at"
        )
        row = (
            identifier, observed_at, fix_at, service_date, direction, target, None, None, None, None,
            _text(value.get("telemetryState")), None, _text(value.get("collectionPhase")),
            self._bool(value.get("geofenceDepartureObserved")), self._bool(value.get("arrivalConfirmed")), None,
            None, None, int(_number(value.get("schemaVersion")) or 3),
            bus_latitude, bus_longitude, "telemetry",
            None, None,
            None, None, None, None, None, None, None,
            None, _text(value.get("journeyId")), _text(value.get("predictionState")),
            _text(value.get("predictionBlockedReason")), _text(value.get("identityEvidenceState")),
            None, None, None, _json_bytes(provenance).decode(), None, now,
        )
        self._db.execute(f"INSERT INTO forecasts ({columns}) VALUES ({','.join('?' for _ in row)})", row)
        self._db.commit()
        return identifier

    def record_outcome(
        self,
        actual_at: Any,
        *,
        service_date: Optional[str] = None,
        direction: Optional[str] = None,
        target_event: str = "curb",
        source: str = "user",
        uncertainty_minutes: Optional[float] = None,
        actual_low_at: Any = None,
        actual_high_at: Any = None,
        correction_of: Optional[str] = None,
        observed_at: Any = None,
        journey_id: Optional[str] = None,
        prediction_state: Optional[str] = None,
        prediction_blocked_reason: Optional[str] = None,
        identity_evidence_state: Optional[str] = None,
        unmatched_reason: Optional[str] = None,
        transition_key: Optional[str] = None,
        target_identity_hash: Optional[str] = None,
    ) -> str:
        if source not in {"user", "gps"}:
            raise ValueError("source must be user or gps")
        target_event = _text(target_event) or "curb"
        if target_event not in _TARGET_EVENTS:
            raise ValueError("unsupported target event")
        direction = _direction(direction)
        if direction is None and _text(direction) is not None:
            raise ValueError("direction must be canonical toSchool/fromSchool")
        service_date = _service_date(service_date)
        raw_actual = _text(actual_at) or ""
        actual: Optional[str]
        if len(raw_actual) <= 8 and service_date:
            parsed_time = None
            for fmt in ("%H:%M:%S", "%H:%M"):
                try:
                    parsed_time = dt.datetime.strptime(raw_actual, fmt).time()
                    break
                except ValueError:
                    pass
            if parsed_time is not None:
                actual = dt.datetime.combine(dt.date.fromisoformat(service_date), parsed_time, self.local_timezone).astimezone(dt.timezone.utc).isoformat(timespec="seconds")
            else:
                actual = _timestamp(actual_at)
        else:
            actual = _timestamp(actual_at)
        if actual is None:
            raise ValueError("actual_at must be an aware timestamp or service-local clock")
        actual_dt = _validated_timestamp(actual)
        if service_date is None:
            service_date = actual_dt.astimezone(self.local_timezone).date().isoformat()
        if service_date != actual_dt.astimezone(self.local_timezone).date().isoformat():
            raise ValueError("service date must match actual time in configured service timezone")
        uncertainty = _number(uncertainty_minutes)
        if uncertainty_minutes is not None and (uncertainty is None or not 0 <= uncertainty <= 120):
            raise ValueError("uncertainty must be between zero and 120 minutes")
        if (actual_low_at is None) != (actual_high_at is None):
            raise ValueError("actual uncertainty requires both low and high bounds")
        low = _timestamp(actual_low_at) if actual_low_at is not None else None
        high = _timestamp(actual_high_at) if actual_high_at is not None else None
        if uncertainty is not None:
            low = (actual_dt - dt.timedelta(minutes=uncertainty)).isoformat(timespec="seconds")
            high = (actual_dt + dt.timedelta(minutes=uncertainty)).isoformat(timespec="seconds")
        if low and high and _validated_timestamp(low) > _validated_timestamp(high):
            raise ValueError("actual uncertainty bounds are inverted")
        journey_id = _text(journey_id)
        if journey_id is not None and (len(journey_id) > 128 or any(ord(char) < 0x20 or char.isspace() for char in journey_id)):
            raise ValueError("journey_id must be a bounded opaque identifier")
        if unmatched_reason is not None:
            unmatched_reason = _bounded_reason(unmatched_reason, "unmatched_reason")
        if transition_key is not None:
            transition_key = _bounded_transition_key(transition_key)
        if target_identity_hash is not None and not re.fullmatch(r"[a-f0-9]{64}", target_identity_hash):
            raise ValueError("target_identity_hash must be a canonical SHA-256 digest")
        if journey_id is None or service_date is None or direction is None:
            unmatched_reason = unmatched_reason or "missing_identity"
        for field_name, field_value in (
            ("prediction_state", prediction_state),
            ("prediction_blocked_reason", prediction_blocked_reason),
            ("identity_evidence_state", identity_evidence_state),
        ):
            if field_value is not None:
                _bounded_reason(field_value, field_name)
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")
        if correction_of:
            prior = self._db.execute("SELECT * FROM outcomes WHERE id=?", (correction_of,)).fetchone()
            if not prior or (_direction(prior["direction"], allow_legacy=True), prior["service_date"], prior["target_event"], prior["journey_id"]) != (direction, service_date, target_event, journey_id):
                raise ValueError("correction_of must identify an outcome with the exact same identity")
            if self._db.execute("SELECT 1 FROM outcomes WHERE correction_of=? LIMIT 1", (correction_of,)).fetchone():
                raise ValueError("correction_of must identify the current terminal outcome")
        if self._adjudications.is_excluded(journey_id, service_date, direction, actual):
            identity_evidence_state = "invalid"
            prediction_state = prediction_state or "blocked"
            prediction_blocked_reason = prediction_blocked_reason or "identity_adjudicated_invalid"
        identifier = str(uuid.uuid4())
        columns = (
            "id,observed_at,service_date,direction,target_event,actual_at,source,uncertainty_minutes,correction_of,"
            "journey_id,prediction_state,prediction_blocked_reason,identity_evidence_state,actual_low_at,actual_high_at,"
            "unmatched_reason,transition_key,target_identity_hash,created_at"
        )
        row = (
            identifier, _timestamp(observed_at) if observed_at is not None else now, service_date, direction, target_event,
            actual, source, uncertainty, _text(correction_of), journey_id, _text(prediction_state),
            _text(prediction_blocked_reason), _text(identity_evidence_state), low, high, unmatched_reason,
            transition_key, target_identity_hash, now,
        )
        self._db.execute(f"INSERT INTO outcomes ({columns}) VALUES ({','.join('?' for _ in row)})", row)
        self._db.commit()
        return identifier

    def record_transition_outcome(
        self,
        actual_at: Any,
        *,
        service_date: Optional[str],
        direction: str,
        target_event: str,
        journey_id: str,
        uncertainty_minutes: Optional[float] = None,
        actual_low_at: Any = None,
        actual_high_at: Any = None,
        observed_at: Any = None,
        prediction_state: Optional[str] = None,
        prediction_blocked_reason: Optional[str] = None,
        identity_evidence_state: Optional[str] = None,
        target_identity_hash: Optional[str] = None,
    ) -> str:
        """Append one automatic event transition, idempotently.

        The identity deliberately includes the journey, service date, canonical
        direction, and target event.  A sticky detector may call this method on
        every observation after a transition; the earliest effective automatic
        row (or a human correction terminal for that exact identity) is reused.
        Raw duplicate rows are never updated or removed.
        """
        canonical_direction = _direction(direction)
        if canonical_direction is None:
            raise ValueError("direction must be canonical toSchool/fromSchool")
        canonical_date = _service_date(service_date)
        journey = _text(journey_id)
        event = _text(target_event)
        if not journey or not canonical_date or event not in _TARGET_EVENTS:
            raise ValueError("transition outcome requires exact journey identity and target event")
        transition_key = _transition_key(journey, canonical_date, canonical_direction, event)
        existing = self._effective_transition_row(
            transition_key, journey_id=journey, service_date=canonical_date,
            direction=canonical_direction, target_event=event,
        )
        if existing is not None:
            return str(existing["id"])
        return self.record_outcome(
            actual_at,
            service_date=canonical_date,
            direction=canonical_direction,
            target_event=event,
            source="gps",
            uncertainty_minutes=uncertainty_minutes,
            actual_low_at=actual_low_at,
            actual_high_at=actual_high_at,
            observed_at=observed_at,
            journey_id=journey,
            prediction_state=prediction_state,
            prediction_blocked_reason=prediction_blocked_reason,
            identity_evidence_state=identity_evidence_state,
            transition_key=transition_key,
            target_identity_hash=target_identity_hash,
        )

    def _effective_transition_row(
        self,
        transition_key: str,
        *,
        journey_id: Optional[str] = None,
        service_date: Optional[str] = None,
        direction: Optional[str] = None,
        target_event: Optional[str] = None,
    ) -> Optional[sqlite3.Row]:
        rows = self._db.execute(
            "SELECT * FROM outcomes WHERE transition_key=? ORDER BY rowid", (transition_key,)
        ).fetchall()
        identity = rows[0] if rows else None
        if identity is None and all(value is not None for value in (journey_id, service_date, direction, target_event)):
            identity = {"journey_id": journey_id, "service_date": service_date, "direction": direction, "target_event": target_event}
        if identity is None:
            return None
        # Corrections are allowed to predate this lookup and historically did
        # not carry the new transition_key column.  Resolve the exact chain by
        # identity, never by date or target alone.
        all_rows = self._db.execute(
            "SELECT * FROM outcomes WHERE journey_id=? AND service_date=? "
            "AND direction IN (?,?) AND target_event=? ORDER BY rowid",
            (identity["journey_id"], identity["service_date"], identity["direction"],
             "morning" if identity["direction"] == "toSchool" else "afternoon", identity["target_event"]),
        ).fetchall()
        referenced = {row["correction_of"] for row in all_rows if row["correction_of"]}
        terminals: list[sqlite3.Row] = [row for row in all_rows if row["id"] not in referenced]
        human = [row for row in terminals if row["source"] == "user"]
        if human:
            return human[-1]
        automatic = [row for row in terminals if row["source"] == "gps"]
        return automatic[0] if automatic else terminals[0] if terminals else (rows[0] if rows else None)

    def record_event(
        self,
        event_type: str,
        *,
        occurred_at: Any = None,
        journey_id: Optional[str] = None,
        service_date: Optional[str] = None,
        direction: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> str:
        if event_type not in _EVENT_TYPES:
            raise ValueError("unsupported operational event type")
        if direction is not None and _direction(direction) is None:
            raise ValueError("direction must be canonical toSchool/fromSchool")
        service_date = _service_date(service_date)
        metadata_value = _validate_metadata(metadata)
        identifier = str(uuid.uuid4())
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")
        occurred = _timestamp(occurred_at) or now
        self._db.execute(
            "INSERT INTO operational_events (id,occurred_at,event_type,detail,journey_id,service_date,direction,metadata_json,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (identifier, occurred, event_type, None, _text(journey_id), service_date, _direction(direction), _json_bytes(metadata_value).decode(), now),
        )
        self._db.commit()
        return identifier

    def _storage_row(self, row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["direction"] = _direction(result.get("direction"), allow_legacy=True)
        try:
            encoded_candidates = json.loads(result.pop("candidates_json")) if result.get("candidates_json") else []
            if isinstance(encoded_candidates, Mapping):
                if set(encoded_candidates) != {"version", "items"} or encoded_candidates.get("version") != 1:
                    raise ValueError("unsupported candidate JSON version")
                encoded_candidates = encoded_candidates["items"]
            result["candidates"] = _validate_candidates(encoded_candidates)
        except (TypeError, ValueError, json.JSONDecodeError):
            result["candidates"] = []
        try:
            decoded_provenance = json.loads(result.pop("provenance_json")) if result.get("provenance_json") else {}
            result["provenance"] = _validate_provenance(decoded_provenance)
        except (TypeError, ValueError, json.JSONDecodeError):
            result["provenance"] = {}
        try:
            encoded_causes = json.loads(result.pop("trigger_causes_json")) if result.get("trigger_causes_json") else []
            if isinstance(encoded_causes, Mapping):
                if set(encoded_causes) != {"version", "causes"} or encoded_causes.get("version") != 1:
                    raise ValueError("unsupported trigger JSON version")
                encoded_causes = encoded_causes["causes"]
            result["trigger_causes"] = _validate_trigger({"causes": encoded_causes}).get("causes", []) if isinstance(encoded_causes, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            result["trigger_causes"] = []
        return result

    def _outlook_dict(self, row: sqlite3.Row, *, now: Optional[dt.datetime] = None,
                      max_age_seconds: float = 180.0, expired_reason: Optional[str] = None) -> dict[str, Any]:
        item = self._storage_row(row)
        provenance = item.get("provenance") or {}
        # Journal rows are owner-only and may retain source coordinates for
        # audit.  Every outward current-view payload redacts them recursively.
        provenance_view = json.loads(json.dumps(provenance, separators=(",", ":"), sort_keys=True))
        def redact_coordinates(value: Any) -> Any:
            if isinstance(value, dict):
                return {key: (None if key in {"sourceLatitude", "sourceLongitude"} else redact_coordinates(item)) for key, item in value.items()}
            if isinstance(value, list):
                return [redact_coordinates(item) for item in value]
            return value
        provenance_view = redact_coordinates(provenance_view)
        provenance_view["coordinatesRedacted"] = True
        calibration = provenance.get("calibration") or {"state": "legacy_unknown", "version": None, "nominalCoveragePercent": None, "cohort": None}
        candidates = item.get("candidates") or []
        issued = _validated_timestamp(item["issued_at"])
        current_state = "current"
        aged_evidence = False
        point_display = True
        method = item.get("prediction_method") or "none"
        now_utc = None
        if now is not None:
            if now.tzinfo is None or now.utcoffset() is None:
                raise ValueError("now must include a timezone")
            now_utc = now.astimezone(dt.timezone.utc)

        def abs_at(minutes: Any) -> Optional[str]:
            number = _number(minutes)
            return (issued + dt.timedelta(minutes=number)).isoformat(timespec="seconds") if number is not None else None

        low = abs_at(item.get("lower_minutes"))
        high = abs_at(item.get("upper_minutes"))
        arrival_edge = _parse_timestamp(item.get("predicted_arrival_at"))

        def expire(reason: str) -> None:
            nonlocal current_state, expired_reason, aged_evidence
            if (reason == "evidence_expired" and now_utc is not None and issued <= now_utc
                    and method in {"route_traffic_current", "route_traffic_conditional", "route_history_current",
                                   "remaining_journey_historical", "historical_arrival_baseline"}):
                # Age qualifies an immutable estimate; it does not erase its
                # original arrival clock or manufacture a new source fix.
                aged_evidence = True
                return
            current_state = "expired"
            expired_reason = expired_reason or reason

        if now_utc is not None:
            if method == "historical_arrival_baseline":
                valid_until = _parse_timestamp((provenance.get("remainingJourney") or {}).get("validUntil"))
                if valid_until is not None and now_utc >= valid_until:
                    expire("historical_planning_window_ended")
                if (now_utc-issued).total_seconds() < 0 or (now_utc-issued).total_seconds() >= 600:
                    expire("evidence_expired")
            # Traffic has two independent clocks.  A fresh response does not
            # make an old source fix current, and vice versa.
            if method in {"traffic_adjusted_route", "google_traffic", "origin_google_traffic", "traffic_plus_stop_dwell", "route_traffic_current", "route_traffic_conditional"}:
                traffic = provenance.get("traffic") or {}
                traffic_times = (
                    (_parse_timestamp(traffic.get("fetchedAt")),)
                        if method in {"route_traffic_conditional", "remaining_journey_historical"}
                    else (
                        _parse_timestamp(traffic.get("fetchedAt")),
                        _parse_timestamp((provenance.get("gps") or {}).get("fixAt"))
                        if method == "route_traffic_current"
                        else _parse_timestamp(traffic.get("sourceFixAt")),
                    )
                )
                allowed_age = (
                    900 if method == "origin_google_traffic" and traffic.get("state") == "aged_stationary"
                    else 360 if traffic.get("state") == "aged_moving"
                    else max_age_seconds
                )
                if traffic.get("phase") == "predeparture_forecast":
                    forecast_age = future_traffic_max_age_seconds(traffic, now_utc)
                    if forecast_age is None:
                        expire("future_traffic_departure_elapsed")
                    else:
                        allowed_age = forecast_age
                    if not 0 <= (now_utc - issued).total_seconds() < 600:
                        expire("evidence_expired")
                if any(stamp is None or (now_utc - stamp).total_seconds() < 0 for stamp in traffic_times):
                    expire("traffic_clock_invalid")
                elif any((now_utc - stamp).total_seconds() > allowed_age for stamp in traffic_times if stamp is not None):
                    expire("evidence_expired")
            elif method in {"movement_adjusted_route", "cold_start_movement", "historical_route"}:
                gps = provenance.get("gps") or {}
                anchor = _parse_timestamp(gps.get("fixAt")) or _parse_timestamp(item.get("fix_at"))
                if anchor is not None:
                    age = (now_utc - anchor).total_seconds()
                    if age < 0 or age > max_age_seconds:
                        expire("evidence_expired")

            variant = item.get("outlook_kind") or ("point_forecast" if item.get("estimate_minutes") is not None else "insufficient_evidence")
            if variant == "bounds_only":
                high_edge = _parse_timestamp(high)
            elif variant in {"point_forecast", "declared_schedule"}:
                high_edge = _parse_timestamp(high) or arrival_edge
            else:
                high_edge = None
            if high_edge is not None and now_utc >= high_edge:
                expire("schedule_passed" if variant == "declared_schedule" else "forecast_window_passed")
        if expired_reason:
            current_state = "expired"
        if now_utc is not None and arrival_edge is not None and current_state == "current" and now_utc >= arrival_edge:
            point_display = False
        exclusion = provenance.get("exclusionReasons")
        if not isinstance(exclusion, list):
            exclusion = sorted({code for candidate in candidates for code in (candidate.get("reasonCodes") or [])})
        trigger = {
            "primary": item.get("issue_trigger"),
            "causes": item.get("trigger_causes") or ([item["issue_trigger"]] if item.get("issue_trigger") else []),
            "opportunityKey": item.get("opportunity_key"),
        }
        output = {
            "schemaVersion": int(item.get("schema_version") or 1),
            "outlookId": item.get("id"), "recordKind": "forecast", "outlookKind": item.get("outlook_kind") or ("point_forecast" if item.get("estimate_minutes") is not None else "insufficient_evidence"),
            "serviceDate": item.get("service_date"), "serviceTimezone": provenance.get("serviceTimezone") or self.timezone_name,
            "direction": item.get("direction"), "journeyId": item.get("journey_id"), "targetEvent": item.get("target_event") or "geofence",
            "issuedAt": _timestamp(item.get("issued_at")), "evidenceAt": provenance.get("evidenceAt"), "currentState": current_state,
            "estimateMinutes": item.get("estimate_minutes") if current_state == "current" and point_display else None,
            "predictedArrivalAt": _timestamp(item.get("predicted_arrival_at")) if current_state == "current" and point_display else None,
            "predictedArrivalLowAt": low if current_state == "current" else None,
            "predictedArrivalHighAt": high if current_state == "current" else None,
            "method": method, "evidenceStatus": "limited" if aged_evidence else provenance.get("evidenceStatus") or item.get("telemetry_state") or "not_applicable",
            "statusReason": expired_reason or item.get("status_reason") or "legacy_unknown",
            "confidencePercent": None, "intervalState": item.get("interval_state"), "calibration": calibration,
            "candidateEstimates": candidates if current_state == "current" else [{**candidate, "estimateMinutes": None, "arrivalAt": None, "lowAt": None, "highAt": None} for candidate in candidates],
            "exclusionReasons": exclusion, "provenance": provenance_view, "trigger": trigger,
            "sourceOutlookId": item.get("source_forecast_id"), "evidenceReused": bool(item.get("evidence_reused")),
            "retrospective": bool(provenance.get("retrospective", False)),
        }
        # Legacy rows remain readable, but are clearly unknown rather than
        # promoted to current schema/provenance claims.
        if output["schemaVersion"] < 3 and not item.get("provenance"):
            output["statusReason"] = expired_reason or "legacy_unknown_provenance"
            output["evidenceStatus"] = "not_applicable"
            output["calibration"] = {"state": "legacy_unknown", "version": None, "nominalCoveragePercent": None, "cohort": None}
        return output

    def latest_gps_fix(self, direction: Optional[str] = None, *, service_date: Optional[str] = None,
                       journey_id: Optional[str] = None, target_event: Optional[str] = None) -> Optional[dict[str, Any]]:
        clauses = ["record_kind='telemetry'", "fix_at IS NOT NULL", "bus_latitude IS NOT NULL", "bus_longitude IS NOT NULL", "LOWER(COALESCE(telemetry_state,'')) IN ('fresh','current','')", "LOWER(COALESCE(identity_evidence_state,'')) NOT IN ('invalid','mismatch','mismatched','missing','quarantined')"]
        params: list[Any] = []
        if direction is not None:
            normalized = _direction(direction, allow_legacy=True)
            if normalized is None:
                raise ValueError("direction must be canonical")
            clauses.append("direction IN (?,?)"); params.extend((normalized, "morning" if normalized == "toSchool" else "afternoon"))
        if service_date is not None:
            normalized_date = _service_date(service_date)
            if normalized_date is None:
                raise ValueError("service_date must be a nonempty ISO calendar date")
            clauses.append("service_date=?"); params.append(normalized_date)
        if journey_id is not None:
            journey = _text(journey_id)
            if journey is None:
                raise ValueError("journey_id must be nonempty when supplied")
            clauses.append("journey_id=?"); params.append(journey)
        if target_event is not None:
            target = _text(target_event)
            if target not in _TARGET_EVENTS:
                raise ValueError("target_event is invalid")
            clauses.append("target_event=?"); params.append(target)
        row = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts WHERE " + " AND ".join(clauses) + " ORDER BY fix_at DESC, issued_at DESC, rowid DESC LIMIT 1", params
        ).fetchone()
        return self._storage_row(row) if row else None

    def latest_received_observation(self, direction: Optional[str] = None, *, service_date: Optional[str] = None,
                                    journey_id: Optional[str] = None, target_event: Optional[str] = None) -> Optional[dict[str, Any]]:
        clauses = ["record_kind='telemetry'"]
        params: list[Any] = []
        if direction is not None:
            normalized = _direction(direction, allow_legacy=True)
            if normalized is None:
                raise ValueError("direction must be canonical")
            clauses.append("direction IN (?,?)"); params.extend((normalized, "morning" if normalized == "toSchool" else "afternoon"))
        if service_date is not None:
            normalized_date = _service_date(service_date)
            if normalized_date is None:
                raise ValueError("service_date must be a nonempty ISO calendar date")
            clauses.append("service_date=?"); params.append(normalized_date)
        if journey_id is not None:
            journey = _text(journey_id)
            if journey is None:
                raise ValueError("journey_id must be nonempty when supplied")
            clauses.append("journey_id=?"); params.append(journey)
        if target_event is not None:
            target = _text(target_event)
            if target not in _TARGET_EVENTS:
                raise ValueError("target_event is invalid")
            clauses.append("target_event=?"); params.append(target)
        row = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts WHERE " + " AND ".join(clauses) + " ORDER BY issued_at DESC, rowid DESC LIMIT 1", params
        ).fetchone()
        return self._storage_row(row) if row else None

    def _adverse_observation(self, observation: Mapping[str, Any], *, route_current: bool = False) -> bool:
        provenance = observation.get("provenance") or {}
        gps = provenance.get("gps") or {}
        identity_evidence = provenance.get("identity") or {}
        state = str(observation.get("telemetry_state") or gps.get("state") or "").casefold()
        identity = str(observation.get("identity_evidence_state") or identity_evidence.get("state") or "").casefold()
        prediction = str(observation.get("prediction_state") or "").casefold()
        blocked_reason = str(observation.get("prediction_blocked_reason") or "").casefold()
        legacy_baseline_only = route_current and blocked_reason in {
            "insufficient_route_baseline", "awaiting_route_credible_fixes"
        }
        if state not in {"fresh", "current", ""} or identity in {"invalid", "mismatched", "missing", "quarantined"} or (prediction in {"blocked", "invalid"} and not legacy_baseline_only):
            return True
        if observation.get("arrival_confirmed") or observation.get("collection_phase") == "post_arrival_tail":
            return True
        route = provenance.get("route") or {}
        lifecycle = provenance.get("lifecycle") or {}
        return bool(route.get("incompatible") or str(route.get("state", "")).casefold() in {"incompatible", "ambiguous"} or lifecycle.get("quarantined") or lifecycle.get("assignmentChanged") or lifecycle.get("targetChanged") or lifecycle.get("invalidTelemetry"))

    def _newer_adverse_evidence(self, row: sqlite3.Row, outlook: Mapping[str, Any]) -> bool:
        method = outlook.get("method")
        if method in {"historical_arrival_baseline", "none"}:
            return False
        if method == "declared_schedule":
            baseline = (outlook.get("provenance") or {}).get("baseline") or {}
            if baseline.get("vehicleEvidenceUsed") is False and baseline.get("applicability"):
                return False
        # Telemetry is journey-scoped evidence; do not hide a newer adverse
        # geofence observation merely because the selected outlook targets curb
        # (or another paired event).
        # Once adverse evidence has arrived, a later fresh heartbeat cannot
        # resurrect this immutable vehicle-derived outlook.  Scan every
        # newer receipt rather than looking only at the latest GPS/fix row.
        direction = outlook.get("direction")
        observations = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts WHERE record_kind='telemetry' AND journey_id=? AND service_date=? AND direction IN (?,?) AND (issued_at>? OR (issued_at=? AND rowid>?)) ORDER BY issued_at,rowid",
            (outlook.get("journeyId"), outlook.get("serviceDate"), direction, "morning" if direction == "toSchool" else "afternoon", row["issued_at"], row["issued_at"], row["_rowid"]),
        )
        for observation_row in observations:
            observation = self._storage_row(observation_row)
            if method in {"route_traffic_conditional", "remaining_journey_historical"}:
                identity = str(observation.get("identity_evidence_state") or "").casefold()
                if identity in {"invalid", "mismatched", "quarantined"} or any(
                    observation.get(key) for key in ("assignment_changed", "target_changed", "arrival_confirmed")
                ):
                    return True
                continue
            if self._adverse_observation(observation, route_current=method in {"route_traffic_current", "route_history_current"}):
                return True
        events = self._db.execute(
            "SELECT rowid AS _rowid, * FROM operational_events WHERE journey_id=? AND service_date=? AND direction IN (?,?) AND occurred_at>=? ORDER BY occurred_at,created_at,rowid",
            (outlook.get("journeyId"), outlook.get("serviceDate"), outlook.get("direction"), "morning" if outlook.get("direction") == "toSchool" else "afternoon", row["issued_at"]),
        )
        for event in events:
            event_receipt = event["created_at"] or event["occurred_at"]
            outlook_receipt = row["created_at"] or row["issued_at"]
            if (event["occurred_at"], event_receipt, event["_rowid"]) <= (row["issued_at"], outlook_receipt, row["_rowid"]):
                continue
            try:
                metadata = json.loads(event["metadata_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                metadata = {}
            if event["event_type"] in {"collection_ended", "arrival_unconfirmed"} or any(metadata.get(name) for name in ("quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry", "incompatibleRoute", "arrivalConfirmed")):
                return True
        # A later forecast can itself record a provider invalidation even when
        # no telemetry receipt was persisted for that poll.  Only explicit
        # freshness/spatial/lifecycle reasons invalidate an older traffic
        # outlook; ordinary lack of calibration does not.
        later_forecasts = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts WHERE record_kind='forecast' AND journey_id=? AND service_date=? AND direction IN (?,?) AND target_event=? AND (issued_at>? OR (issued_at=? AND rowid>?)) ORDER BY issued_at,rowid",
            (outlook.get("journeyId"), outlook.get("serviceDate"), direction, "morning" if direction == "toSchool" else "afternoon", outlook.get("targetEvent"), row["issued_at"], row["issued_at"], row["_rowid"]),
        )
        invalidating = {"gps_not_fresh", "traffic_stale", "traffic_spatially_incompatible", "traffic_fix_incompatible", "traffic_arrival_elapsed", "assignment_target_invalidated", "identity_untrusted", "prediction_quarantined", "lifecycle_invalidated"}
        for later in later_forecasts:
            later_item = self._storage_row(later)
            if later_item.get("outlook_kind") == "observed_arrival" or later_item.get("prediction_method") == "observed_arrival" or later_item.get("arrival_confirmed"):
                return True
            if later_item.get("outlook_kind") == "overdue_arrival_unknown":
                return True
            later_traffic = (later_item.get("provenance") or {}).get("traffic") or {}
            if later_traffic.get("disposition") in {"excluded", "unavailable"} and invalidating.intersection(later_traffic.get("reasonCodes") or ()):
                return True
        return False

    @staticmethod
    def _hard_source_reason(outlook: Mapping[str, Any], *, retain_uncertain_source: bool) -> Optional[str]:
        provenance = outlook.get("provenance") or {}
        identity = provenance.get("identity") or {}
        lifecycle = provenance.get("lifecycle") or {}
        require_fresh = not retain_uncertain_source and outlook.get("method") not in {
            "route_traffic_conditional", "remaining_journey_historical", "historical_arrival_baseline"
        }
        invalid_identity = {"invalid", "mismatch", "mismatched", "quarantined"}
        if require_fresh:
            invalid_identity.add("missing")
        if str(identity.get("state") or "").casefold() in invalid_identity:
            return "identity_invalidated"
        hard_lifecycle: tuple[str, ...] = ("quarantined", "assignmentChanged", "targetChanged", "arrivalConfirmed")
        if require_fresh:
            hard_lifecycle += ("invalidTelemetry",)
        if any(lifecycle.get(key) for key in hard_lifecycle):
            return "lifecycle_invalidated"
        return None

    @staticmethod
    def _hard_observation_reason(observation: Mapping[str, Any], method: Optional[str], *, retain_uncertain_source: bool) -> Optional[str]:
        require_fresh = not retain_uncertain_source and method not in {
            "route_traffic_conditional", "remaining_journey_historical", "historical_arrival_baseline"
        }
        invalid_identity = {"invalid", "mismatch", "mismatched", "quarantined"}
        if require_fresh:
            invalid_identity.add("missing")
        if str(observation.get("identity_evidence_state") or "").casefold() in invalid_identity:
            return "identity_invalidated"
        observation_lifecycle: tuple[str, ...] = ("assignment_changed", "target_changed", "arrival_confirmed")
        if require_fresh:
            observation_lifecycle += ("invalid_telemetry",)
        if any(observation.get(key) for key in observation_lifecycle):
            return "lifecycle_invalidated"
        lifecycle = (observation.get("provenance") or {}).get("lifecycle") or {}
        lifecycle_keys: tuple[str, ...] = ("quarantined", "assignmentChanged", "targetChanged", "arrivalConfirmed")
        if require_fresh:
            lifecycle_keys += ("invalidTelemetry",)
        if any(lifecycle.get(key) for key in lifecycle_keys):
            return "lifecycle_invalidated"
        state = str(observation.get("telemetry_state") or "").casefold()
        if state == "quarantined" or require_fresh and state == "invalid":
            return "invalid_telemetry"
        prediction = str(observation.get("prediction_state") or "").casefold()
        if prediction in {"blocked", "invalid", "quarantined"}:
            reason = str(observation.get("prediction_blocked_reason") or "").casefold()
            # A baseline-only block cannot revoke core route evidence. An
            # explicit invalid/quarantined state still can.
            route_baseline_only = (
                prediction == "blocked" and method in _ROUTE_BASELINE_METHODS
                and reason in {"insufficient_route_baseline", "awaiting_route_credible_fixes"}
            )
            if not route_baseline_only and reason not in {
                "route_deviation", "sustained_route_deviation", "no_current_fix",
                # A retryable source request failure is a missing fix, not
                # adverse evidence; it must not erase the last estimate.
                "source_unavailable",
                "gps_stale", "traffic_stale", "spatially_incompatible"
            }:
                return "prediction_quarantined"
        return None

    @staticmethod
    def _hard_event_reason(event: sqlite3.Row, *, retain_uncertain_source: bool) -> Optional[str]:
        try:
            metadata = json.loads(event["metadata_json"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            metadata = {}
        if ((not retain_uncertain_source and event["event_type"] in {"collection_ended", "arrival_unconfirmed"})
                or metadata.get("reason") in {"cancelled", "canceled", "no_service", "assignment_changed", "target_changed"}
                or any(metadata.get(key) for key in ("quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry", "arrivalConfirmed"))):
            return "terminal_lifecycle"
        return None

    @staticmethod
    def _hard_forecast_reason(item: Mapping[str, Any]) -> Optional[str]:
        if item.get("outlook_kind") in {"observed_arrival", "no_service"} or item.get("prediction_method") == "observed_arrival" or item.get("arrival_confirmed"):
            return "terminal_lifecycle"
        traffic = (item.get("provenance") or {}).get("traffic") or {}
        hard_provider_reasons = {"identity_untrusted", "prediction_quarantined", "assignment_target_invalidated", "lifecycle_invalidated", "provider_invalidated", "traffic_evidence_invalid"}
        if traffic.get("disposition") in {"excluded", "unavailable"} and hard_provider_reasons.intersection(traffic.get("reasonCodes") or ()):
            return "provider_invalidated"
        return None

    def _hard_newer_evidence(self, row: sqlite3.Row, outlook: Mapping[str, Any], *, retain_uncertain_source: bool = False) -> Optional[str]:
        """Return a safety reason that suppresses last-known traffic entirely."""
        source_reason = self._hard_source_reason(outlook, retain_uncertain_source=retain_uncertain_source)
        if source_reason:
            return source_reason
        direction = outlook.get("direction")
        observations = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts WHERE record_kind='telemetry' AND journey_id=? AND service_date=? AND direction IN (?,?) AND (issued_at>? OR (issued_at=? AND rowid>?)) ORDER BY issued_at,rowid",
            (outlook.get("journeyId"), outlook.get("serviceDate"), direction, "morning" if direction == "toSchool" else "afternoon", row["issued_at"], row["issued_at"], row["_rowid"]),
        )
        for observation_row in observations:
            reason = self._hard_observation_reason(self._storage_row(observation_row), outlook.get("method"), retain_uncertain_source=retain_uncertain_source)
            if reason:
                return reason
        events = self._db.execute(
            "SELECT * FROM operational_events WHERE journey_id=? AND service_date=? AND direction IN (?,?) AND occurred_at>=? ORDER BY occurred_at,created_at,rowid",
            (outlook.get("journeyId"), outlook.get("serviceDate"), direction, "morning" if direction == "toSchool" else "afternoon", row["issued_at"]),
        )
        for event in events:
            reason = self._hard_event_reason(event, retain_uncertain_source=retain_uncertain_source)
            if reason:
                return reason
        later_forecasts = self._db.execute(
            "SELECT * FROM forecasts WHERE record_kind='forecast' AND journey_id=? AND service_date=? AND direction IN (?,?) AND target_event=? AND (issued_at>? OR (issued_at=? AND rowid>?)) ORDER BY issued_at,rowid",
            (outlook.get("journeyId"), outlook.get("serviceDate"), direction, "morning" if direction == "toSchool" else "afternoon", outlook.get("targetEvent"), row["issued_at"], row["issued_at"], row["_rowid"]),
        )
        for later in later_forecasts:
            reason = self._hard_forecast_reason(self._storage_row(later))
            if reason:
                return reason
        return None

    def _retention_invalidations(self, journey_id: str, service_date: str, direction: str, target_event: str) -> _RetentionInvalidations:
        """Summarize hard boundaries once when retention scans older outlooks."""
        latest_observation: Optional[tuple[str, int]] = None
        latest_route_observation: Optional[tuple[str, int]] = None
        latest_forecast: Optional[tuple[str, int]] = None
        latest_event: Optional[str] = None
        legacy = "morning" if direction == "toSchool" else "afternoon"
        rows = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts WHERE journey_id=? AND service_date=? AND direction IN (?,?) "
            "AND (record_kind='telemetry' OR (record_kind='forecast' AND target_event=?)) ORDER BY issued_at,rowid",
            (journey_id, service_date, direction, legacy, target_event),
        )
        for row in rows:
            item = self._storage_row(row)
            order = (row["issued_at"], row["_rowid"])
            if row["record_kind"] == "telemetry":
                if self._hard_observation_reason(item, "none", retain_uncertain_source=True):
                    latest_observation = order
                if self._hard_observation_reason(item, "route_history_current", retain_uncertain_source=True):
                    latest_route_observation = order
            elif self._hard_forecast_reason(item):
                latest_forecast = order
        events = self._db.execute(
            "SELECT * FROM operational_events WHERE journey_id=? AND service_date=? AND direction IN (?,?) ORDER BY occurred_at,created_at,rowid",
            (journey_id, service_date, direction, legacy),
        )
        for event in events:
            if self._hard_event_reason(event, retain_uncertain_source=True):
                latest_event = event["occurred_at"]
        return _RetentionInvalidations(latest_observation, latest_route_observation, latest_forecast, latest_event)

    def _soft_newer_reason(self, row: sqlite3.Row, outlook: Mapping[str, Any]) -> Optional[str]:
        direction = outlook.get("direction")
        observations = self._db.execute(
            "SELECT * FROM forecasts WHERE record_kind='telemetry' AND journey_id=? AND service_date=? AND direction IN (?,?) AND (issued_at>? OR (issued_at=? AND rowid>?)) ORDER BY issued_at,rowid",
            (outlook.get("journeyId"), outlook.get("serviceDate"), direction, "morning" if direction == "toSchool" else "afternoon", row["issued_at"], row["issued_at"], row["_rowid"]),
        )
        for item in observations:
            state = str(item["telemetry_state"] or "").casefold()
            if state in {"stale", "unknown"}:
                return "gps_stale" if state == "stale" else "no_current_fix"
            if state == "no_current_fix":
                return "no_current_fix"
            route = (self._storage_row(item).get("provenance") or {}).get("route") or {}
            if route.get("incompatible") or str(route.get("state") or "").casefold() in {"incompatible", "ambiguous", "deviating", "deviation"}:
                return "route_deviation"
            prediction_reason = str(item["prediction_blocked_reason"] or "").casefold()
            if prediction_reason in {"route_deviation", "sustained_route_deviation"}:
                return "route_deviation"
            if str(item["prediction_state"] or "").casefold() in {"blocked", "quarantined"}:
                return "no_current_fix"
        later = self._db.execute(
            "SELECT * FROM forecasts WHERE record_kind='forecast' AND journey_id=? AND service_date=? AND direction IN (?,?) AND target_event=? AND (issued_at>? OR (issued_at=? AND rowid>?)) ORDER BY issued_at,rowid",
            (outlook.get("journeyId"), outlook.get("serviceDate"), direction, "morning" if direction == "toSchool" else "afternoon", outlook.get("targetEvent"), row["issued_at"], row["issued_at"], row["_rowid"]),
        )
        for item in later:
            later_item = self._storage_row(item)
            if later_item.get("outlook_kind") == "overdue_arrival_unknown":
                return "arrival_unknown"
            traffic = later_item.get("provenance", {}).get("traffic", {})
            reasons = set(traffic.get("reasonCodes") or ())
            if "traffic_spatially_incompatible" in reasons or "traffic_fix_incompatible" in reasons:
                return "spatially_incompatible"
            if "traffic_stale" in reasons:
                return "traffic_stale"
        return None

    def latest_collector_attempt_at(self, journey_id: str, service_date: str, direction: str) -> Optional[dt.datetime]:
        """When the live collector last evaluated this journey, issued or not."""
        try:
            row = self._db.execute(
                "SELECT MAX(attempted_at) FROM prediction_attempts WHERE journey_id=? AND service_date=? AND direction=? "
                "AND (producer='tracker' OR producer LIKE 'tracker\\_%' ESCAPE '\\')",
                (journey_id, service_date, direction),
            ).fetchone()
        except sqlite3.OperationalError:
            return None  # an older read-only journal without the attempts table
        return dt.datetime.fromisoformat(row[0]) if row and row[0] else None

    def latest_current_outlook(
        self,
        journey_id: str,
        service_date: str,
        direction: str,
        target_event: str,
        now: Optional[dt.datetime] = None,
        max_age_seconds: float = 180.0,
    ) -> Optional[dict[str, Any]]:
        if not journey_id or not _service_date(service_date) or _direction(direction) is None or target_event not in _TARGET_EVENTS:
            raise ValueError("latest_current_outlook requires exact nonempty journey/date/canonical direction/target")
        if not math.isfinite(max_age_seconds) or max_age_seconds < 0:
            raise ValueError("max_age_seconds must be a non-negative finite number")
        current = now or dt.datetime.now(dt.timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now must include a timezone")
        canonical_direction = _direction(direction)
        legacy_direction = "morning" if canonical_direction == "toSchool" else "afternoon"
        row = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts WHERE (record_kind='forecast' OR record_kind IS NULL) AND journey_id=? AND service_date=? AND direction IN (?,?) AND target_event=? ORDER BY issued_at DESC,rowid DESC LIMIT 1",
            (journey_id, _service_date(service_date), canonical_direction, legacy_direction, target_event),
        ).fetchone()
        if row is None:
            return None
        # Identity adjudication is a live boundary and does not mutate rows.
        if self._adjudications.is_excluded(journey_id, service_date, direction, row["issued_at"]):
            return None
        preliminary = self._outlook_dict(row, now=None)
        # A forecast can carry an explicit route/identity/lifecycle rejection
        # even when the subsequent telemetry write failed.  Vehicle-derived
        # rows are invalid immediately; independent baselines are handled by
        # their own applicability and remain available.
        method = preliminary.get("method")
        baseline = (preliminary.get("provenance") or {}).get("baseline") or {}
        vehicle_derived = method not in {"historical_arrival_baseline", "none"} and not (method == "declared_schedule" and baseline.get("vehicleEvidenceUsed") is False and baseline.get("applicability"))
        if vehicle_derived:
            provenance = preliminary.get("provenance") or {}
            identity = provenance.get("identity") or {}
            route = provenance.get("route") or {}
            lifecycle = provenance.get("lifecycle") or {}
            if str(identity.get("state") or "").casefold() in {"invalid", "mismatched", "missing", "quarantined"} or str(route.get("state") or "").casefold() in {"incompatible", "ambiguous"} or route.get("incompatible") or any(lifecycle.get(key) for key in ("quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry")):
                return None
        if self._newer_adverse_evidence(row, preliminary):
            return None
        return self._outlook_dict(row, now=current, max_age_seconds=max_age_seconds)

    def current_eta_result(
        self, journey_id: str, service_date: str, direction: str, target_event: str,
        now: Optional[dt.datetime] = None, max_age_seconds: float = 180.0,
    ) -> Optional[dict[str, Any]]:
        """Return the last emitted exact-scope outlook, with read-time expiry."""
        if not journey_id or not _service_date(service_date) or _direction(direction) is None or target_event not in _TARGET_EVENTS:
            raise ValueError("current_eta_result requires exact nonempty journey/date/canonical direction/target")
        current = now or dt.datetime.now(dt.timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now must include a timezone")
        canonical = _direction(direction)
        legacy = "morning" if canonical == "toSchool" else "afternoon"
        rows = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts WHERE (record_kind='forecast' OR record_kind IS NULL) AND journey_id=? AND service_date=? AND direction IN (?,?) AND target_event=? ORDER BY issued_at DESC,rowid DESC",
            (journey_id, _service_date(service_date), canonical, legacy, target_event),
        )
        current_outlook: Optional[dict[str, Any]] = None
        google: Optional[dict[str, Any]] = None
        found = False
        for index, row in enumerate(rows):
            found = True
            stored = self._storage_row(row)
            stored_traffic = (stored.get("provenance") or {}).get("traffic") or {}
            raw_candidates = [c for c in stored.get("candidates", []) if c.get("name") == "google_traffic" and c.get("arrivalAt")]
            has_google = (stored.get("prediction_method") == "google_traffic" or raw_candidates) and stored_traffic.get("disposition") == "used" and stored_traffic.get("requestDepartureAt") and stored_traffic.get("durationSeconds") is not None
            # Only the newest outlook and first retained Google candidate can
            # affect this envelope. Checking every intervening historical row
            # rescanned newer evidence quadratically without changing output.
            if index != 0 and not has_google:
                continue
            excluded = self._adjudications.is_excluded(journey_id, service_date, direction, row["issued_at"])
            if excluded:
                if has_google:
                    # An excluded newest candidate is an absolute boundary;
                    # an older accepted provider response cannot replace it.
                    break
                continue
            outlook = self._outlook_dict(row, now=current, max_age_seconds=max_age_seconds)
            # Safety invalidation applies to every vehicle-derived row, not
            # only rows carrying a retained Google candidate.  Otherwise an
            # identity/lifecycle-invalid ordinary forecast could become the
            # envelope's current outlook while suppressing older evidence.
            hard_reason = self._hard_newer_evidence(row, outlook)
            if index == 0:
                invalidation = hard_reason or (
                    "newer_adverse_evidence" if self._newer_adverse_evidence(row, outlook) else None
                )
                current_outlook = (
                    self._outlook_dict(row, now=current, max_age_seconds=max_age_seconds,
                                       expired_reason=invalidation)
                    if invalidation else outlook
                )
            if has_google:
                google = {"row": row, "stored": stored, "outlook": outlook, "traffic": stored_traffic, "hardReason": hard_reason}
                break
        if not found:
            return None
        last_known = None
        if google is not None:
            item = google
            outlook, stored, traffic = item["outlook"], item["stored"], item["traffic"]
            raw_candidates = [c for c in stored.get("candidates", []) if c.get("name") == "google_traffic" and c.get("arrivalAt")]
            arrival = raw_candidates[0].get("arrivalAt") if raw_candidates else stored.get("predicted_arrival_at")
            # A current Google/adjusted row is the current projection, not a
            # duplicate last-known projection. This must return before building
            # the immutable fallback object.
            newer_adverse = self._newer_adverse_evidence(item["row"], outlook)
            if outlook.get("currentState") == "current" and not newer_adverse:
                last_known = None
            else:
                reason = self._soft_newer_reason(item["row"], outlook) if newer_adverse else None
                if reason is None and outlook.get("currentState") != "current":
                    traffic_age = _parse_timestamp(traffic.get("fetchedAt"))
                    fix_age = _parse_timestamp(traffic.get("sourceFixAt"))
                    if traffic_age is not None and (current - traffic_age).total_seconds() > max_age_seconds:
                        reason = "traffic_stale"
                    elif fix_age is not None and (current - fix_age).total_seconds() > max_age_seconds:
                        reason = "gps_stale"
                reason = reason or outlook.get("statusReason") or "last_known_google_estimate"
                if item["hardReason"]:
                    return {"scope": {"journeyId": journey_id, "serviceDate": _service_date(service_date), "direction": canonical, "targetEvent": target_event}, "currentOutlook": current_outlook, "lastKnownGoogleEstimate": None}
                arrival_view = _timestamp(arrival) if arrival else None
                last_known = {
                    "recordKind": "lastKnownGoogleEstimate", "method": "google_traffic",
                    "arrivalAt": arrival_view, "issuedAt": outlook.get("issuedAt"),
                    "requestDepartureAt": traffic.get("requestDepartureAt"), "fetchedAt": traffic.get("fetchedAt"),
                    "sourceFixAt": traffic.get("sourceFixAt"), "evidenceAgeSeconds": (
                        (current - (_parse_timestamp(traffic.get("sourceFixAt")) or current)).total_seconds()
                    ), "state": reason, "reason": reason, "targetEvent": target_event,
                }
                if arrival_view and current >= _validated_timestamp(arrival_view):
                    last_known["state"] = "overdue"; last_known["reason"] = "arrival_unknown"
        return {"scope": {"journeyId": journey_id, "serviceDate": _service_date(service_date), "direction": canonical, "targetEvent": target_event}, "currentOutlook": current_outlook, "lastKnownGoogleEstimate": last_known}

    def last_useful_eta(
        self, journey_id: str, service_date: str, direction: str,
        target_event: str = "geofence", *, now: Optional[dt.datetime] = None,
        target_identity_hash: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Retain the last useful exact-trip clocks when current inputs pause.

        This is a read-only view of the original forecast. It cannot carry an
        estimate across service days, assignment changes or a known outcome.
        """
        canonical = _direction(direction)
        if not journey_id or not _service_date(service_date) or canonical is None or target_event not in _TARGET_EVENTS:
            raise ValueError("last_useful_eta requires exact journey/date/direction/target")
        current = now or dt.datetime.now(dt.timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now must include a timezone")
        if current.astimezone(self.local_timezone).date().isoformat() != service_date:
            return None
        rows = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts WHERE record_kind='forecast' AND journey_id=? AND service_date=? AND direction IN (?,?) AND target_event=? ORDER BY issued_at DESC,rowid DESC",
            (journey_id, service_date, canonical, "morning" if canonical == "toSchool" else "afternoon", target_event),
        )
        invalidations: Optional[_RetentionInvalidations] = None
        for index, row in enumerate(rows):
            original = self._outlook_dict(row)
            if original.get("outlookKind") in {"observed_arrival", "no_service"}:
                return None
            if self._adjudications.is_excluded(journey_id, service_date, canonical, row["issued_at"]):
                continue
            if index == 0:
                # Keep the common one-candidate path to a short indexed read.
                if self._hard_newer_evidence(row, original, retain_uncertain_source=True):
                    return None
            else:
                if invalidations is None:
                    invalidations = self._retention_invalidations(journey_id, service_date, canonical, target_event)
                if (self._hard_source_reason(original, retain_uncertain_source=True)
                        or invalidations.blocks(row, original["method"])):
                    return None
            if target_identity_hash and ((original.get("provenance") or {}).get("target") or {}).get("identityHash") != target_identity_hash:
                continue
            if not any(original.get(key) for key in ("predictedArrivalAt", "predictedArrivalLowAt", "predictedArrivalHighAt")):
                continue
            if _validated_timestamp(original["issuedAt"]) > current:
                continue
            view = self._outlook_dict(row, now=current)
            original.update(currentState=view["currentState"], evidenceStatus="limited",
                            evidenceReused=True, statusReason="last_useful_estimate")
            return original
        return None

    def outlook_by_id(
        self,
        outlook_id: str,
        *,
        now: Optional[dt.datetime] = None,
        max_age_seconds: float = 180.0,
    ) -> Optional[dict[str, Any]]:
        """Read exactly one issued outlook without current-selection filtering."""

        identifier = _text(outlook_id)
        if identifier is None:
            raise ValueError("outlook_id must be nonempty")
        if not math.isfinite(max_age_seconds) or max_age_seconds < 0:
            raise ValueError("max_age_seconds must be a non-negative finite number")
        current = now or dt.datetime.now(dt.timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now must include a timezone")
        row = self._db.execute(
            "SELECT rowid AS _rowid, * FROM forecasts "
            "WHERE id=? AND (record_kind='forecast' OR record_kind IS NULL)",
            (identifier,),
        ).fetchone()
        return self._outlook_dict(row, now=current, max_age_seconds=max_age_seconds) if row else None

    def outcomes(self, direction: Optional[str] = None) -> list[dict[str, Any]]:
        if direction is not None and _direction(direction, allow_legacy=True) is None:
            raise ValueError("direction must be canonical")
        if direction is None:
            rows = self._db.execute("SELECT * FROM outcomes ORDER BY rowid")
        else:
            rows = self._db.execute("SELECT * FROM outcomes WHERE direction=? OR direction=? ORDER BY rowid", (_direction(direction, allow_legacy=True), direction))
        result = []
        for row in rows:
            item = dict(row)
            item["direction"] = _direction(item.get("direction"), allow_legacy=True)
            result.append(item)
        return result

    def _effective_outcomes(self) -> tuple[list[dict[str, Any]], int]:
        rows = self.outcomes()
        referenced = {row["correction_of"] for row in rows if row.get("correction_of")}
        grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        unscoped: list[dict[str, Any]] = []
        for row in rows:
            identity = (row.get("journey_id"), row.get("service_date"), row.get("direction"), row.get("target_event"))
            if any(not part for part in identity):
                unscoped.append(row)
            else:
                grouped.setdefault(identity, []).append(row)
        effective: list[dict[str, Any]] = list(unscoped)
        duplicate_count = 0
        corrected_count = 0
        for identity, values in grouped.items():
            terminals = [row for row in values if row["id"] not in referenced]
            if not terminals:
                # A malformed/incomplete correction chain is retained as the
                # earliest evidence rather than disappearing at read time.
                terminals = values[:1]
            humans = [row for row in terminals if row.get("source") == "user"]
            if humans:
                winner = humans[-1]
            else:
                automatic = [row for row in terminals if row.get("source") == "gps"]
                winner = automatic[0] if automatic else terminals[0]
            effective.append(winner)
            corrected_count += sum(1 for row in values if row["id"] in referenced)
            duplicate_count += max(0, len(terminals) - 1)
        effective.sort(key=lambda row: row.get("created_at") or "")
        self._last_outcome_diagnostics = {
            "duplicateTransitions": duplicate_count,
            "correctedOutcomes": corrected_count,
            "rawOutcomes": len(rows),
            "effectiveOutcomes": len(effective),
        }
        unmatched = sum(
            1 for row in effective
            if row.get("unmatched_reason") or not (
                row.get("journey_id") and row.get("service_date") and
                row.get("direction") and row.get("target_event")
            )
        )
        return effective, unmatched

    def _matched_transition_fix(self, item: Mapping[str, Any]) -> bool:
        """Corroborate a legacy GPS departure with its exact journaled fix."""
        actual = _parse_timestamp(item.get("actual_at"))
        rows = self._db.execute(
            "SELECT fix_at,provenance_json FROM forecasts WHERE journey_id=? AND service_date=? "
            "AND direction=? AND record_kind='telemetry' AND telemetry_state='fresh' "
            "AND identity_evidence_state='matched'",
            (item.get("journey_id"), item.get("service_date"), item.get("direction")),
        )
        for row in rows:
            if actual is None or _parse_timestamp(row["fix_at"]) != actual:
                continue
            try:
                lifecycle = (json.loads(row["provenance_json"] or "{}") or {}).get("lifecycle") or {}
            except (TypeError, ValueError, AttributeError):
                continue
            if not any(lifecycle.get(key) for key in ("quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry")):
                return True
        return False

    def confirmed_transition_outcome(self, journey_id: str, service_date: str, direction: str,
                                     target_event: str) -> Optional[dict[str, Any]]:
        """Read a corrected exact-scope pickup arrival or departure.

        Terminal state alone is not evidence. Correction chains and current
        identity adjudications remain authoritative for either transition.
        """
        if (not journey_id or not _service_date(service_date) or _direction(direction) is None
                or target_event not in {"geofence", "departure"}):
            raise ValueError("Transition requires exact journey/date/direction and event")
        outcomes, _ = self._effective_outcomes()
        for item in reversed(outcomes):
            if (item.get("journey_id") == journey_id and item.get("service_date") == service_date
                    and item.get("direction") == direction and item.get("target_event") == target_event
                    and item.get("identity_evidence_state") not in {"invalid", "mismatch", "mismatched", "quarantined"}
                    and not item.get("unmatched_reason")
                    and not self._adjudications.is_excluded(journey_id, service_date, direction, item.get("actual_at"))):
                if (target_event == "departure" and item.get("source") == "gps"
                        and item.get("identity_evidence_state") != "matched"
                        and not self._matched_transition_fix(item)):
                    continue
                return item
        return None

    def confirmed_arrival_outcome(self, journey_id: str, service_date: str, direction: str) -> Optional[dict[str, Any]]:
        """Read a corrected, identity-validated near-stop arrival without scoring."""
        return self.confirmed_transition_outcome(journey_id, service_date, direction, "geofence")

    def outcome_diagnostics(self) -> dict[str, int]:
        """Return append-only effective-outcome resolution diagnostics."""

        self._effective_outcomes()
        return dict(getattr(self, "_last_outcome_diagnostics", {}))

    @staticmethod
    def _interval_relation(low: Optional[dt.datetime], high: Optional[dt.datetime], actual_low: Optional[dt.datetime], actual_high: Optional[dt.datetime]) -> Optional[str]:
        if not low or not high or not actual_low or not actual_high:
            return None
        if low <= actual_low and high >= actual_high:
            return "covered"
        if max(low, actual_low) <= min(high, actual_high):
            return "possible"
        return "missed"

    def _metric(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        if not rows:
            return {"forecasts": 0, "journeys": 0, "meanSignedErrorMinutes": None, "meanAbsoluteErrorMinutes": None, "meanJourneyP90AbsoluteError": None, "coveragePercent": None, "coverageCounts": {"covered": 0, "possible": 0, "missed": 0}, "meanIntervalWidthMinutes": None, "meanErrorBandLowMinutes": None, "meanErrorBandHighMinutes": None}
        by_journey: dict[tuple[str, Optional[str]], list[dict[str, Any]]] = {}
        for row in rows:
            by_journey.setdefault((row["journey"], row.get("serviceDate")), []).append(row)
        per_journey: list[dict[str, Any]] = []
        for (journey, service_date), values in by_journey.items():
            point_values = [value for value in values if value.get("point", True)]
            errors = [value["signed"] for value in point_values]
            absolute = [abs(value) for value in errors]
            intervals = [value for value in values if value.get("coverage") is not None]
            per_journey.append({
                "journeyId": journey,
                "serviceDate": service_date,
                "forecasts": len(values),
                "meanSignedErrorMinutes": statistics.mean(errors) if errors else None,
                "meanAbsoluteErrorMinutes": statistics.mean(absolute) if absolute else None,
                "p90AbsoluteErrorMinutes": _quantile(absolute, 0.9) if absolute else None,
                "coveragePercent": (sum(1 for value in intervals if value["coverage"] == "covered") / len(intervals) * 100) if intervals else None,
                "coverageCounts": {state: sum(1 for value in intervals if value["coverage"] == state) for state in ("covered", "possible", "missed")},
                "meanIntervalWidthMinutes": statistics.mean([value["width"] for value in values if value.get("width") is not None]) if any(value.get("width") is not None for value in values) else None,
                "meanErrorBandLowMinutes": statistics.mean([value["signedLow"] for value in point_values if value.get("signedLow") is not None]) if any(value.get("signedLow") is not None for value in point_values) else None,
                "meanErrorBandHighMinutes": statistics.mean([value["signedHigh"] for value in point_values if value.get("signedHigh") is not None]) if any(value.get("signedHigh") is not None for value in point_values) else None,
            })
        def mean(key: str) -> Optional[float]:
            values = [item[key] for item in per_journey if item.get(key) is not None]
            return statistics.mean(values) if values else None
        coverage_counts = {state: sum(item["coverageCounts"].get(state, 0) for item in per_journey) for state in ("covered", "possible", "missed")}
        return {
            "forecasts": len(rows), "journeys": len(per_journey),
            "meanSignedErrorMinutes": mean("meanSignedErrorMinutes"),
            "meanAbsoluteErrorMinutes": mean("meanAbsoluteErrorMinutes"),
            "meanJourneyP90AbsoluteError": mean("p90AbsoluteErrorMinutes"),
            "coveragePercent": mean("coveragePercent"), "meanIntervalWidthMinutes": mean("meanIntervalWidthMinutes"),
            "meanErrorBandLowMinutes": mean("meanErrorBandLowMinutes"), "meanErrorBandHighMinutes": mean("meanErrorBandHighMinutes"),
            "coverageCounts": coverage_counts,
            "perJourney": per_journey,
        }

    def _score_rows(self) -> tuple[dict[str, list[dict[str, Any]]], int, int]:
        outcomes, unmatched = self._effective_outcomes()
        unmatched += self._db.execute(
            "SELECT COUNT(*) FROM forecasts WHERE (record_kind='forecast' OR record_kind IS NULL) AND (journey_id IS NULL OR service_date IS NULL OR direction IS NULL OR target_event IS NULL)"
        ).fetchone()[0]
        groups: dict[str, list[dict[str, Any]]] = {}
        scored = 0
        for outcome in outcomes:
            identity = (outcome.get("journey_id"), outcome.get("service_date"), outcome.get("direction"), outcome.get("target_event"))
            if any(not part for part in identity) or outcome.get("identity_evidence_state") == "invalid":
                continue
            if self._adjudications.is_excluded(*identity[:3], outcome.get("actual_at")):
                continue
            forecasts = self._db.execute(
                "SELECT * FROM forecasts WHERE (record_kind='forecast' OR record_kind IS NULL) AND journey_id=? AND service_date=? AND direction IN (?,?) AND target_event=? AND issued_at<? ORDER BY issued_at,rowid",
                (identity[0], identity[1], identity[2], "morning" if identity[2] == "toSchool" else "afternoon", identity[3], outcome["actual_at"]),
            )
            actual = _validated_timestamp(outcome["actual_at"])
            actual_low = _parse_timestamp(outcome.get("actual_low_at")) or actual
            actual_high = _parse_timestamp(outcome.get("actual_high_at")) or actual
            for forecast in forecasts:
                if forecast["identity_evidence_state"] == "invalid" or self._adjudications.is_excluded(forecast["journey_id"], forecast["service_date"], forecast["direction"], forecast["issued_at"]):
                    continue
                if forecast["outlook_kind"] in {"no_service", "insufficient_evidence", "overdue_arrival_unknown", "observed_arrival"}:
                    continue
                issued = _validated_timestamp(forecast["issued_at"])
                method = forecast["prediction_method"] or "none"
                key = "declared_schedule" if method == "declared_schedule" else ("historical_arrival_baseline" if method == "historical_arrival_baseline" else method)
                if forecast["interval_state"] == "waiting_at_preceding_stop":
                    key = f"{key}:waiting_at_preceding_stop"
                if method == "declared_schedule" and forecast["predicted_arrival_at"]:
                    scheduled_at = _validated_timestamp(forecast["predicted_arrival_at"])
                    schedule_error = (scheduled_at - actual).total_seconds() / 60.0
                    uncertainty_low_error = (scheduled_at - actual_high).total_seconds() / 60.0 if actual_high else schedule_error
                    uncertainty_high_error = (scheduled_at - actual_low).total_seconds() / 60.0 if actual_low else schedule_error
                    groups.setdefault("declared_schedule", []).append({"journey": identity[0], "serviceDate": identity[1], "point": True, "coverage": None, "width": None, "signed": schedule_error, "signedLow": uncertainty_low_error, "signedHigh": uncertainty_high_error})
                    scored += 1
                    continue
                if forecast["estimate_minutes"] is None:
                    # Bounds-only evidence is scored for interval behavior only.
                    low = issued + dt.timedelta(minutes=forecast["lower_minutes"]) if forecast["lower_minutes"] is not None else None
                    high = issued + dt.timedelta(minutes=forecast["upper_minutes"]) if forecast["upper_minutes"] is not None else None
                    relation = self._interval_relation(low, high, actual_low, actual_high)
                    if relation is None:
                        continue
                    groups.setdefault(f"{key}:bounds", []).append({"journey": identity[0], "serviceDate": identity[1], "point": False, "coverage": relation, "width": (high - low).total_seconds() / 60 if low and high else None, "signed": 0.0})
                    scored += 1
                    continue
                remaining = (actual - issued).total_seconds() / 60
                error = float(forecast["estimate_minutes"]) - remaining
                low = issued + dt.timedelta(minutes=forecast["lower_minutes"]) if forecast["lower_minutes"] is not None else None
                high = issued + dt.timedelta(minutes=forecast["upper_minutes"]) if forecast["upper_minutes"] is not None else None
                signed_low = ((issued + dt.timedelta(minutes=float(forecast["estimate_minutes"])) - actual_high).total_seconds() / 60.0) if actual_high else error
                signed_high = ((issued + dt.timedelta(minutes=float(forecast["estimate_minutes"])) - actual_low).total_seconds() / 60.0) if actual_low else error
                groups.setdefault(key, []).append({"journey": identity[0], "serviceDate": identity[1], "point": True, "coverage": self._interval_relation(low, high, actual_low, actual_high), "width": (high - low).total_seconds() / 60 if low and high else None, "signed": error, "signedLow": signed_low, "signedHigh": signed_high})
                scored += 1
        return groups, scored, unmatched

    def _scheduled_availability(self) -> dict[str, Any]:
        expected: set[str] = set()
        for event in self._db.execute("SELECT * FROM operational_events WHERE event_type='collection_started'"):
            if not event["journey_id"] or not event["service_date"] or not event["direction"]:
                continue
            ended = self._db.execute(
                "SELECT occurred_at FROM operational_events WHERE event_type='collection_ended' AND journey_id=? AND service_date=? AND direction=? AND occurred_at>=? ORDER BY occurred_at LIMIT 1",
                (event["journey_id"], event["service_date"], event["direction"], event["occurred_at"]),
            ).fetchone()
            if not ended:
                continue
            start = _validated_timestamp(event["occurred_at"]); finish = _validated_timestamp(ended[0])
            cursor = start.replace(second=0, microsecond=0)
            while cursor <= finish:
                expected.add(f"sched:{event['journey_id']}:geofence:{int(cursor.timestamp() // 60)}")
                cursor += dt.timedelta(minutes=1)
        rows = self._db.execute("SELECT DISTINCT opportunity_key,outlook_kind,estimate_minutes FROM forecasts WHERE record_kind='forecast' AND opportunity_key LIKE 'sched:%'").fetchall()
        issued = {row[0] for row in rows}
        status_count = len(issued & expected)
        numeric_count = sum(1 for row in rows if row[0] in expected and ((row[1] == "point_forecast" and row[2] is not None) or row[1] == "bounds_only"))
        return {
            "expectedScheduledOpportunities": len(expected), "returnedStatusOpportunities": status_count,
            "numericForecastOpportunities": numeric_count,
            "statusAvailabilityPercent": status_count / len(expected) * 100 if expected else None,
            "numericForecastAvailabilityPercent": numeric_count / len(expected) * 100 if expected else None,
        }

    def score(self) -> dict[str, Any]:
        groups, scored, unmatched = self._score_rows()
        schedule_groups = {name: rows for name, rows in groups.items() if name == "declared_schedule"}
        waiting_groups = {name: rows for name, rows in groups.items() if ":waiting_at_preceding_stop" in name}
        forecast_groups = {name: rows for name, rows in groups.items()
                           if name != "declared_schedule" and name not in waiting_groups}
        def aggregate(selected: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
            rows = [row for values in selected.values() for row in values]
            return self._metric(rows)
        lifecycle = {
            "collectionWindows": self._db.execute("SELECT COUNT(*) FROM operational_events WHERE event_type='collection_started'").fetchone()[0],
            "incompleteWindows": self._db.execute("SELECT COUNT(*) FROM operational_events WHERE event_type='collection_started' AND NOT EXISTS (SELECT 1 FROM operational_events ended WHERE ended.event_type='collection_ended' AND ended.journey_id=operational_events.journey_id AND ended.service_date=operational_events.service_date AND ended.direction=operational_events.direction AND ended.occurred_at>=operational_events.occurred_at)").fetchone()[0],
            "arrivalUnconfirmed": self._db.execute("SELECT COUNT(*) FROM operational_events WHERE event_type='arrival_unconfirmed'").fetchone()[0],
        }
        return {
            "forecasts": scored, "unmatchedEvidence": unmatched, "weighting": "equal_journey_service_day",
            "byMethod": {name: self._metric(rows) for name, rows in sorted(groups.items())},
            "forecastBaseline": aggregate(forecast_groups), "scheduleBaseline": aggregate(schedule_groups),
            "precedingStopWait": aggregate(waiting_groups),
            "availability": self._scheduled_availability(), "lifecycle": lifecycle,
            "outcomeDiagnostics": self.outcome_diagnostics(),
        }

    def identity_anomaly_summary(self) -> dict[str, Any]:
        summary = self._adjudications.summary()
        return {"records": summary["records"], "invalid": summary["invalid"], "identityAnomalies": summary["identityAnomalies"]}

    def curb_adjustment(self, direction: str, service_date: str) -> Optional[dict[str, float]]:
        """Pair geofence and curb outcomes by exact journey identity and date."""

        normalized = _direction(direction, allow_legacy=True)
        if normalized is None:
            raise ValueError("direction must be canonical")
        service_day = _service_date(service_date)
        if service_day is None:
            raise ValueError("serviceDate must be an ISO calendar date")
        day = dt.date.fromisoformat(service_day)
        effective, _ = self._effective_outcomes()
        keyed: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for outcome in effective:
            journey = outcome.get("journey_id")
            if not journey or outcome.get("direction") != normalized or not outcome.get("service_date"):
                continue
            if self._adjudications.is_excluded(journey, outcome["service_date"], normalized, outcome.get("actual_at")):
                continue
            prior = dt.date.fromisoformat(outcome["service_date"])
            if 0 < (day - prior).days <= 90:
                keyed[(journey, outcome["service_date"], normalized, outcome["target_event"])] = outcome
        offsets: list[tuple[float, float]] = []
        for (journey, date, direct, event), curb in keyed.items():
            if event != "curb":
                continue
            geofence = keyed.get((journey, date, direct, "geofence"))
            if not geofence:
                continue
            offset = (_validated_timestamp(curb["actual_at"]) - _validated_timestamp(geofence["actual_at"])).total_seconds() / 60
            if 0 <= offset <= 20:
                uncertainty = max(
                    0.0,
                    _number(curb.get("uncertainty_minutes")) or 0.0,
                    _number(geofence.get("uncertainty_minutes")) or 0.0,
                )
                offsets.append((offset, uncertainty))
        if len(offsets) < 3:
            return None
        return {
            "days": len(offsets), "median": statistics.median(value[0] for value in offsets),
            "low": max(0.0, min(value[0] - value[1] for value in offsets)),
            "high": max(value[0] + value[1] for value in offsets),
        }


def _quantile(values: Iterable[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower, upper = math.floor(position), math.ceil(position)
    return ordered[lower] if lower == upper else ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def main() -> int:
    parser = argparse.ArgumentParser(description="Score the private outlook journal.")
    parser.add_argument("path", type=Path)
    parser.add_argument("--score", action="store_true")
    args = parser.parse_args()
    journal = Journal(args.path)
    try:
        if args.score:
            print(json.dumps(journal.score(), sort_keys=True))
        else:
            parser.error("provide --score")
    finally:
        journal.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
