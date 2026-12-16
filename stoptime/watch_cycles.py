"""The no-fix and fresh-fix polling cycles of the collection loop."""

from __future__ import annotations

import datetime as dt
import json
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from stoptime.household import zone
from stoptime.attempts import record_prediction_attempt
from stoptime.cli import MIN_INTERVAL
from stoptime.collection_lifecycle import (
    _journal_has_open_collection,
    _trip_target_identity_hash,
    post_completion_calibration_hook,
)
from stoptime.eta_policy import (
    apply_provenance,
    carry_provenance,
    outlook_from_evaluation,
    target_identity_hash,
)
from stoptime.forecasting import ForecastIssuancePolicy, IssueDecision, OutlookResult
from stoptime.history import CandidateEvaluation
from stoptime.history_csv import append_csv, capture_route_traffic_history
from stoptime.journal import Journal
from stoptime.outcomes import (
    _attempt_config,
    _persist_issued_outlook,
    record_morning_sample,
    record_transition_outcome_once,
)
from stoptime.route_matching import match_current_route
from stoptime.route_plan import select_route_plan
from stoptime.sample import _curb_outlook, build_sample, merge_event_codes
from stoptime.telemetry import parse_server_time
from stoptime.trips import as_coordinate, assignment_target_hash
from stoptime.watch_state import JourneyState, LOOP_BREAK, LOOP_CONTINUE, Step, WatchContext


DEFAULT_DEPARTURE_BUFFER_MINUTES = 2.0


def collector_timeout_outcome(
    *,
    requires_arrival: bool,
    api_responded: bool,
    fresh_gps_received: bool,
) -> Tuple[str, int]:
    """Classify a bounded collection that ended without confirmed arrival."""

    if not api_responded:
        return "startup_timeout", 2
    if not fresh_gps_received:
        return "no_live_gps", 3
    if requires_arrival:
        return "arrival_unconfirmed", 4
    return "time_limit", 0


def end_collection(
    ctx: WatchContext, st: JourneyState, reason: str, *, censor_arrival: bool = False,
) -> None:
    args = ctx.args
    if args.calibration_store and not ctx.calibration_terminal_called:
        ctx.calibration_terminal_called = True
        normalized_reason = str(reason or "incomplete").strip().casefold()
        lifecycle_status = {
            "arrival_confirmed": "completed",
            "no_service": "no_service",
            "no_gps": "no_gps",
            "identity_invalid": "identity_invalid",
            "assignment_changed": "identity_invalid",
            "target_changed": "identity_invalid",
            "arrival_unconfirmed": "arrival_unconfirmed",
        }.get(normalized_reason, "incomplete")
        try:
            post_completion_calibration_hook(
                service_date=ctx.service_date,
                calibration_store=Path(args.calibration_store).expanduser() / str(st.forecast_direction),
                journal_path=args.journal,
                direction=st.forecast_direction,
                target_identity=ctx.calibration_target_hash,
                status=lifecycle_status,
                effective_evidence=lifecycle_status == "completed",
            )
        except Exception:
            # Calibration is an optional terminal side effect and must
            # never change collector success/failure semantics.
            pass
    if (
        st.collection_ended
        or not st.collection_started
        or not args.journal
        or not ctx.collection_lifecycle_owned
    ):
        return
    journal = Journal(args.journal.expanduser())
    try:
        if _journal_has_open_collection(
            journal,
            journey_id=st.journey_id,
            service_date=ctx.service_date,
            direction=st.forecast_direction,
        ):
            if censor_arrival:
                journal.record_event(
                    "arrival_unconfirmed",
                    journey_id=st.journey_id,
                    service_date=ctx.service_date,
                    direction=st.forecast_direction,
                    metadata={"reason": "collection_timeout"},
                )
            ended_metadata = {"reason": reason}
            ended_target_hash = _trip_target_identity_hash(st.trip)
            if ended_target_hash is not None:
                ended_metadata["targetIdentityHash"] = ended_target_hash
            journal.record_event(
                "collection_ended",
                journey_id=st.journey_id,
                service_date=ctx.service_date,
                direction=st.forecast_direction,
                metadata=ended_metadata,
            )
    finally:
        journal.close()
    st.collection_ended = True


def finish_collection(ctx: WatchContext, st: JourneyState, reason: str, *, censor_arrival: bool = False) -> None:
    if ctx.run_state is not None:
        ctx.run_state.finish(reason)
    end_collection(ctx, st, reason, censor_arrival=censor_arrival)


def timeout_exit(ctx: WatchContext, st: JourneyState) -> int:
    """Finish a bounded run that hit its deadline, returning its exit code."""
    reason, exit_code = collector_timeout_outcome(
        requires_arrival=ctx.args.until_arrival and not st.arrival_was_confirmed,
        api_responded=ctx.received_api_response,
        fresh_gps_received=ctx.received_fresh_gps,
    )
    finish_collection(ctx, st, reason, censor_arrival=reason == "arrival_unconfirmed")
    return exit_code


def max_duration_exit(ctx: WatchContext, st: JourneyState) -> int:
    if not ctx.args.json:
        print("Maximum collection duration reached; stopping.", file=sys.stderr)
    if st.arrival_was_confirmed:
        finish_collection(ctx, st, "arrival_confirmed")
        return 0
    return timeout_exit(ctx, st)


def _emit_outlook(ctx: WatchContext, outlook: OutlookResult, issued_at: dt.datetime) -> None:
    args, tk = ctx.args, ctx.tk
    if args.json:
        payload = outlook.to_dict() if args.watch else tk.persisted_or_fresh_envelope(outlook, args, now=issued_at)
        print(json.dumps(payload, separators=(",", ":")), flush=True)
    elif args.watch:
        tk.print_outlook(outlook)
    else:
        tk.print_eta_envelope(tk.persisted_or_fresh_envelope(outlook, args, now=issued_at))


def _bind_outlook_id(policy: ForecastIssuancePolicy, decision: IssueDecision, outlook: OutlookResult) -> None:
    if decision.should_issue and decision.opportunity_key and outlook.outlook_id:
        policy.bind_persisted_outlook_id(decision.opportunity_key, outlook.outlook_id)


def _save_issuance_state(
    ctx: WatchContext, st: JourneyState, decision: IssueDecision, outlook: OutlookResult,
) -> None:
    if ctx.run_state is not None:
        ctx.run_state.set_issuance_state({
            "lastOpportunityKey": decision.opportunity_key,
            "lastPrimaryCause": decision.primary_cause,
            "lastOutlookId": outlook.outlook_id,
            "lastStatusReason": decision.status_reason,
            "policyState": st.forecast_policy.checkpoint(),
            "curbPolicyState": st.curb_policy.checkpoint(),
            "transitionState": dict(st.transition_outcome_state),
        })


def _record_telemetry(ctx: WatchContext, st: JourneyState, sample: Dict[str, Any]) -> None:
    journal = Journal(ctx.args.journal.expanduser())
    try:
        journal.record_telemetry(
            ctx.tk.canonical_telemetry(
                sample,
                direction=st.forecast_direction,
                journey_id=st.journey_id,
                service_date=ctx.service_date,
            ),
            direction=st.forecast_direction,
        )
    finally:
        journal.close()


def _record_morning(ctx: WatchContext, st: JourneyState, sample: Dict[str, Any]) -> None:
    st.school_arrived_at = record_morning_sample(
        ctx.args.journal.expanduser(), sample,
        service_date=ctx.service_date, journey_id=st.journey_id,
        assignment_hash=assignment_target_hash(st.trip))


def _record_anchor(
    ctx: WatchContext, st: JourneyState, sample: Dict[str, Any], **extra: Any,
) -> None:
    ctx.tk.record_anchor_sample(
        ctx.args.journal.expanduser(), sample, service_date=ctx.service_date,
        direction=st.forecast_direction, journey_id=st.journey_id,
        assignment_hash=assignment_target_hash(st.trip),
        explicit_entries=ctx.explicit_route_entries, **extra,
    )


def _no_fix_sample(
    ctx: WatchContext, st: JourneyState, live_failure: bool, target: Dict[str, Any],
) -> Tuple[Dict[str, Any], bool]:
    sample = build_sample(st.trip, {})
    sample['_normalServiceDay'] = ctx.normal_service_day
    sample["telemetryState"] = "no_current_fix"
    # Once arrival is observed, a missing/retryable live response is
    # still a terminal observed-arrival status. Keep the tail label
    # for telemetry/logging, but do not reopen schedule evaluation.
    terminal_arrival = bool(
        st.arrival_was_confirmed or st.post_arrival_deadline is not None
    )
    sample["arrivalConfirmed"] = terminal_arrival
    if st.post_arrival_deadline is not None:
        st.departure_detector.update(sample)  # Missing telemetry breaks departure continuity.
    sample["collectionPhase"] = (
        "post_arrival_tail" if st.post_arrival_deadline is not None else "pre_arrival"
    )
    sample["predictionState"] = "blocked" if live_failure else "warming"
    sample["outlookStatusReason"] = (
        "source_unavailable" if live_failure else "no_current_fix"
    )
    availability = st.availability_monitor.update(
        dt.datetime.now().astimezone(),
        str(target.get("scheduled_time") or ""),
        False,
    )
    sample["alertCodes"] = availability["active"]
    sample["newAlertCodes"] = availability["new"]
    sample["journeyId"] = st.journey_id
    sample["serviceDate"] = ctx.service_date
    sample["direction"] = st.forecast_direction
    return sample, terminal_arrival


def _no_fix_evaluation(
    ctx: WatchContext, sample: Dict[str, Any], terminal_arrival: bool,
    live_failure: bool, target: Dict[str, Any], route_selection: Any, acquired_route: Any,
    issued_at: dt.datetime,
) -> CandidateEvaluation:
    args = ctx.args
    if terminal_arrival:
        return CandidateEvaluation(
            status="observed_arrival",
            method="observed_arrival",
            reason="arrival_confirmed",
            evidence_at=None,
            fix_at=None,
            evidence_status="not_applicable",
            baseline_applicability=False,
        )
    evaluation = route_evaluation = ctx.tk.evaluate_route_eta(
        sample, route_selection, acquired_route,
        now=issued_at, max_traffic_age_seconds=args.traffic_max_age,
        learner=ctx.history_model.learning,
    )
    apply_provenance(sample, route_evaluation)
    if evaluation.status == "insufficient_evidence" and not args.traffic_eta:
        evaluation = carry_provenance(ctx.tk.schedule_evaluation(
            service_date=ctx.service_date,
            target_stop_time=target.get("scheduled_time"),
            issued_at=issued_at,
            reason="source_unavailable" if live_failure else (evaluation.reason or "no_current_fix"),
            service_timezone=ctx.history_model.local_timezone,
        ), route_evaluation)
    return evaluation


def handle_no_fix(
    ctx: WatchContext, st: JourneyState, live_failure: bool, target: Dict[str, Any],
) -> Step:
    args, tk, run_state = ctx.args, ctx.tk, ctx.run_state
    if run_state is not None and not live_failure:
        run_state.record_api_response(has_live=False)
    sample, terminal_arrival = _no_fix_sample(ctx, st, live_failure, target)
    if args.watch and args.journal:
        _record_anchor(ctx, st, sample)
    if args.observe_through_school:
        _record_morning(ctx, st, sample)
    route_selection = select_route_plan(
        sample, journey_id=st.journey_id or "", target_id=target_identity_hash(sample.get("_targetIdentity")) or "",
        explicit_entries=ctx.explicit_route_entries, learner=ctx.history_model.learning, current_match=None,
    )
    acquired_route = st.route_traffic_controller.acquire(
        route_selection, now=dt.datetime.now(dt.timezone.utc),
        identity_state="missing", terminal=terminal_arrival,
    )
    capture_route_traffic_history(
        sample, acquired_route, now=dt.datetime.now(dt.timezone.utc),
    )
    if args.journal:
        _record_telemetry(ctx, st, sample)
    issued_at = dt.datetime.now(dt.timezone.utc)
    evaluation = _no_fix_evaluation(
        ctx, sample, terminal_arrival, live_failure, target,
        route_selection, acquired_route, issued_at,
    )
    causes = ["on_demand" if not args.watch else "scheduled"]
    causes.extend(
        value for value in str(sample.get("alertCodes") or "").split(";") if value
    )
    opportunity_key = (
        f"demand:{st.journey_id}:{uuid.uuid4()}"
        if not args.watch
        else f"sched:{st.journey_id}:geofence:{int(issued_at.timestamp() // 60)}"
    )
    outlook = outlook_from_evaluation(
        evaluation,
        sample,
        journey_id=st.journey_id,
        direction=st.forecast_direction,
        issued_at=issued_at,
        trigger=causes[0],
        causes=causes,
        opportunity_key=opportunity_key,
    )
    issue = st.forecast_policy.decide(outlook, causes, issued_at)
    record_prediction_attempt(
        args.journal, producer="tracker", attempted_at=issued_at,
        outlook=outlook, decision=issue, sample=sample, history_model=ctx.history_model,
        config=_attempt_config(args), evaluation=evaluation, route_selection=route_selection,
        traffic_result=acquired_route,
    )
    outlook = _persist_issued_outlook(args.journal, outlook, issue, now=issued_at)
    _bind_outlook_id(st.forecast_policy, issue, outlook)
    _save_issuance_state(ctx, st, issue, outlook)
    _emit_outlook(ctx, outlook, issued_at)
    # Availability alerts remain bounded by the monitor's ``new``
    # transition set.  Deliver them from the canonical no-fix path;
    # the notification is an operational side effect, not a legacy
    # stdout record.
    no_live_notification_codes = str(sample.get("newAlertCodes") or "")
    if args.notify and no_live_notification_codes:
        if not tk.deliver_local_notification(
            no_live_notification_codes,
            run_state=run_state,
        ) and args.debug:
            print(
                "[debug] Could not deliver local macOS notification.",
                file=sys.stderr,
            )
    if not args.watch:
        finish_collection(ctx, st, "one_shot")
        return LOOP_BREAK
    if tk.watch_deadline_reached(ctx.watch_started_at, args.max_minutes):
        return timeout_exit(ctx, st)
    tk.bounded_watch_sleep(
        min(30.0, max(MIN_INTERVAL, args.interval)),
        started_at=ctx.watch_started_at,
        max_minutes=args.max_minutes,
        post_arrival_deadline=st.post_arrival_deadline,
    )
    return LOOP_CONTINUE


@dataclass
class _LiveCycle:
    """One fresh-fix poll's intermediate results, passed between its steps."""

    sample: Dict[str, Any]
    telemetry_is_fresh: bool
    availability: Dict[str, Any]
    current_match: Any
    prediction_eligible: bool
    route_selection: Any = None
    acquired_route: Any = None
    evaluation_now: Optional[dt.datetime] = None
    arrival_confirmed: bool = False
    arrival_transition: bool = False
    departure_transition: bool = False


def _read_live_sample(
    ctx: WatchContext, st: JourneyState, live: Dict[str, Any], target: Dict[str, Any],
) -> _LiveCycle:
    args, run_state = ctx.args, ctx.run_state
    sample = build_sample(st.trip, live)
    if st.post_arrival_deadline is not None:
        sample["arrivalConfirmed"] = True
        sample["collectionPhase"] = "post_arrival_tail"
    sample['_normalServiceDay'] = ctx.normal_service_day
    sample["journeyId"] = st.journey_id
    telemetry_is_fresh = sample["telemetryState"] == "fresh"
    ctx.received_fresh_gps = ctx.received_fresh_gps or telemetry_is_fresh
    if run_state is not None:
        run_state.record_api_response(
            has_live=telemetry_is_fresh,
            observed_fix_at=sample.get("gpsLastUpdate"),
            telemetry_state=sample["telemetryState"],
        )
    availability = st.availability_monitor.update(
        dt.datetime.now().astimezone(),
        str(target.get("scheduled_time") or ""),
        telemetry_is_fresh,
    )
    sample["serviceDate"] = ctx.service_date
    current_match = match_current_route(
        sample, ctx.history_model.learning.journeys,
        previous_sample=st.previous_forecast_sample,
        local_timezone=ctx.history_model.local_timezone,
    )
    if args.watch and args.journal:
        _record_anchor(ctx, st, sample, current_match=current_match)
    sample["routeBaselineJourneys"] = current_match.route_journey_count
    sample["routeDistanceMiles"] = current_match.route_distance_miles
    prediction_eligible = bool(
        telemetry_is_fresh and sample.get("identityEvidenceState") == "matched"
        and not any(sample.get(key) for key in (
            "assignmentChanged", "targetChanged", "invalidTelemetry", "quarantined"))
        and st.post_arrival_deadline is None
    )
    sample["predictionState"] = "eligible" if prediction_eligible else "blocked"
    if run_state is not None:
        run_state.set_prediction(sample["predictionState"], None if prediction_eligible else "telemetry_or_identity_unavailable")
    return _LiveCycle(sample, telemetry_is_fresh, availability, current_match, prediction_eligible)


def _acquire_live_route(
    ctx: WatchContext, st: JourneyState, cyc: _LiveCycle, live: Dict[str, Any],
) -> None:
    """Acquire route traffic and describe it on the sample.

    Route traffic is a separate acquisition clock. A trusted fixed route can
    be measured even when the latest source fix is stale; only a fresh matched
    fix can become a live progress anchor.
    """
    sample = cyc.sample
    bus_lat = as_coordinate(live.get("latitude"), latitude=True)
    bus_lon = as_coordinate(live.get("longitude"), latitude=False)
    sample["serviceDate"] = ctx.service_date
    cyc.route_selection = select_route_plan(
        sample, journey_id=st.journey_id or "",
        target_id=target_identity_hash(sample.get("_targetIdentity")) or "",
        explicit_entries=ctx.explicit_route_entries, learner=ctx.history_model.learning,
        current_match=cyc.current_match,
    )
    fix_at = parse_server_time(sample.get("gpsLastUpdate"))
    matched_fix = (
        (bus_lat, bus_lon, fix_at)
        if cyc.telemetry_is_fresh and fix_at is not None
        and None not in (bus_lat, bus_lon)
        and sample.get("identityEvidenceState") == "matched"
        and not any(sample.get(key) for key in (
            "assignmentChanged", "targetChanged", "invalidTelemetry",
        ))
        else None
    )
    evaluation_now = dt.datetime.now(dt.timezone.utc)
    controller = st.route_traffic_controller
    cyc.acquired_route = controller.acquire(
        cyc.route_selection, now=evaluation_now,
        fresh_fix=matched_fix,
        identity_state=str(sample.get("identityEvidenceState") or "missing"),
        terminal=bool(sample.get("arrivalConfirmed") or st.post_arrival_deadline is not None),
    )
    cyc.evaluation_now = dt.datetime.now(dt.timezone.utc)
    capture_route_traffic_history(sample, cyc.acquired_route, now=cyc.evaluation_now)
    traffic_attempts = controller.attempts
    next_allowed_at = controller.next_allowed_at
    sample["trafficDisposition"] = {
        "state": "available" if cyc.acquired_route.evidence else "unavailable",
        "reasonCodes": [cyc.acquired_route.reason],
        "attempts": traffic_attempts,
        "maxRequests": controller.max_requests,
        "remainingRequests": max(0, controller.max_requests - traffic_attempts),
        "nextAllowedAt": next_allowed_at.isoformat(timespec="seconds") if next_allowed_at else None,
    }
    sample["arrivalNoticeQualityState"] = st.arrival_notice_quality_state
    sample["arrivalNoticeReadyThresholds"] = ";".join(
        str(value) for value in st.arrival_notice_ready_thresholds
    )


def _confirm_arrival(ctx: WatchContext, st: JourneyState, cyc: _LiveCycle) -> None:
    """Merge alerts, run the arrival/departure detectors, and note transitions."""
    args, sample = ctx.args, cyc.sample
    sample["alertCodes"] = merge_event_codes(
        sample.get("alertCodes"), cyc.availability.get("active")
    )
    sample["newAlertCodes"] = merge_event_codes(
        sample.get("newAlertCodes"), cyc.availability.get("new")
    )
    sample["newArrivalNoticeCodes"] = None
    if st.post_arrival_deadline is None:
        sample["arrivalConfirmed"] = (
            st.arrival_detector.update(sample) if cyc.prediction_eligible else False
        )
    else:
        sample["arrivalConfirmed"] = True
        sample["collectionPhase"] = "post_arrival_tail"
        sample["geofenceDepartureObserved"] = st.departure_detector.update(sample)
        if args.until_departure and not args.observe_through_school and sample["geofenceDepartureObserved"]:
            st.post_arrival_deadline = min(
                st.post_arrival_deadline,
                max(ctx.post_arrival_minimum or 0.0,
                    time.monotonic() + DEFAULT_DEPARTURE_BUFFER_MINUTES * 60),
            )
    cyc.arrival_confirmed = bool(sample["arrivalConfirmed"] or st.arrival_was_confirmed)
    cyc.arrival_transition = bool(sample["arrivalConfirmed"] and not st.arrival_outcome_recorded)
    cyc.departure_transition = bool(sample.get("geofenceDepartureObserved") and not st.departure_outcome_recorded)
    if cyc.arrival_transition:
        st.arrival_outcome_recorded = True
    if cyc.departure_transition:
        st.departure_outcome_recorded = True
    if cyc.arrival_confirmed and st.post_arrival_deadline is None:
        sample["collectionPhase"] = "arrival_confirmation"


def _evaluate_live(ctx: WatchContext, st: JourneyState, cyc: _LiveCycle) -> CandidateEvaluation:
    args, sample = ctx.args, cyc.sample
    # Use the post-provider evaluation instant for issuance.  The GPS
    # observation/fix and any traffic source anchors remain unchanged.
    issued_at = cyc.evaluation_now
    sample["issuedAt"] = issued_at.isoformat(timespec="microseconds")
    sample["serviceDate"] = ctx.service_date
    sample["direction"] = st.forecast_direction
    route_selection = cyc.route_selection
    evaluation = route_evaluation = ctx.tk.evaluate_route_eta(
        sample, route_selection, cyc.acquired_route,
        now=issued_at, max_traffic_age_seconds=args.traffic_max_age,
        learner=ctx.history_model.learning,
        current_match=cyc.current_match,
    )
    apply_provenance(sample, route_evaluation)
    identity_state = str(sample.get("identityEvidenceState") or "missing").strip().casefold()
    if cyc.arrival_confirmed:
        evaluation = CandidateEvaluation(
            status="observed_arrival", method="observed_arrival", reason="arrival_confirmed",
            evidence_at=issued_at, fix_at=parse_server_time(sample.get("gpsLastUpdate")),
        )
    elif identity_state == "mismatch" or any(sample.get(key) for key in (
        "assignmentChanged", "targetChanged", "quarantined",
    )) or (sample.get("invalidTelemetry") and evaluation.method not in {
        "route_traffic_conditional", "remaining_journey_historical", "historical_arrival_baseline"
    }):
        evaluation = ctx.tk.schedule_evaluation(
            service_date=ctx.service_date, target_stop_time=sample.get("targetStopTime"),
            issued_at=issued_at, reason="vehicle_identity_quarantined_schedule_only",
            service_timezone=ctx.history_model.local_timezone,
        )
    elif evaluation.status == "insufficient_evidence" and not args.traffic_eta:
        evaluation = ctx.tk.schedule_evaluation(
            service_date=ctx.service_date, target_stop_time=sample.get("targetStopTime"),
            issued_at=issued_at, reason=evaluation.reason or "route_evidence_unavailable",
            service_timezone=ctx.history_model.local_timezone,
        )
    # A substituted evaluation keeps the route estimator's provenance,
    # which is what the saved outlook reports for traffic and journey.
    evaluation = carry_provenance(evaluation, route_evaluation)
    current_pause = None
    typical_pause_seconds = 0.0
    if route_selection.current_waypoint_index is not None and route_selection.current_wait_source:
        index = route_selection.current_waypoint_index
        current_pause = route_selection.waypoints[index].waypoint_id
        typical_pause_seconds = route_selection.plan.stops[index].dwell_seconds
    diagnostics = (st.route_monitor.observe(
        sample, cyc.current_match, arrival_at=evaluation.arrival_at,
        pause_id=current_pause, typical_dwell_seconds=typical_pause_seconds,
        departure_window_end=(route_selection.plan.stops[0].departure_floor_at
                              if route_selection.plan is not None else None),
    ) if st.post_arrival_deadline is None else {})
    sample["alertCodes"] = merge_event_codes(sample.get("alertCodes"), diagnostics.get("alertCodes"))
    sample["newAlertCodes"] = merge_event_codes(sample.get("newAlertCodes"), diagnostics.get("newAlertCodes"))
    return evaluation


def _issue_curb_outlook(
    ctx: WatchContext, st: JourneyState, cyc: _LiveCycle, evaluation: CandidateEvaluation,
    outlook: OutlookResult, adjustment: Dict[str, Any], trigger_causes: List[str],
) -> None:
    """Issue the curb opportunity, a distinct target learned from same-journey outcomes."""
    args, issued_at = ctx.args, cyc.evaluation_now
    curb_outlook = _curb_outlook(outlook, adjustment)
    curb_outlook, curb_decision = st.curb_policy.decide_inherited_opportunity(
        curb_outlook, trigger_causes, issued_at
    )
    record_prediction_attempt(
        args.journal, producer="tracker_curb", attempted_at=issued_at,
        outlook=curb_outlook, decision=curb_decision, sample=cyc.sample,
        history_model=ctx.history_model, config=_attempt_config(args), evaluation=evaluation,
        route_selection=cyc.route_selection, traffic_result=cyc.acquired_route,
        decision_inputs={"curbAdjustment": adjustment},
    )
    persisted_curb = _persist_issued_outlook(
        args.journal,
        curb_outlook,
        curb_decision,
        now=issued_at,
    )
    _bind_outlook_id(st.curb_policy, curb_decision, persisted_curb)


def _record_transition(
    ctx: WatchContext, st: JourneyState, cyc: _LiveCycle, journal: Journal,
) -> None:
    sample = cyc.sample
    fix_time = parse_server_time(sample["gpsLastUpdate"])
    if fix_time is None:
        raise ValueError("transition outcome requires a valid GPS fix")
    target_event = "geofence" if cyc.arrival_transition else "departure"
    record_transition_outcome_once(
        journal,
        sample["gpsLastUpdate"],
        service_date=fix_time.astimezone(zone()).date().isoformat(),
        direction=st.forecast_direction,
        target_event=target_event,
        uncertainty_minutes=ctx.args.interval / 60,
        journey_id=st.journey_id,
        transition_state=st.transition_outcome_state,
        prediction_state=sample.get("predictionState"),
        identity_evidence_state=sample.get("identityEvidenceState"),
        target_identity_hash=target_identity_hash(sample.get("_targetIdentity")),
    )


def _issue_live_outlook(
    ctx: WatchContext, st: JourneyState, cyc: _LiveCycle, evaluation: CandidateEvaluation,
) -> OutlookResult:
    """Decide, record, and persist the geofence outlook (and curb/transition follow-ups)."""
    args, sample, issued_at = ctx.args, cyc.sample, cyc.evaluation_now
    previous = st.previous_forecast_sample
    provider_evidence_id = (
        f"route-v1:{sample['_routeEvidenceId']}"
        if sample.get("_routeEvidenceId") else None
    )
    previous_provider_evidence_id = (
        f"route-v1:{previous['_routeEvidenceId']}"
        if isinstance(previous, dict)
        and previous.get("_routeEvidenceId") else None
    )
    outlook = outlook_from_evaluation(
        evaluation, sample, journey_id=st.journey_id, direction=st.forecast_direction,
        issued_at=issued_at, trigger="scheduled", causes=(), opportunity_key=None,
    )
    outlook, forecast_decision = st.forecast_policy.decide_observation(
        outlook,
        issued_at,
        watch=args.watch,
        previous_observation=bool(previous),
        provider_evidence_id=provider_evidence_id,
        previous_provider_evidence_id=previous_provider_evidence_id,
        alert_causes=str(sample.get("newAlertCodes") or "").split(";"),
        distance_miles=sample.get("straightLineMiles"),
        target_clock=sample.get("targetStopTime"),
    )
    record_prediction_attempt(
        args.journal, producer="tracker_geofence", attempted_at=issued_at,
        outlook=outlook, decision=forecast_decision, sample=sample,
        history_model=ctx.history_model, config=_attempt_config(args), evaluation=evaluation,
        route_selection=cyc.route_selection, traffic_result=cyc.acquired_route,
        decision_inputs={
            "watch": bool(args.watch), "previousObservation": bool(previous),
            "providerEvidenceId": provider_evidence_id,
            "previousProviderEvidenceId": previous_provider_evidence_id,
            "alertCauses": str(sample.get("newAlertCodes") or "").split(";"),
            "distanceMiles": sample.get("straightLineMiles"),
            "targetClock": sample.get("targetStopTime"),
        },
    )
    trigger_causes = list(outlook.trigger.get("causes") or ())
    st.previous_forecast_sample = dict(sample)
    sample["outlookKind"] = outlook.outlook_kind
    sample["outlookStatusReason"] = outlook.status_reason
    sample["direction"] = st.forecast_direction
    sample["newArrivalNoticeCodes"] = ";".join(
        st.arrival_notice_monitor.update(outlook)
        if cyc.prediction_eligible and st.post_arrival_deadline is None else []
    )
    if ctx.run_state is not None:
        ctx.run_state.set_threshold_state(st.arrival_notice_monitor.snapshot_state())
    if args.journal:
        journal = Journal(args.journal.expanduser())
        try:
            outlook = _persist_issued_outlook(
                args.journal,
                outlook,
                forecast_decision,
                now=issued_at,
            )
            _bind_outlook_id(st.forecast_policy, forecast_decision, outlook)
            # Curb never replaces the geofence result or its selection key.
            adjustment = journal.curb_adjustment(
                st.forecast_direction, ctx.service_date
            )
            if adjustment and outlook.outlook_kind in {
                "point_forecast", "bounds_only", "declared_schedule"
            }:
                try:
                    _issue_curb_outlook(ctx, st, cyc, evaluation, outlook, adjustment, trigger_causes)
                except ValueError as error:
                    # The curb outlook is derived from the geofence outlook
                    # already saved above. A rejected curb record must not
                    # stop live collection.
                    print(f"curb outlook not recorded: {error}", file=sys.stderr, flush=True)
            if cyc.arrival_transition or cyc.departure_transition:
                _record_transition(ctx, st, cyc, journal)
        finally:
            journal.close()
    # Save issuance state after any journal receipt ID has been bound.
    # This also keeps policy state durable for collectors without a
    # journal, where there is no receipt to bind.
    _save_issuance_state(ctx, st, forecast_decision, outlook)
    return outlook


def _log_sample(ctx: WatchContext, st: JourneyState, cyc: _LiveCycle) -> None:
    args, sample = ctx.args, cyc.sample
    sample_logged = False
    if (
        args.log
        and cyc.telemetry_is_fresh
        and sample["collectionPhase"] != "post_arrival_tail"
    ):
        append_csv(args.log, sample)
        sample_logged = True
    if (
        args.post_arrival_log
        and sample["collectionPhase"] == "post_arrival_tail"
        and cyc.telemetry_is_fresh
    ):
        append_csv(
            args.post_arrival_log,
            sample,
            required_fields=("collectionPhase",),
        )
        sample_logged = True
    if ctx.run_state is not None and sample_logged:
        ctx.run_state.record_sample(arrival_confirmed=cyc.arrival_confirmed)
    elif ctx.run_state is not None and cyc.arrival_confirmed:
        ctx.run_state.record_arrival_confirmation()


def _latch_arrival(ctx: WatchContext, st: JourneyState, cyc: _LiveCycle) -> Step:
    """Start the bounded post-arrival tail once arrival is first confirmed."""
    args = ctx.args
    if not (args.until_arrival and cyc.arrival_confirmed and st.post_arrival_deadline is None):
        return None
    st.arrival_was_confirmed = True
    ctx.post_arrival_minimum = time.monotonic() + args.post_arrival_minutes * 60
    st.post_arrival_deadline = ctx.morning_observation_deadline if args.observe_through_school else min(
        time.monotonic() + (
            max(args.post_arrival_minutes, 20.0)
            if args.until_departure else args.post_arrival_minutes
        ) * 60.0,
        (
            ctx.watch_started_at + args.max_minutes * 60.0
            if args.max_minutes is not None
            else float("inf")
        ),
    )
    if not args.json:
        print(
            "Arrival confirmed; collecting post-arrival tail.",
            file=sys.stderr,
        )
    if st.post_arrival_deadline <= time.monotonic():
        finish_collection(ctx, st, "arrival_confirmed")
        return LOOP_BREAK
    return None


def handle_live_fix(
    ctx: WatchContext, st: JourneyState, live: Dict[str, Any], target: Dict[str, Any],
) -> Step:
    args, tk = ctx.args, ctx.tk
    cyc = _read_live_sample(ctx, st, live, target)
    _acquire_live_route(ctx, st, cyc, live)
    # Receipt-ordered telemetry is durable before any model or
    # outlook work, including the route-anomaly evaluator.  A failed
    # evaluator must not erase quarantine/arrival/invalid evidence.
    if args.journal:
        _record_telemetry(ctx, st, cyc.sample)
    _confirm_arrival(ctx, st, cyc)
    evaluation = _evaluate_live(ctx, st, cyc)
    outlook = _issue_live_outlook(ctx, st, cyc, evaluation)
    if args.observe_through_school:
        _record_morning(ctx, st, cyc.sample)
    _emit_outlook(ctx, outlook, cyc.evaluation_now)
    _log_sample(ctx, st, cyc)
    new_notification_codes = ";".join(
        str(cyc.sample.get(key) or "")
        for key in ("newAlertCodes", "newArrivalNoticeCodes")
        if cyc.sample.get(key)
    )
    if args.notify and new_notification_codes:
        if not tk.deliver_local_notification(
            new_notification_codes,
            cyc.sample,
            run_state=ctx.run_state,
        ) and args.debug:
            print("[debug] Could not deliver local macOS notification.", file=sys.stderr)
    return _latch_arrival(ctx, st, cyc)
