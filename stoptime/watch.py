"""Starting a collection and running its per-iteration loop for --watch and one-shot reads."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from stoptime.household import zone
from stoptime.errors import DataSourceError, StopTimeError, is_retryable_source_error
from stoptime.collection_lifecycle import (
    _journal_has_open_collection,
    _record_collection_event,
    _trip_target_identity_hash,
)
from stoptime.eta_policy import target_identity_hash
from stoptime.history import _target_identity as history_target_identity
from stoptime.journal import Journal
from stoptime.morning_status import MorningStatusStore
from stoptime.outcomes import record_morning_sample
from stoptime.route_matching import RouteMonitor
from stoptime.route_plan import load_private_route_plans
from stoptime.run_state import CollectorRunState, read_run_state
from stoptime.sample import build_sample
from stoptime.stall_watch import StallWatch, cycle_limit_seconds, stall_log_path
from stoptime.telemetry import parse_server_time
from stoptime.trips import (
    _trip_target_stop,
    as_coordinate,
    assignment_target_hash,
    canonical_direction,
    choose_trip,
    trip_assignment_fingerprint,
    trip_label,
)
from stoptime.watch_cycles import (
    end_collection,
    finish_collection,
    handle_live_fix,
    handle_no_fix,
    max_duration_exit,
)
from stoptime.watch_state import (
    JourneyState,
    LOOP_BREAK,
    LOOP_CONTINUE,
    new_journey_state,
    Step,
    WatchContext,
)


def _save_planning_context(ctx: WatchContext, trip: Dict[str, Any], failure_message: str) -> None:
    """Save approved trip context and opt-in locally for application-side planning."""
    from stoptime.predeparture_service import save_context

    try:
        save_context(build_sample(trip, {}), assignment_target_hash(trip),
                     ctx.args.journal.expanduser().parent,
                     traffic_settings=ctx.planning_traffic_settings)
    except (OSError, ValueError):
        print(failure_message, file=sys.stderr)


def _bind_journey_identity(
    ctx: WatchContext, direction: str, target_hash: str, journey_id: Optional[str],
) -> Tuple[Optional[str], bool]:
    """Bind (watch) or read-only adopt (one-shot) the run's journey identity."""
    args = ctx.args
    if ctx.run_state is not None and args.watch:
        return ctx.run_state.bind_identity(
            service_date=ctx.service_date,
            direction=direction,
            assignment_target_hash=target_hash,
        ), False
    adopted_active = False
    if args.state_file:
        # A one-shot read may observe an active collector, but it must not
        # mutate that collector's state or acquire its lease.  Adoption is
        # deliberately read-only and requires exact identity plus a 90s
        # heartbeat; otherwise this request gets an independent UUID.
        adopted = CollectorRunState(args.state_file).adopt_active(
            service_date=ctx.service_date,
            direction=direction,
            assignment_target_hash=target_hash,
            max_age_seconds=90.0,
        )
        if adopted:
            journey_id = adopted
            adopted_active = True
        ctx.run_state = None
    return journey_id, adopted_active


def _print_active_outlook(ctx: WatchContext, journey_id: Optional[str], direction: str) -> bool:
    """Print the adopted collector's current outlook if it has a fresh one."""
    journal = Journal(ctx.args.journal.expanduser(), read_only=True)
    try:
        current = journal.current_eta_result(
            str(journey_id), ctx.service_date, direction, "geofence",
            max_age_seconds=180.0,
        )
    finally:
        journal.close()
    if current is None:
        return False
    if ctx.args.json:
        print(json.dumps(current, separators=(",", ":")), flush=True)
    else:
        ctx.tk.print_eta_envelope(current)
    return True


def _begin_morning_observation(
    ctx: WatchContext,
    trip: Dict[str, Any],
    direction: str,
    journey_id: Optional[str],
    persisted_state: Optional[Dict[str, Any]],
    original_start: Optional[dt.datetime],
    original_deadline: Optional[dt.datetime],
) -> Optional[Any]:
    """Pin the morning school-observation deadline across restarts.

    Returns the school-arrival time if it was already observed.
    """
    args = ctx.args
    if direction != "toSchool":
        raise StopTimeError("--observe-through-school is morning only.")
    now = dt.datetime.now(dt.timezone.utc)
    started = parse_server_time((persisted_state or {}).get("startedAt"))
    started = started or now - dt.timedelta(seconds=max(0.0, time.monotonic() - ctx.watch_started_at))
    started = min(started, original_start) if original_start else started
    deadline = started + dt.timedelta(minutes=args.max_minutes)
    deadline = min(deadline, original_deadline) if original_deadline else deadline
    store = MorningStatusStore(args.journal.expanduser(), initialize=True)
    try:
        deadline = store.begin(build_sample(trip, {}), service_date=ctx.service_date,
                               journey_id=journey_id, assignment_hash=assignment_target_hash(trip),
                               deadline=deadline)
    finally:
        store.close()
    remaining = (deadline - now).total_seconds()
    ctx.morning_observation_deadline = time.monotonic() + remaining
    # The persisted maximum also bounds pre-pickup collection on restart.
    ctx.watch_started_at = ctx.morning_observation_deadline - args.max_minutes * 60.0
    return record_morning_sample(
        args.journal.expanduser(), build_sample(trip, {}),
        service_date=ctx.service_date, journey_id=journey_id,
        assignment_hash=assignment_target_hash(trip), observe=False)


def _start_collection_lifecycle(ctx: WatchContext, st: JourneyState) -> None:
    """Journal one collection_started event per exact journey.

    Lifecycle is separate from stdout: operational events are evidence for
    availability, not an older response schema.  A resumed active run reuses
    its existing start event.
    """
    args = ctx.args
    if not (args.journal and ctx.collection_lifecycle_owned):
        return
    journal = Journal(args.journal.expanduser())
    try:
        st.collection_started = _journal_has_open_collection(
            journal,
            journey_id=st.journey_id,
            service_date=ctx.service_date,
            direction=st.forecast_direction,
        )
        if not st.collection_started:
            lifecycle_metadata = {"mode": "watch" if args.watch else "one_shot"}
            lifecycle_target_hash = _trip_target_identity_hash(st.trip)
            if lifecycle_target_hash is not None:
                lifecycle_metadata["targetIdentityHash"] = lifecycle_target_hash
            journal.record_event(
                "collection_started",
                journey_id=st.journey_id,
                service_date=ctx.service_date,
                direction=st.forecast_direction,
                metadata=lifecycle_metadata,
            )
            st.collection_started = True
    finally:
        journal.close()


def _previous_journal_fix(args: argparse.Namespace, direction: str) -> Any:
    if not args.journal:
        return None
    journal = Journal(args.journal.expanduser())
    try:
        # The journal's receipt-ordered observation query is the only
        # source used to seed the policy's reusable-fix cursor.
        latest_telemetry = journal.latest_received_observation(direction)
        return latest_telemetry.get("fix_at") if latest_telemetry else None
    finally:
        journal.close()


def run_collection(
    ctx: WatchContext,
    trips: List[Dict[str, Any]],
    *,
    journey_id: Optional[str],
    route_monitor: RouteMonitor,
    original_morning_start: Optional[dt.datetime],
    original_morning_deadline: Optional[dt.datetime],
) -> int:
    """Select the trip, bind its journey identity, and run the polling loop."""
    args, run_state = ctx.args, ctx.run_state
    trip = choose_trip(trips, args.trip)
    direction = canonical_direction(trip.get("direction"))
    if direction is None:
        raise StopTimeError("Selected trip has no canonical toSchool/fromSchool direction; cannot evaluate traffic ETA.")
    if args.watch:
        ctx.tk._retire_assignment_recovery(args, direction)
    ctx.service_date = dt.datetime.now(zone()).date().isoformat()
    ctx.planning_traffic_settings = {
        "enabled": bool(args.traffic_eta),
        "routePlan": str(args.route_plan.expanduser().resolve()) if args.route_plan else None,
        "stateFile": str(args.state_file.expanduser().resolve()) if args.state_file else None,
        "intervalSeconds": args.traffic_every,
        "maxRequests": args.traffic_max_requests,
        "profile": args.leg_traffic_profile,
    }
    if args.journal:
        _save_planning_context(ctx, trip, "Pre-departure context could not be saved.")
    journey_id, adopted = _bind_journey_identity(ctx, direction, assignment_target_hash(trip), journey_id)
    run_state = ctx.run_state
    if adopted and args.journal and not args.refresh_eta and _print_active_outlook(ctx, journey_id, direction):
        return 0
    persisted_state = (
        read_run_state(args.state_file)
        if args.state_file and (args.watch or adopted) else None
    )
    if args.watch and persisted_state and args.max_minutes is not None:
        # A restarted collector resumes the original journey's wall-clock cap.
        started = parse_server_time(persisted_state.get("startedAt"))
        if started is not None:
            elapsed = max(0.0, (dt.datetime.now(dt.timezone.utc) - started).total_seconds())
            ctx.watch_started_at = time.monotonic() - elapsed
    school_arrived_at = None
    if args.observe_through_school:
        school_arrived_at = _begin_morning_observation(
            ctx, trip, direction, journey_id, persisted_state,
            original_morning_start, original_morning_deadline)
    previous_fix_at = _previous_journal_fix(args, direction)
    if not args.json:
        print(f"Selected trip: {trip_label(trip)}", file=sys.stderr)
    if run_state is not None and args.traffic_eta and args.leg_traffic_profile == "disabled":
        run_state.configure_direct_traffic_budget(
            interval_seconds=args.traffic_every, max_attempts=args.traffic_max_requests,
        )
    try:
        ctx.explicit_route_entries = load_private_route_plans(getattr(args, "route_plan", None))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise StopTimeError(f"Private route plan is invalid: {exc}") from None
    st = new_journey_state(ctx, trip, direction, journey_id, route_monitor)
    st.school_arrived_at = school_arrived_at
    st.resume(persisted_state, previous_fix_at)
    ctx.last_trip_refresh = time.monotonic()
    if st.arrival_was_confirmed and args.until_arrival:
        # A resumed run inherits the observed-arrival latch.  It may capture a
        # bounded tail, but it must never reopen the pre-arrival forecast path.
        ctx.post_arrival_minimum = time.monotonic()
        st.post_arrival_deadline = (
            ctx.morning_observation_deadline if args.observe_through_school
            else ctx.post_arrival_minimum + args.post_arrival_minutes * 60.0)
    ctx.collection_lifecycle_owned = not adopted
    _start_collection_lifecycle(ctx, st)
    return _collect(ctx, st)


def _check_stop(ctx: WatchContext, st: JourneyState) -> Step:
    args = ctx.args
    if st.school_arrived_at is not None:
        finish_collection(ctx, st, "arrival_confirmed")
        return LOOP_BREAK
    if st.post_arrival_deadline is not None and time.monotonic() >= st.post_arrival_deadline:
        if not args.json:
            print("Post-arrival capture window complete; stopping.", file=sys.stderr)
        finish_collection(ctx, st, "arrival_confirmed")
        return LOOP_BREAK
    if args.watch and ctx.tk.watch_deadline_reached(ctx.watch_started_at, args.max_minutes):
        return max_duration_exit(ctx, st)
    return None


def _apply_assignment_change(
    ctx: WatchContext, st: JourneyState, refreshed_trip: Dict[str, Any],
) -> None:
    """Close the old exact journey and start the replacement assignment's."""
    args = ctx.args
    # All scoped prediction/arrival state belongs to the replacement journey
    # only, so the old journey is closed before the new one is bound.
    end_collection(ctx, st, "assignment_changed")
    direction = canonical_direction(refreshed_trip.get("direction"))
    if direction is None:
        raise StopTimeError("Refreshed trip has no canonical toSchool/fromSchool direction; cannot evaluate traffic ETA.")
    journey_id = st.journey_id
    if ctx.run_state is not None:
        journey_id = ctx.run_state.bind_identity(
            service_date=ctx.service_date,
            direction=direction,
            assignment_target_hash=assignment_target_hash(refreshed_trip),
        )
    st.reset_for_assignment(ctx, refreshed_trip, direction, journey_id)
    if args.observe_through_school:
        if direction != "toSchool":
            raise StopTimeError("--observe-through-school is morning only.")
        remaining = max(0.0, ctx.morning_observation_deadline - time.monotonic())
        store = MorningStatusStore(args.journal.expanduser(), initialize=True)
        try:
            store.begin(build_sample(st.trip, {}), service_date=ctx.service_date,
                        journey_id=st.journey_id, assignment_hash=assignment_target_hash(st.trip),
                        deadline=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=remaining))
        finally:
            store.close()
    if args.journal:
        _record_collection_event(
            args.journal,
            "collection_started",
            journey_id=st.journey_id,
            service_date=ctx.service_date,
            direction=st.forecast_direction,
            reason="assignment_changed",
            target_identity_hash_value=_trip_target_identity_hash(st.trip),
        )
        st.collection_started = True
    if args.debug:
        print(
            "[debug] Trip assignment changed; reset live ETA, "
            "arrival, route-alert, and notice evidence.",
            file=sys.stderr,
        )


def _refresh_trip(ctx: WatchContext, st: JourneyState, now_mono: float) -> Step:
    args, tk = ctx.args, ctx.tk
    refreshed = ctx.client.get_trips(ctx.student)
    refreshed_trip = choose_trip(refreshed, args.trip) if refreshed else None
    if refreshed_trip is None:
        ctx.assignment_discovery_pending = True
        tk._assignment_recovery(args, ctx.client, ctx.student, st.forecast_direction, ctx.email,
                                deadline=ctx.recovery_deadline())
        tk.emit_transient_api_retry(args=args, monitor=ctx.api_failure_monitor,
                                    stage="trip_refresh", run_state=ctx.run_state)
        ctx.last_trip_refresh = now_mono
        tk.bounded_watch_sleep(max(30.0, args.interval), started_at=ctx.watch_started_at,
                               max_minutes=args.max_minutes)
        return LOOP_CONTINUE
    if ctx.assignment_discovery_pending:
        tk._retire_assignment_recovery(args, st.forecast_direction)
    ctx.assignment_discovery_pending = False
    if trip_assignment_fingerprint(refreshed_trip) != st.assignment_fingerprint:
        _apply_assignment_change(ctx, st, refreshed_trip)
    else:
        st.trip = refreshed_trip
    if args.journal:
        _save_planning_context(ctx, st.trip, "Historical prediction context could not be saved.")
    return None


def _refresh_assignment(ctx: WatchContext, st: JourneyState) -> Step:
    """Occasionally re-read trips in case today's vehicle assignment changes."""
    args, tk = ctx.args, ctx.tk
    now_mono = time.monotonic()
    # Keep the confirmed assignment pinned through the short post-arrival
    # tail. Refreshing here could relabel tail samples as a new trip and
    # leak them into the pre-arrival ETA history.
    if not (
        args.watch
        and st.post_arrival_deadline is None
        and (ctx.assignment_discovery_pending or now_mono - ctx.last_trip_refresh >= 600)
    ):
        return None
    try:
        step = _refresh_trip(ctx, st, now_mono)
        if step is not None:
            return step
    except DataSourceError as exc:
        if not is_retryable_source_error(exc):
            raise
        tk.emit_transient_api_retry(
            args=args, monitor=ctx.api_failure_monitor,
            stage="trip_refresh", run_state=ctx.run_state,
        )
        ctx.assignment_discovery_pending = True
        tk._assignment_recovery(args, ctx.client, ctx.student, st.forecast_direction, ctx.email,
                                deadline=ctx.recovery_deadline())
    ctx.last_trip_refresh = now_mono
    return None


def _wait_for_assignment(ctx: WatchContext, st: JourneyState) -> Step:
    if not ctx.assignment_discovery_pending:
        return None
    ctx.tk.bounded_watch_sleep(max(30.0, ctx.args.interval), started_at=ctx.watch_started_at,
                               max_minutes=ctx.args.max_minutes)
    return LOOP_CONTINUE


def _poll_once(ctx: WatchContext, st: JourneyState) -> Step:
    """Read the live bus once and handle it (no-fix or fresh sample)."""
    args, run_state = ctx.args, ctx.run_state
    live_failure = False
    try:
        live = ctx.client.get_live_bus(ctx.student, st.trip)
    except DataSourceError as exc:
        if not is_retryable_source_error(exc):
            raise
        # A retryable failure has one canonical no-fix result for both
        # one-shot and watch callers.  Only watch mode may loop for a
        # retry; one-shot returns through the normal independent status
        # outlook below without another provider request.
        live_failure = True
        live = None
        if args.watch and run_state is not None:
            run_state.record_transient_failure("live_gps")
        ctx.api_failure_monitor.update(failed=True)
    else:
        ctx.api_failure_monitor.update(failed=False)
        ctx.received_api_response = True
        if args.watch and st.post_arrival_deadline is None:
            ctx.tk._seed_assignment_recovery(args, ctx.client, ctx.student, st.trip, live, ctx.email)
    target = _trip_target_stop(st.trip)
    target_identity = history_target_identity(
        as_coordinate(target.get("latitude"), latitude=True),
        as_coordinate(target.get("longitude"), latitude=False),
        target.get("scheduled_time"),
    )
    ctx.calibration_target_hash = target_identity_hash(target_identity)
    if not live:
        return handle_no_fix(ctx, st, live_failure, target)
    return handle_live_fix(ctx, st, live, target)


def _finish_iteration(ctx: WatchContext, st: JourneyState) -> Step:
    args = ctx.args
    if st.school_arrived_at is not None:
        finish_collection(ctx, st, "arrival_confirmed")
        return LOOP_BREAK
    if not args.watch:
        return LOOP_BREAK
    if ctx.tk.watch_deadline_reached(ctx.watch_started_at, args.max_minutes):
        return max_duration_exit(ctx, st)
    ctx.tk.bounded_watch_sleep(
        args.interval,
        started_at=ctx.watch_started_at,
        max_minutes=args.max_minutes,
        post_arrival_deadline=st.post_arrival_deadline,
    )
    return LOOP_CONTINUE


_ITERATION_STEPS = (_check_stop, _refresh_assignment, _wait_for_assignment, _poll_once)


def _collect(ctx: WatchContext, st: JourneyState) -> int:
    args = ctx.args
    stall_watch: Optional[StallWatch] = None
    if args.watch and getattr(args, "error_log", None):
        stall_watch = StallWatch(stall_log_path(args.error_log), cycle_limit_seconds(args.interval))
    try:
        while True:
            if stall_watch is not None:
                stall_watch.mark_cycle()
            step: Step = None
            for run_step in _ITERATION_STEPS:
                step = run_step(ctx, st)
                if step is not None:
                    break
            else:
                step = _finish_iteration(ctx, st)
            if step == LOOP_CONTINUE:
                continue
            if step == LOOP_BREAK:
                break
            return step  # type: ignore[return-value]
    finally:
        if stall_watch is not None:
            stall_watch.close()
    end_collection(
        ctx, st,
        "one_shot" if not args.watch else ("arrival_confirmed" if st.arrival_was_confirmed else "time_limit"),
    )
    return 0
