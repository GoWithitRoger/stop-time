"""Private, versioned snapshots for point-in-time prediction decisions.

This module only serializes already-loaded inputs. It never reads provider
responses, credentials, account data, or history files.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import marshal
import platform
import sys
from dataclasses import dataclass
from functools import lru_cache
from collections.abc import Mapping
from typing import Any


_SNAPSHOT_KEYS = {
    "inputs": {"capturedAt", "sample", "selectedRoute", "trafficEvidence", "evaluation", "decisionInputs"},
    "history": {"capturedAt", "localTimezone", "historyHorizonDays", "completedRuns", "trainingPoints", "normalizedInputSha256"},
    "runtime": {"capturedAt", "releaseId", "sourceRevision", "dirtySourcePaths", "releaseMetadataState",
                "sourceArtifacts", "sourceArtifactState",
                "pythonImplementation", "pythonVersion", "optimization", "loadedCodeBindings", "loadedCodeBindingState"},
    "config": {"capturedAt", "effective"},
}

_SAMPLE_KEYS = frozenset({
    "serviceDate", "direction", "route_label", "run_label", "tripType", "targetStopTime",
    "targetLatitude", "targetLongitude", "originLatitude", "originLongitude", "originStopTime",
    "_targetIdentity", "targetIdentityHash", "busLatitude", "busLongitude", "gpsLastUpdate",
    "observedAt", "gpsAgeSeconds", "telemetryState", "identityEvidenceState", "invalidTelemetry",
    "assignmentChanged", "targetChanged", "quarantined", "arrivalConfirmed", "geofenceDepartureObserved",
    "straightLineMiles", "trendEtaMinutes", "trafficEtaMinutes", "trafficRoadMiles", "trafficAgeSeconds",
    "trafficRequestDepartureAt", "trafficFetchedAt", "trafficSourceFixAt", "trafficSourceLatitude",
    "trafficSourceLongitude", "trafficDurationSeconds", "trafficProvider", "trafficMethod",
    "trafficDestinationIdentity", "trafficDisposition", "_routeTrafficProvenance", "_routeEstimateProvenance",
    "_predepartureHistory", "routeEvidenceState", "routeStage", "routeProgressState", "routeProgressEvidence",
    "routeProgressMiles", "routeProgressCompatible", "learnedStopPositionBeforeTarget", "learnedStopEvidenceState",
    "learnedStopMedianDwellSeconds", "routeBaselineJourneys", "routeDistanceMiles", "departureBaselineJourneys",
    "typicalDepartureTime", "departureWindowStart", "departureWindowEnd", "observedDepartureAt",
    "predictionState", "predictionBlockedReason", "outlookStatusReason", "collectionPhase", "alertCodes",
    "newAlertCodes", "predictionEligible",
})

# Sources hashed into new runtime evidence (paths relative to the project root).
_RUNTIME_SOURCES = (
    "stoptime/evidence.py", "stoptime/attempts.py", "stoptime/forecasting.py",
    "stoptime/eta_policy.py", "stoptime/history.py", "stoptime/tracker.py",
    "stoptime/journal.py", "stoptime/predeparture_service.py", "stoptime/predeparture.py",
    "stoptime/route_plan.py", "stoptime/route_acquisition.py", "stoptime/route_traffic.py",
    "stoptime/route_matching.py", "stoptime/remaining_journey.py", "stoptime/route_learning.py",
    "stoptime/telemetry.py", "stoptime/clock.py", "stoptime/watch.py",
    "stoptime/watch_cycles.py", "stoptime/watch_state.py", "stoptime/sample.py",
    "stoptime/outcomes.py", "stoptime/collection_lifecycle.py", "stoptime/service_gate.py",
    "stoptime/trips.py", "stoptime/history_csv.py",
)
_ACCEPTED_SOURCES = _RUNTIME_SOURCES


@dataclass(frozen=True)
class NormalizedSnapshot:
    kind: str
    snapshot_id: str
    payload_json: str


def _json_value(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("snapshot timestamps must be timezone-aware")
        return value.astimezone(dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("snapshot keys must be strings")
            lowered = key.casefold()
            if any(term in lowered for term in ("password", "credential", "apikey", "token", "authorization", "headers", "rawresponse")):
                raise ValueError("snapshot contains a prohibited credential or raw response field")
            result[key] = _json_value(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("snapshot numbers must be finite")
        return value
    raise ValueError(f"unsupported snapshot value: {type(value).__name__}")


def canonical_json(value: Any, *, maximum_bytes: int = 8_000_000) -> str:
    result = json.dumps(_json_value(value), ensure_ascii=True, separators=(",", ":"), sort_keys=True, allow_nan=False)
    if len(result.encode("utf-8")) > maximum_bytes:
        raise ValueError("evidence payload exceeds its size limit")
    return result


def normalize_snapshot(kind: str, payload: Mapping[str, Any]) -> tuple[str, str]:
    if isinstance(payload, NormalizedSnapshot):
        if payload.kind != kind:
            raise ValueError("cached evidence snapshot kind mismatch")
        return payload.snapshot_id, payload.payload_json
    if kind not in _SNAPSHOT_KEYS:
        raise ValueError("unsupported evidence snapshot kind")
    if not isinstance(payload, Mapping) or set(payload) - _SNAPSHOT_KEYS[kind]:
        raise ValueError("evidence snapshot contains unknown fields")
    normalized = dict(payload)
    if kind == "inputs":
        sample = normalized.get("sample")
        if sample is not None:
            if not isinstance(sample, Mapping):
                raise ValueError("input sample must be an object")
            # Samples are selected through a fixed feature allowlist; runtime-only
            # account and observed vehicle identifiers never enter the snapshot.
            normalized["sample"] = {key: sample[key] for key in _SAMPLE_KEYS if key in sample}
        decision_inputs = normalized.get("decisionInputs")
        if decision_inputs is not None:
            allowed = {"watch", "previousObservation", "providerEvidenceId", "previousProviderEvidenceId",
                       "alertCauses", "distanceMiles", "targetClock", "curbAdjustment",
                       "optionalTrafficScenarioUsed", "journeyId"}
            if not isinstance(decision_inputs, Mapping) or set(decision_inputs) - allowed:
                raise ValueError("decision inputs contain unknown fields")
            adjustment = decision_inputs.get("curbAdjustment")
            if adjustment is not None and (not isinstance(adjustment, Mapping) or
                    set(adjustment) - {"days", "median", "low", "high"}):
                raise ValueError("curb adjustment contains unknown fields")
    elif kind == "config":
        effective = normalized.get("effective")
        allowed = {"trafficEnabled", "trafficMaxAgeSeconds", "trafficMaxRequests",
                   "pollIntervalSeconds", "localTimezone", "optionalTrafficScenarioUsed"}
        if effective is not None and (not isinstance(effective, Mapping) or set(effective) - allowed):
            raise ValueError("effective configuration contains unknown fields")
    elif kind == "runtime":
        if normalized.get("releaseMetadataState", "unavailable") not in {"matched", "unavailable", "malformed"}:
            raise ValueError("runtime release metadata state is invalid")
        artifacts = normalized.get("sourceArtifacts", [])
        if not isinstance(artifacts, list):
            raise ValueError("runtime source artifacts must be a list")
        for artifact in artifacts:
            if not isinstance(artifact, Mapping) or set(artifact) != {"path", "sha256", "contentUtf8"}:
                raise ValueError("runtime source artifact has unknown fields")
            if artifact["path"] not in _ACCEPTED_SOURCES:
                raise ValueError("runtime source path is not allowlisted")
            content = artifact["contentUtf8"]
            if not isinstance(content, str) or hashlib.sha256(content.encode("utf-8")).hexdigest() != artifact["sha256"]:
                raise ValueError("runtime source artifact hash does not match retained bytes")
        bindings = normalized.get("loadedCodeBindings", [])
        if not isinstance(bindings, list):
            raise ValueError("runtime loaded-code bindings must be a list")
        binding_keys = {"name", "path", "qualname", "loadedCodeSha256", "retainedCodeSha256", "state"}
        if any(not isinstance(item, Mapping) or set(item) != binding_keys or item["path"] not in _ACCEPTED_SOURCES
               or item["state"] not in {"matched", "mismatch", "unknown"} for item in bindings):
            raise ValueError("runtime loaded-code binding is invalid")
    elif kind == "history":
        points = normalized.get("trainingPoints", [])
        point_keys = {"sessionId", "observedAt", "fixAt", "route_label", "tripType", "latitude", "longitude",
                      "remainingMinutes", "trafficEtaMinutes", "trendEtaMinutes", "originLatitude",
                      "originLongitude", "targetIdentity", "trafficRequestDepartureAt", "trafficFetchedAt",
                      "trafficSourceFixAt", "trafficSourceLatitude", "trafficSourceLongitude",
                      "trafficDurationSeconds", "trafficRoadMiles", "trafficProvider", "trafficMethod",
                      "trafficDestinationIdentity", "routeVariantId", "routeStage", "routeStageEvidenceKind",
                      "movementState", "remainingStopSignature", "routeProgressMiles", "routeProgressCompatible"}
        if not isinstance(points, list) or any(not isinstance(point, Mapping) or set(point) - point_keys for point in points):
            raise ValueError("history points contain unknown fields")
    encoded = canonical_json(normalized)
    identity = encoded
    if kind in {"history", "runtime", "config"}:
        # Models, loaded code and effective settings are recaptured on every
        # heartbeat or process start. Identical content keeps one identity, so
        # the first stored capture stands for every later attempt that used it.
        identity = canonical_json({key: value for key, value in normalized.items() if key != "capturedAt"})
    digest = hashlib.sha256((kind + "\0" + identity).encode("utf-8")).hexdigest()
    return f"{kind}:{digest}", encoded


def capture_sample(sample: Mapping[str, Any]) -> dict[str, Any]:
    return {key: sample[key] for key in _SAMPLE_KEYS if key in sample}


def capture_history(model: Any, captured_at: dt.datetime) -> dict[str, Any]:
    cached = getattr(model, "_normalized_evidence_snapshot", None)
    if cached is None:
        payload = model.evidence_inputs(captured_at=captured_at)
        snapshot_id, payload_json = normalize_snapshot("history", payload)
        cached = NormalizedSnapshot("history", snapshot_id, payload_json)
        setattr(model, "_normalized_evidence_snapshot", cached)
    return cached


def _release_provenance(release_root: Any, artifacts: list[Mapping[str, Any]]) -> tuple[Any, Any, list[str], str]:
    from pathlib import Path

    release_id = source_revision = None
    dirty_paths: list[str] = []
    malformed = False
    try:
        release_dirs = sorted(Path(release_root).iterdir())
    except OSError:
        return release_id, source_revision, dirty_paths, "unavailable"
    for release_dir in release_dirs:
        record_path = release_dir / "release-record.json"
        try:
            if release_dir.is_symlink() or record_path.is_symlink() or not record_path.is_file():
                continue
            if record_path.stat().st_size > 1_000_000:
                malformed = True
                continue
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError, TypeError):
            malformed = True
            continue
        if not isinstance(record, Mapping):
            malformed = True
            continue
        files = record.get("sourceFiles")
        if not isinstance(files, Mapping):
            malformed = True
            continue
        valid_entries = all(isinstance(value, Mapping) and isinstance(value.get("sha256"), str)
                            for value in files.values())
        if not valid_entries:
            malformed = True
            continue
        if not all(relative in files and files[relative].get("sha256") == item["sha256"]
                   for relative, item in ((entry["path"], entry) for entry in artifacts)):
            continue
        candidate_release = record.get("releaseId")
        candidate_revision = record.get("sourceRevision")
        candidate_dirty = record.get("dirtySourcePaths", [])
        if ((candidate_release is not None and not isinstance(candidate_release, str))
                or (candidate_revision is not None and not isinstance(candidate_revision, str))
                or not isinstance(candidate_dirty, list)
                or any(not isinstance(item, str) for item in candidate_dirty)):
            malformed = True
            continue
        return candidate_release, candidate_revision, candidate_dirty, "matched"
    return release_id, source_revision, dirty_paths, "malformed" if malformed else "unavailable"


@lru_cache(maxsize=4)
def _capture_runtime_cached(root_text: str) -> dict[str, Any]:
    """Retain exact nonsecret evaluator source bytes currently on disk."""
    from pathlib import Path
    import stat

    root = Path(root_text)
    captured_at = dt.datetime.now(dt.timezone.utc)
    artifacts = []
    state = "complete"
    for relative in _RUNTIME_SOURCES:
        path = root / relative
        try:
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > 2_000_000:
                raise OSError("source is not a bounded regular file")
            content = path.read_bytes()
            artifacts.append({"path": relative, "sha256": hashlib.sha256(content).hexdigest(),
                              "contentUtf8": content.decode("utf-8")})
        except (OSError, UnicodeError):
            state = "partial"
    release_root = Path.home() / ".local" / "share" / "stop-time" / "runtime-deployments"
    release_id, source_revision, dirty_paths, release_state = _release_provenance(release_root, artifacts)
    return {"capturedAt": captured_at, "releaseId": release_id, "sourceRevision": source_revision,
            "dirtySourcePaths": dirty_paths, "releaseMetadataState": release_state,
            "sourceArtifacts": artifacts, "sourceArtifactState": state,
            "pythonImplementation": platform.python_implementation(), "pythonVersion": platform.python_version(),
            "optimization": sys.flags.optimize, "loadedCodeBindings": [], "loadedCodeBindingState": "unknown"}


def freeze_runtime_sources() -> None:
    """Retain startup source bytes before evaluation, once per loaded runtime."""
    from pathlib import Path
    try:
        _capture_runtime_cached(str(Path(__file__).resolve().parent.parent))
    except (OSError, UnicodeError, ValueError, TypeError, RuntimeError, AttributeError):
        # Evidence capture is optional; the normal forecast path reports the
        # incomplete runtime snapshot if startup capture could not be completed.
        return


def _nested_code_objects(code: Any, prefix: str = "") -> list[tuple[str, Any]]:
    qualname = getattr(code, "co_qualname", None) or (prefix + code.co_name)
    found = [(qualname, code)]
    for constant in code.co_consts:
        if hasattr(constant, "co_consts") and hasattr(constant, "co_name"):
            found.extend(_nested_code_objects(constant, qualname + "."))
    return found


def _code_sha256(code: Any) -> str:
    # marshal round-trip normalizes CPython's adaptive bytecode after a
    # callable has run; hashes remain specific to this Python implementation/version.
    canonical = marshal.loads(marshal.dumps(code))
    return hashlib.sha256(marshal.dumps(canonical)).hexdigest()


def _loaded_code_binding(name: str, function: Any, root: Any,
                         artifacts: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    code = getattr(function, "__code__", None)
    qualname = getattr(function, "__qualname__", None)
    result = {"name": name, "path": "stoptime/tracker.py", "qualname": str(qualname or "unknown"),
              "loadedCodeSha256": None, "retainedCodeSha256": None, "state": "unknown"}
    if code is None or not isinstance(qualname, str):
        return result
    try:
        from pathlib import Path
        source_path = Path(code.co_filename).resolve()
        relative = source_path.relative_to(root.resolve()).as_posix()
    except (OSError, ValueError, AttributeError):
        return result
    result["path"] = relative
    if relative not in _RUNTIME_SOURCES or relative not in artifacts:
        return result
    try:
        loaded_digest = _code_sha256(code)
        result["loadedCodeSha256"] = loaded_digest
        content = artifacts[relative]["contentUtf8"]
        compiled = compile(content, code.co_filename, "exec", dont_inherit=True, optimize=sys.flags.optimize)
        candidates = _nested_code_objects(compiled)
        matches = [candidate for candidate_name, candidate in candidates
                   if (candidate_name == qualname if hasattr(code, "co_qualname")
                       else candidate.co_name == code.co_name)]
        if not matches:
            return result
        retained_digest = _code_sha256(matches[-1])
        result["retainedCodeSha256"] = retained_digest
        # Code object equality compares the stable compiled structure; the
        # hashes remain runtime-specific provenance identifiers.
        result["state"] = "matched" if code == matches[-1] else "mismatch"
    except (SyntaxError, TypeError, ValueError, OverflowError):
        return result
    return result


def capture_runtime(*, now: dt.datetime, callables: Mapping[str, Any] | None = None) -> dict[str, Any]:
    from pathlib import Path
    root = str(Path(__file__).resolve().parent.parent)
    payload = dict(_capture_runtime_cached(root))
    if callables:
        artifacts = {item["path"]: item for item in payload.get("sourceArtifacts", [])}
        payload["loadedCodeBindings"] = [
            _loaded_code_binding(str(name), function, Path(root), artifacts)
            for name, function in callables.items()
        ]
        payload["loadedCodeBindingState"] = (
            "complete" if payload["loadedCodeBindings"] and
            all(item["state"] == "matched" for item in payload["loadedCodeBindings"]) else "partial"
        )
    else:
        payload["loadedCodeBindingState"] = "unknown"
    snapshot_id, payload_json = normalize_snapshot("runtime", payload)
    return NormalizedSnapshot("runtime", snapshot_id, payload_json)


@lru_cache(maxsize=4)
def _capture_runtime_snapshot_cached(root_text: str) -> NormalizedSnapshot:
    payload = _capture_runtime_cached(root_text)
    snapshot_id, payload_json = normalize_snapshot("runtime", payload)
    return NormalizedSnapshot("runtime", snapshot_id, payload_json)


def capture_route_selection(selection: Any) -> dict[str, Any]:
    plan = getattr(selection, "plan", None)
    selected_waypoints = {
        waypoint.waypoint_id: waypoint
        for waypoint in getattr(selection, "waypoints", ())
    }
    stops = []
    if plan is not None:
        for stop in plan.stops:
            waypoint = selected_waypoints.get(stop.waypoint_id)
            stops.append({"waypointId": stop.waypoint_id,
                          "latitude": waypoint.latitude if waypoint is not None else None,
                          "longitude": waypoint.longitude if waypoint is not None else None,
                          "dwellSeconds": stop.dwell_seconds,
                          "departureFloorAt": stop.departure_floor_at})
    historical = getattr(selection, "historical_legs", None)
    return {"source": getattr(selection, "source", None), "reason": getattr(selection, "reason", None),
            "routeId": getattr(plan, "route_id", None), "journeyId": getattr(plan, "journey_id", None),
            "targetId": getattr(plan, "target_id", None), "waypoints": [
                {"waypointId": p.waypoint_id, "latitude": p.latitude, "longitude": p.longitude, "kind": p.kind}
                for p in getattr(selection, "waypoints", ())], "stops": stops,
            "departureEvidence": getattr(selection, "departure_evidence", None),
            "historicalLegs": ({"journeyId": historical.journey_id, "targetId": historical.target_id,
                                "routeId": historical.route_id, "waypointIds": historical.waypoint_ids,
                                "legDurationsSeconds": historical.leg_durations_seconds,
                                "evidenceCutoffAt": historical.evidence_cutoff_at,
                                "supportingJourneys": historical.supporting_journeys} if historical else None),
            "currentWaypointIndex": getattr(selection, "current_waypoint_index", None),
            "currentFixAt": getattr(selection, "current_fix_at", None),
            "currentSourceWaitSeconds": getattr(selection, "current_source_wait_seconds", None),
            "currentWaitSource": getattr(selection, "current_wait_source", None)}


def capture_traffic_result(result: Any) -> dict[str, Any]:
    evidence = getattr(result, "evidence", None)
    traffic = None
    if evidence is not None:
        traffic = {"journeyId": evidence.journey_id, "targetId": evidence.target_id,
                   "routeId": evidence.route_id, "originKind": evidence.origin_kind,
                   "observedGpsAt": evidence.observed_gps_at, "requestedAt": evidence.requested_at,
                   "fetchedAt": evidence.fetched_at, "departureHypothesisAt": evidence.departure_hypothesis_at,
                   "providerDepartureAt": evidence.provider_departure_at,
                   "providerDepartureExplicit": evidence.provider_departure_explicit,
                   "waypointIds": evidence.waypoint_ids,
                   "waypointCoordinates": evidence.waypoint_coordinates,
                   "legs": [{"legId": leg.leg_id, "originWaypointId": leg.origin_waypoint_id,
                             "destinationWaypointId": leg.destination_waypoint_id,
                             "durationSeconds": leg.duration_seconds, "distanceMeters": leg.distance_meters,
                             "staticDurationSeconds": leg.static_duration_seconds} for leg in evidence.legs],
                   "durationSeconds": evidence.duration_seconds, "distanceMeters": evidence.distance_meters,
                   "staticDurationSeconds": evidence.static_duration_seconds,
                   "geofenceMapping": evidence.geofence_mapping.to_state() if evidence.geofence_mapping else None}
    progress = getattr(result, "progress", None)
    return {"attempted": bool(getattr(result, "attempted", False)), "reason": getattr(result, "reason", None),
            "scenarioDepartureAt": getattr(result, "scenario_departure_at", None),
            "forecastMaxAgeSeconds": getattr(result, "forecast_max_age_seconds", None), "evidence": traffic,
            "progress": ({"fixAt": progress.fix_at, "waypointIndex": progress.waypoint_index,
                          "routeId": progress.route_id, "journeyId": progress.journey_id,
                          "targetId": progress.target_id, "providerLegIndex": progress.provider_leg_index,
                          "providerLegFraction": progress.provider_leg_fraction,
                          "sourceWaitSeconds": progress.source_wait_seconds,
                          "providerMatchState": progress.provider_match_state} if progress else None)}


def capture_evaluation(evaluation: Any) -> dict[str, Any]:
    return evaluation.to_dict()
