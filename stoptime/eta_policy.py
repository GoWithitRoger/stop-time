"""ETA evidence selection and canonical outlook construction.

Collector I/O and persistence stay outside this module. A single remaining-
journey calculator consumes route learning, current position, and road evidence.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import replace
from typing import Any, Dict, Iterable, Mapping, Optional

from stoptime.clock import parse_clock_minutes as _parse_clock_minutes
from stoptime.forecasting import OutlookResult
from stoptime.history import CandidateEvaluation, EstimateProvenance, _target_identity as history_target_identity
from stoptime.remaining_journey import EstimateInput, estimate_remaining_journey
from stoptime.route_acquisition import RouteTrafficResult
from stoptime.route_plan import RouteSelection
from stoptime.route_matching import CurrentRouteMatch
from stoptime.telemetry import parse_server_time

def target_identity_hash(target_identity: Any) -> Optional[str]:
    """Hash the private canonical target identity for calibration scope.

    The raw identity (which may encode target coordinates) stays inside the
    runtime.  Calibration bundles and outward provenance use only this stable
    digest, never the raw target string.
    """
    value = str(target_identity or "").strip()
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def as_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None




def apply_provenance(sample: Dict[str, Any], evaluation: CandidateEvaluation) -> None:
    """Record an evaluation's provenance on the per-poll sample.

    This is the single place the estimator's typed provenance is flattened into
    the sample keys read by the evidence snapshot, attempt log, and tracker
    row.  Estimators never write these keys themselves.
    """
    provenance = evaluation.provenance
    if provenance is None:
        return
    sample["_routeTrafficProvenance"] = provenance.traffic
    sample["_routeEstimateProvenance"] = provenance.estimate
    sample["trafficDisposition"] = dict(provenance.traffic)
    sample["outlookStatusReason"] = provenance.status_reason
    if provenance.evidence_id is not None:
        sample["_routeEvidenceId"] = provenance.evidence_id
    if provenance.predeparture_history is not None:
        sample["_predepartureHistory"] = provenance.predeparture_history


def carry_provenance(evaluation: CandidateEvaluation, source: CandidateEvaluation) -> CandidateEvaluation:
    """Keep the estimator provenance when a policy substitutes another evaluation."""
    return replace(evaluation, provenance=source.provenance)


def _traffic_provenance(evaluation: CandidateEvaluation, sample: Dict[str, Any]) -> Dict[str, Any]:
    context = dict(sample.get("trafficDisposition") or {})
    context.setdefault("state", "unavailable")
    context.setdefault("disposition", "unavailable")
    context.setdefault("reasonCodes", ["traffic_unavailable"])
    return context




def outlook_from_evaluation(
    evaluation: CandidateEvaluation,
    sample: Dict[str, Any],
    *,
    journey_id: Optional[str],
    direction: str,
    issued_at: dt.datetime,
    trigger: str,
    causes: Iterable[str],
    opportunity_key: Optional[str] = None,
) -> OutlookResult:
    """Translate the model's typed evaluation into the sole outward contract."""
    if issued_at.tzinfo is None or issued_at.utcoffset() is None:
        raise ValueError("issued_at must include a timezone")
    issued = issued_at.astimezone(dt.timezone.utc)
    def model_time(value: Any) -> Optional[dt.datetime]:
        if isinstance(value, dt.datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                return None
            return value.astimezone(dt.timezone.utc)
        if isinstance(value, str):
            return parse_server_time(value)
        return None
    calibration = {"state": "not_released"}
    evidence = evaluation.evidence_at
    # CandidateEvaluation is an internal model value, but the outward
    # OutlookResult contract accepts only an aware timestamp.  A malformed or
    # malformed evaluation must not make an adverse observation unrecordable.
    if not isinstance(evidence, dt.datetime) or evidence.tzinfo is None or evidence.utcoffset() is None:
        evidence = None
    else:
        evidence = evidence.astimezone(dt.timezone.utc)
    sample_fix = parse_server_time(sample.get("gpsLastUpdate"))
    gps = {
        "state": sample.get("telemetryState", "unknown"),
        "observedAt": sample.get("observedAt"),
        # GPS provenance describes the observation available at issuance.  The
        # selected model's evidence clock is recorded separately as
        # provenance.evidenceAt (and the model/method fields); it may be null
        # for an independent schedule or historical-arrival baseline even
        # when the collector has a fresh, unused vehicle fix.
        "fixAt": sample_fix.isoformat(timespec="seconds") if sample_fix else None,
        "ageSeconds": sample.get("gpsAgeSeconds"),
    }
    history = {
        "routeVariantState": evaluation.route_variant_state,
        "comparableJourneys": evaluation.comparable_journeys,
    }
    estimate_provenance = evaluation.provenance
    if estimate_provenance is not None and estimate_provenance.predeparture_history is not None:
        history.update(estimate_provenance.predeparture_history)
    # CandidateEvaluation is the typed source of truth.  Do not derive these
    # values from the status string: degraded schedule/status results have a
    # different evidence contract from limited cold-start results.
    cutoff = evaluation.history_cutoff_date
    if cutoff is not None:
        history["cutoffDate"] = cutoff
    details = evaluation.details if isinstance(evaluation.details, dict) else {}
    residual_journeys = details.get("residualJourneys")
    if isinstance(residual_journeys, int) and residual_journeys >= 0:
        history["residualJourneys"] = residual_journeys
    method_version = str(evaluation.model_version or "").strip() or None
    baseline_applicability = (
        "verified_assignment" if evaluation.baseline_applicability else "not_applicable"
    )
    provenance: Dict[str, Any] = {
        "gps": gps,
        "history": history,
        "identity": {"state": sample.get("identityEvidenceState")},
        "route": {
            "state": sample.get("routeEvidenceState") or sample.get("routeStage"),
            "variant": evaluation.route_variant_state,
            "incompatible": bool(sample.get("incompatibleRoute", False)),
        },
        "baseline": {
            "applicability": baseline_applicability,
            # The evaluator's baseline is independent of live vehicle evidence
            # only when it explicitly says so.  This remains false for all
            # vehicle-derived methods, including cold-start movement.
        "vehicleEvidenceUsed": evaluation.method not in {
            "historical_arrival_baseline", "declared_schedule", "route_traffic_conditional",
            "remaining_journey_historical", "none"
        },
        },
        "evidenceStatus": evaluation.evidence_status,
    }
    private_target_identity = str(sample.get("_targetIdentity") or "").strip()
    if not private_target_identity:
        private_target_identity = history_target_identity(
            as_float(sample.get("targetLatitude")),
            as_float(sample.get("targetLongitude")),
            sample.get("targetStopTime"),
        )
    private_target_hash = str(sample.get("targetIdentityHash") or "").strip() or target_identity_hash(private_target_identity)
    if private_target_hash:
        # Only the digest leaves the private runtime boundary.
        provenance["target"] = {"identityHash": private_target_hash}
    # OutlookResult intentionally has no modelVersion field.  The canonical
    # contract reserves calibration.version for the algorithm version while
    # calibration remains unreleased and confidence stays null.
    if calibration.get("state") != "released":
        calibration = {
            "state": "not_released",
            "version": method_version,
            "nominalCoveragePercent": None,
            "cohort": None,
        }
    provenance["calibration"] = dict(calibration)
    provenance["traffic"] = _traffic_provenance(evaluation, sample)
    if estimate_provenance is not None:
        provenance["traffic"] = dict(estimate_provenance.traffic)
    # Route evaluation may inspect a future road scenario before selecting an
    # independent historical or schedule result. Only the selected result may
    # claim that forecast traffic was used.
    if evaluation.method not in {
        "traffic_adjusted_route", "google_traffic", "origin_google_traffic",
        "traffic_plus_stop_dwell", "route_traffic_current", "route_traffic_conditional",
    }:
        selected_traffic = provenance["traffic"]
        if selected_traffic.get("disposition") == "used" or selected_traffic.get("phase") == "predeparture_forecast":
            selected_traffic["disposition"] = "excluded" if selected_traffic.get("provider") else "unavailable"
            selected_traffic.pop("phase", None)
            selected_traffic.pop("refresh", None)
            if selected_traffic.get("state") == "conditional":
                selected_traffic["state"] = "fresh" if selected_traffic.get("provider") else "unavailable"
            selected_traffic["reasonCodes"] = list(dict.fromkeys(
                [*(selected_traffic.get("reasonCodes") or ()), "traffic_not_selected"]
            ))
    if estimate_provenance is not None:
        provenance["remainingJourney"] = dict(estimate_provenance.estimate)
    status = evaluation.status
    kind = {"point_forecast": "point_forecast", "bounds_only": "bounds_only", "overdue_arrival_unknown": "overdue_arrival_unknown", "observed_arrival": "observed_arrival", "declared_schedule": "declared_schedule", "no_service": "no_service"}.get(status, "insufficient_evidence")
    reason = evaluation.reason or ("insufficient_evidence" if kind == "insufficient_evidence" else kind)
    # A bounds-only result is an interval, never a point forecast.  Keeping an
    # arrivalAt in this variant violates the journal invariant and lets callers
    # accidentally render a point estimate.
    absolute = model_time(evaluation.arrival_at) if status in {"point_forecast", "declared_schedule"} else None
    low_at, high_at = model_time(evaluation.low_at), model_time(evaluation.high_at)
    if status == "overdue_arrival_unknown":
        # The evaluator may retain the old upper clock as internal diagnostic
        # evidence after the entire provisional window has elapsed.  It is no
        # longer an actionable arrival interval, and exposing either old
        # clock or minute-derived edge would violate the outward contract.
        low_at = high_at = None
    else:
        interval_base = evidence or issued
        if low_at is None and evaluation.low_minutes is not None:
            low_at = interval_base + dt.timedelta(minutes=float(evaluation.low_minutes))
        if high_at is None and evaluation.high_minutes is not None:
            high_at = interval_base + dt.timedelta(minutes=float(evaluation.high_minutes))
    estimate = evaluation.estimate_minutes
    if absolute is not None and evaluation.status == "point_forecast":
        estimate = (absolute - issued).total_seconds() / 60.0
    candidates = []
    for raw in evaluation.candidates:
        if not isinstance(raw, dict):
            continue
        candidate = {
            "name": raw.get("name"), "disposition": raw.get("disposition"),
            "kind": raw.get("kind", "point_forecast"),
            "estimateMinutes": raw.get("estimateMinutes"),
            "arrivalAt": raw.get("arrivalAt"),
            "lowAt": raw.get("lowAt"), "highAt": raw.get("highAt"),
            "reasonCodes": raw.get("reasonCodes", []),
            "provenanceRef": raw.get("provenanceRef"),
        }
        if status == "overdue_arrival_unknown":
            # Candidate diagnostics obey the same no-expired-interval contract
            # as the top-level outlook; do not reconstruct old edges from
            # minute values after the arrival window has elapsed.
            candidate.update({
                "estimateMinutes": None,
                "arrivalAt": None,
                "lowAt": None,
                "highAt": None,
            })
        else:
            if candidate["lowAt"] is None and raw.get("lowMinutes") is not None:
                base = evidence or issued
                candidate["lowAt"] = (base + dt.timedelta(minutes=float(raw["lowMinutes"]))).isoformat(timespec="seconds")
            if candidate["highAt"] is None and raw.get("highMinutes") is not None:
                base = evidence or issued
                candidate["highAt"] = (base + dt.timedelta(minutes=float(raw["highMinutes"]))).isoformat(timespec="seconds")
            if candidate["arrivalAt"] is None and raw.get("estimateMinutes") is not None:
                base = evidence or issued
                candidate["arrivalAt"] = (base + dt.timedelta(minutes=float(raw["estimateMinutes"]))).isoformat(timespec="seconds")
        candidates.append(candidate)
    if status in {"insufficient_evidence", "no_service"}:
        method = "none"
    else:
        method = evaluation.method
    waiting = bool(estimate_provenance is not None
        and isinstance(estimate_provenance.estimate, Mapping)
        and "precedingStopWait" in estimate_provenance.estimate
        and evaluation.method in {"route_traffic_current", "route_history_current"}
        and status in {"point_forecast", "bounds_only"})
    return OutlookResult(
        schema_version=3,
        record_kind="forecast",
        outlook_kind=kind,
        service_date=str(sample.get("serviceDate") or issued.date()),
        direction=direction,
        journey_id=journey_id,
        target_event="geofence",
        issued_at=issued,
        evidence_at=evidence,
        estimate_minutes=(
            max(0.0, estimate)
            if estimate is not None and status == "point_forecast"
            else None
        ),
        predicted_arrival_at=absolute,
        predicted_arrival_low_at=low_at,
        predicted_arrival_high_at=high_at,
        method=method,
        evidence_status=provenance["evidenceStatus"],
        status_reason=reason,
        interval_state=("waiting_at_preceding_stop" if (low_at or high_at) and waiting
                        else "provisional" if low_at or high_at else None),
        calibration=calibration,
        candidate_estimates=tuple(candidates),
        exclusion_reasons=tuple(sorted(set(evaluation.exclusions))),
        provenance=provenance,
        trigger={
            "primary": trigger,
            "causes": list(dict.fromkeys(causes)),
            "opportunityKey": opportunity_key,
        },
        source_outlook_id=None,
        evidence_reused=False,
        retrospective=False,
    )




def _geofence_road_outcome(outcome, evidence, plan, progress, provenance):
    """Translate only the road-only center fallback to the canonical boundary."""
    from stoptime.route_traffic import derive_geofence_mapping
    mapping = derive_geofence_mapping(evidence, allow_distance_approximation=True)
    if mapping is None:
        provenance["unsupportedComponents"] = ["geofence_boundary_mapping"]
        return replace(outcome, reason="geofence_mapping_unavailable_center_time_proxy")
    # Remove exactly the effective road suffix included in the center estimate,
    # while leaving original provider durations unchanged in provenance.
    effective_legs = tuple(replace(leg, duration_seconds=(
        leg.static_duration_seconds + (leg.duration_seconds - leg.static_duration_seconds) * outcome.traffic_weight
        if leg.static_duration_seconds is not None else leg.duration_seconds)) for leg in evidence.legs)
    driving = mapping.suffix_driving_seconds(effective_legs)
    suffix_ids = mapping.suffix_dwell_waypoint_ids(evidence.waypoint_ids)
    # Include only waits still represented in the selected remaining journey.
    source_index = progress.waypoint_index if progress is not None and outcome.status == "current" else -1
    dwell = sum(float(stop.dwell_seconds) for index, stop in enumerate(plan.stops)
                if stop.waypoint_id in suffix_ids and index > source_index)
    offset = driving + dwell
    anchor = outcome.departure_assumed_at
    if (progress is not None and outcome.status == "current"
            and progress.provider_match_state == "validated_projection"
            and progress.provider_leg_index is not None
            and (progress.provider_leg_index > mapping.leg_index
                 or (progress.provider_leg_index == mapping.leg_index
                     and progress.provider_leg_fraction >= mapping.leg_distance_fraction))
            and anchor is not None and outcome.arrival_earliest is not None):
        # The source position has already passed first entry. Do not put waits
        # after that boundary back into a future geofence ETA.
        offset = max(0, (outcome.arrival_earliest - anchor).total_seconds())
        dwell += max(0, float(progress.source_wait_seconds))
    if anchor is not None and outcome.arrival_earliest is not None:
        offset = min(offset, max(0, (outcome.arrival_earliest - anchor).total_seconds()))
    delta = dt.timedelta(seconds=offset)
    def shifted(value):
        return value - delta if value is not None else None
    provenance["geofenceMapping"] = {
        "version": mapping.version, "method": mapping.method, "radiusMeters": mapping.radius_meters,
        "entryLegIndex": mapping.leg_index, "entryLegDistanceFraction": mapping.leg_distance_fraction,
        "suffixDrivingSeconds": driving, "suffixDwellSeconds": dwell,
    }
    reason = ("road_to_geofence_from_geometry" if mapping.method == "polyline_circle_intersection"
              else "road_to_geofence_distance_approximation")
    return replace(outcome, arrival_at=shifted(outcome.arrival_at),
                   arrival_earliest=shifted(outcome.arrival_earliest),
                   arrival_latest=shifted(outcome.arrival_latest), reason=reason)


def _with_estimate(evaluation: CandidateEvaluation, **extra: Any) -> CandidateEvaluation:
    """Return the evaluation with extra keys added to its remaining-journey provenance."""
    provenance = evaluation.provenance
    return replace(evaluation, provenance=replace(provenance, estimate={**provenance.estimate, **extra}))


def evaluate_route_eta(
    sample: Dict[str, Any], selection: RouteSelection,
    acquired: RouteTrafficResult, *, now: dt.datetime,
    max_traffic_age_seconds: float,
    current_match: Optional[CurrentRouteMatch] = None,
    learner: Any = None,
) -> CandidateEvaluation:
    """Adapt the one remaining-journey calculation to the saved outlook.

    Pure with respect to ``sample``; provenance is returned on the evaluation
    (see ``apply_provenance`` to record it on the sample).
    """
    plan = selection.plan
    if plan is not None and acquired.scenario_departure_at is not None and plan.stops[0].departure_floor_at is None:
        first = replace(plan.stops[0], scenario_departure_at=acquired.scenario_departure_at)
        plan = replace(plan, stops=(first, *plan.stops[1:]))
    hard_identity = str(sample.get("identityEvidenceState") or "missing").casefold() not in {"mismatch", "mismatched", "invalid", "quarantined"}
    hard_target = not any(sample.get(key) for key in ("assignmentChanged", "targetChanged", "quarantined"))
    target = str(sample.get("_targetIdentity") or "")
    derived_target = history_target_identity(as_float(sample.get("targetLatitude")),
                                            as_float(sample.get("targetLongitude")),
                                            sample.get("targetStopTime"))
    if target and derived_target and target != derived_target:
        hard_target = False
    requested_scope = (str(sample.get("route_label") or ""),
                       "".join(c for c in str(sample.get("tripType") or "").casefold() if c.isalnum()),
                       str(sample.get("run_label") or ""), target or derived_target)
    if current_match is not None and (
            not hard_identity or not hard_target or sample.get("arrivalConfirmed")
            or current_match.scope != requested_scope
            or current_match.observed_at != parse_server_time(sample.get("observedAt"))
            or current_match.source_fix_at != parse_server_time(sample.get("gpsLastUpdate"))
            or current_match.source_fix_at is None
            or (now - current_match.source_fix_at).total_seconds() < 0
            or current_match.source_fix_at.date() != now.date()
            or sample.get("invalidTelemetry")
            or str(sample.get("identityEvidenceState") or "").casefold() != "matched"
            or str(sample.get("telemetryState") or "").casefold() not in {"fresh", "current", "stale", "unknown", "no_current_fix"}):
        current_match = None
    forecast_age = acquired.forecast_max_age_seconds
    forecast_traffic = bool(forecast_age is not None and 180 <= forecast_age <= 1800
        and acquired.evidence is not None and acquired.evidence.origin_kind == "fixed_stop"
        and acquired.evidence.observed_gps_at is None and acquired.evidence.provider_departure_explicit
        and acquired.evidence.departure_hypothesis_at == acquired.evidence.provider_departure_at
        and acquired.evidence.provider_departure_at > now)
    if forecast_traffic:
        max_traffic_age_seconds = float(forecast_age)
    provider_age = ((now - acquired.evidence.fetched_at).total_seconds()
                    if acquired.evidence is not None else None)
    provider_fresh = provider_age is not None and 0 <= provider_age <= max_traffic_age_seconds
    from stoptime.route_traffic import traffic_relevance_weight
    provider_weight = traffic_relevance_weight(acquired.evidence, now, max_traffic_age_seconds)
    outcome = estimate_remaining_journey(EstimateInput(
        plan=plan, traffic=acquired.evidence if provider_weight > 0 else None, now=now,
        current_progress=(acquired.progress if str(sample.get("identityEvidenceState") or "").casefold() == "matched"
                          and str(sample.get("telemetryState") or "").casefold() == "fresh"
                          and not sample.get("invalidTelemetry")
                          and acquired.progress is not None
                          and acquired.progress.fix_at == parse_server_time(sample.get("gpsLastUpdate")) else None),
        identity_valid=hard_identity, target_valid=hard_target,
        terminal=bool(sample.get("arrivalConfirmed")),
        max_traffic_age=dt.timedelta(seconds=max_traffic_age_seconds),
        route_plan_source=selection.source,
        historical_legs=selection.historical_legs,
        current_match=current_match,
    ))
    evidence = acquired.evidence
    traffic = {
        "state": "fresh" if provider_fresh else "stale" if evidence is not None else "unavailable",
        "disposition": "used" if outcome.traffic_used else "excluded" if provider_weight > 0 else "unavailable",
        "ageSeconds": provider_age,
        "influenceWeight": provider_weight,
        "reasonCodes": [outcome.reason or acquired.reason] if outcome.reason or acquired.reason else [],
        "provider": "google_routes" if evidence is not None else None,
        "method": "traffic_aware_ordered_route" if evidence is not None else None,
        "requestShape": "ordered_route",
        "sourceKind": evidence.origin_kind if evidence is not None else None,
        "sourceFixAt": evidence.observed_gps_at.isoformat(timespec="seconds") if evidence is not None and evidence.observed_gps_at else None,
        "requestedAt": evidence.requested_at.isoformat(timespec="seconds") if evidence is not None else None,
        "fetchedAt": evidence.fetched_at.isoformat(timespec="seconds") if evidence is not None else None,
        "departureHypothesisAt": evidence.departure_hypothesis_at.isoformat(timespec="seconds") if evidence is not None else None,
        "providerDepartureAt": evidence.provider_departure_at.isoformat(timespec="seconds") if evidence is not None and evidence.provider_departure_at else None,
        "durationSeconds": evidence.duration_seconds if evidence is not None else None,
        "roadMiles": evidence.distance_meters / 1609.344 if evidence is not None else None,
        "representedLegs": list(outcome.represented_legs),
        "coverageState": ("matched_historical_remaining" if not outcome.traffic_used and outcome.status == "current"
                          else "ordered_waypoints_assumed" if selection.source != "endpoints_only" else "endpoints_only"),
        "downstreamTrafficApproximation": "single_departure_time",
        "sourceWaitSeconds": acquired.progress.source_wait_seconds if acquired.progress is not None else None,
        "sourceWaitEvidence": selection.current_wait_source,
    }
    if evidence is not None and evidence.static_duration_seconds is not None:
        traffic["staticDurationSeconds"] = evidence.static_duration_seconds
    if forecast_traffic and provider_fresh and outcome.traffic_used:
        traffic.update(state="conditional", phase="predeparture_forecast",
                       refresh={"maxAgeSeconds": int(max_traffic_age_seconds)})
    estimate: Dict[str, Any] = {
        "compositionVersion": "remaining-journey-v3",
        "routePlanSource": outcome.route_plan_source,
        "departureAssumedAt": outcome.departure_assumed_at.isoformat(timespec="seconds") if outcome.departure_assumed_at else None,
        "roadTrafficUsed": outcome.traffic_used,
        "coverageState": traffic["coverageState"],
        "status": outcome.status,
        "sampleJourneys": outcome.supporting_journeys,
    }
    if selection.departure_evidence is not None:
        estimate["departureEvidence"] = dict(selection.departure_evidence)
    # Provenance of the remaining-journey result itself.  A historical estimator
    # that supersedes it starts from this traffic mapping and evidence id.
    base = EstimateProvenance(
        traffic=traffic, estimate=estimate, status_reason=outcome.reason or acquired.reason,
        evidence_id=(hashlib.sha256(
            json.dumps(evidence.to_state(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:24] if evidence is not None else None),
    )
    from stoptime.predeparture import historical_predeparture, historical_current_traffic
    # A road adjustment must belong to this live journey/target/route. A bad
    # provider response is excluded without discarding usable bus history.
    matched_traffic = (evidence if provider_weight > 0 and plan is not None
                       and (evidence.journey_id, evidence.target_id, evidence.route_id) ==
                           (plan.journey_id, plan.target_id, plan.route_id) else None)
    if current_match is not None and current_match.usable:
        from stoptime.route_learning import _haversine_miles
        origin = (as_float(sample.get("originLatitude")), as_float(sample.get("originLongitude")))
        bus = (as_float(sample.get("busLatitude")), as_float(sample.get("busLongitude")))
        if (learner is not None and requested_scope[1] == "fromschool"
                and None not in origin and None not in bus
                and _haversine_miles(*origin, *bus) <= .12):
            preliminary = historical_predeparture(sample, learner, now=now,
                                                   traffic_evidence=matched_traffic, base=base)
            assumed = (parse_server_time(preliminary.provenance.estimate.get("departureAssumedAt"))
                       if preliminary is not None else None)
            if preliminary is not None and assumed is not None and now < assumed:
                return preliminary
        current = historical_current_traffic(sample, current_match, matched_traffic,
            now=now, progress=acquired.progress, max_traffic_age_seconds=max_traffic_age_seconds, base=base)
        if current is not None and requested_scope[1] == "toschool" and selection.preceding_origin:
            from stoptime.predeparture import widen_for_preceding_stop_wait
            current = widen_for_preceding_stop_wait(sample, learner, current,
                origin=selection.preceding_origin, now=now) or current
        if current is not None:
            # The same geofence cohort wins for learned and proxy road plans.
            return _with_estimate(current, routePlanSource=selection.source)
    if requested_scope[1] == "toschool" and learner is not None:
        planning_origin=((selection.waypoints[0].latitude,selection.waypoints[0].longitude)
                         if selection.waypoints and selection.waypoints[0].kind=="fixed_stop" else None)
        preliminary=historical_predeparture(sample,learner,now=now,traffic_evidence=matched_traffic,
            max_traffic_age_seconds=max_traffic_age_seconds,planning_origin=planning_origin,
            planning_departure_at=plan.stops[0].departure_floor_at if plan is not None else None, base=base)
        if preliminary is not None:
            if selection.departure_evidence is not None:
                preliminary = _with_estimate(preliminary, departureEvidence=dict(selection.departure_evidence))
            if matched_traffic is not None and outcome.status=="conditional":
                road_scenario=_geofence_road_outcome(outcome,matched_traffic,plan,None,{})
                if road_scenario.arrival_earliest is not None and road_scenario.arrival_latest is not None:
                    candidate={'name':'fixed_origin_road_scenario','disposition':'excluded','kind':'bounds_only',
                        'lowAt':road_scenario.arrival_earliest.isoformat(),'highAt':road_scenario.arrival_latest.isoformat(),
                        'reasonCodes':['bus_specific_overhead_unmodeled'],'provenanceRef':'traffic'}
                    preliminary=replace(preliminary,candidates=(*preliminary.candidates,candidate))
            return preliminary
    if selection.source == "historical_traffic_proxy":
        preliminary = historical_predeparture(sample, learner, now=now,
                                               traffic_evidence=matched_traffic, base=base)
        if preliminary is not None:
            return preliminary
        return CandidateEvaluation(status="insufficient_evidence", method="none",
            model_version="remaining-journey-v3", reason="historical_traffic_proxy_unavailable",
            evidence_status="degraded",
            provenance=replace(base, status_reason="historical_traffic_proxy_unavailable"))
    if outcome.status == "unavailable":
        from stoptime.predeparture import historical_predeparture
        preliminary = historical_predeparture(sample, learner, now=now, base=base)
        if preliminary is not None:
            return preliminary
        return CandidateEvaluation(status="insufficient_evidence", model_version="remaining-journey-v3", reason=outcome.reason or acquired.reason,
                                   evidence_at=outcome.evidence_at, evidence_status="degraded", provenance=base)
    if outcome.traffic_used and evidence is not None and plan is not None:
        outcome = _geofence_road_outcome(outcome, evidence, plan, acquired.progress, estimate)
        base = replace(base, status_reason=outcome.reason)
    earliest, latest = outcome.arrival_earliest, outcome.arrival_latest
    if earliest is None or latest is None or latest <= now:
        return CandidateEvaluation(status="overdue_arrival_unknown", model_version="remaining-journey-v3", method=(
                                       ("route_traffic_current" if outcome.status == "current" else "route_traffic_conditional") if outcome.traffic_used
                                       else ("route_history_current" if outcome.status == "current" else "remaining_journey_historical")),
                                   reason="route_window_passed_without_arrival", evidence_at=outcome.evidence_at,
                                   evidence_status="expired",
                                   provenance=replace(base, status_reason="route_window_passed_without_arrival"))
    if outcome.status == "conditional":
        return CandidateEvaluation(status="bounds_only", model_version="remaining-journey-v3", method=(
                                       "route_traffic_conditional" if outcome.traffic_used
                                       else "remaining_journey_historical"),
                                   reason=outcome.reason or "conditional_departure_unconfirmed",
                                   low_at=earliest, high_at=latest,
                                   evidence_at=outcome.evidence_at, evidence_status="conditional",
                                   provenance=base)
    point = outcome.arrival_at or earliest
    method = "route_traffic_current" if outcome.traffic_used else "route_history_current"
    return CandidateEvaluation(status="point_forecast" if point > now else "bounds_only", method=method,
                               reason=outcome.reason or method,
                               arrival_at=point if point > now else None, low_at=earliest, high_at=latest,
                               estimate_minutes=((point - outcome.evidence_at).total_seconds() / 60
                                                 if point > now and outcome.evidence_at is not None else None),
                               evidence_at=outcome.evidence_at,
                               fix_at=parse_server_time(sample.get("gpsLastUpdate")),
                               evidence_status="current" if outcome.evidence_status in {"fresh", "projected", "historical"} else "limited",
                               route_variant_state=current_match.route_variant_state if current_match is not None else "unknown",
                               comparable_journeys=outcome.supporting_journeys,
                               model_version="remaining-journey-v3",
                               history_cutoff_date=current_match.history_cutoff_date if current_match is not None else None,
                               provenance=base)


def schedule_evaluation(
    *,
    service_date: str,
    target_stop_time: Any,
    issued_at: dt.datetime,
    reason: str,
    service_timezone: dt.tzinfo,
    evidence_status: str = "degraded",
) -> CandidateEvaluation:
    """Build the independent schedule/status fallback for no vehicle fix."""

    target_minutes = _parse_clock_minutes(target_stop_time)
    if target_minutes is None:
        return CandidateEvaluation(
            status="insufficient_evidence",
            method="none", model_version="schedule-v1",
            reason="schedule_unavailable",
            evidence_at=None,
            evidence_status="not_applicable",
            baseline_applicability=False,
        )
    target_at = dt.datetime.combine(
        dt.date.fromisoformat(service_date),
        dt.time(int(target_minutes // 60), int(target_minutes % 60)),
        tzinfo=service_timezone,
    ).astimezone(dt.timezone.utc)
    status = "overdue_arrival_unknown" if issued_at >= target_at else "declared_schedule"
    return CandidateEvaluation(
        status=status,
        method="declared_schedule", model_version="schedule-v1",
        reason=reason,
        evidence_at=None,
        arrival_at=target_at,
        low_at=target_at,
        high_at=target_at,
        evidence_status=evidence_status,
        baseline_applicability=False,
    )
