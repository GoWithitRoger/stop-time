"""Per-journey and run-wide state for the collection loop."""

from __future__ import annotations

import argparse
import datetime as dt
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

from stoptime.availability import AvailabilityMonitor, ServiceFailureMonitor
from stoptime.forecasting import ForecastIssuancePolicy
from stoptime.history import HistoryModel
from stoptime.notices import ArrivalNoticeMonitor
from stoptime.route_acquisition import RouteTrafficController
from stoptime.route_matching import RouteMonitor
from stoptime.run_state import CollectorRunState
from stoptime.sample import ArrivalDetector, GeofenceDepartureDetector
from stoptime.trips import trip_assignment_fingerprint


def configure_arrival_notices(
    thresholds: List[float],
) -> Tuple[str, List[int], ArrivalNoticeMonitor]:
    # The historical evaluator's offline backtest does not validate the new
    # route estimator. Keep notices closed until issued-outlook scoring does.
    state = "not_calibrated_for_route_eta" if thresholds else "not_requested"
    ready_thresholds: List[int] = []
    monitor = ArrivalNoticeMonitor(
        thresholds,
        quality_ready=bool(ready_thresholds),
        allowed_thresholds=ready_thresholds,
    )
    return state, ready_thresholds, monitor


# Loop control returned by the per-iteration steps below.  An int is an exit
# code for the whole run; None means "carry on to the next step".
LOOP_CONTINUE = "continue"
LOOP_BREAK = "break"
Step = Union[None, str, int]


@dataclass
class JourneyState:
    """Everything scoped to one exact vehicle assignment.

    A changed assignment starts a replacement journey, so all of this is
    rebuilt together by ``reset_for_assignment``.
    """

    trip: Dict[str, Any]
    forecast_direction: str
    journey_id: Optional[str]
    assignment_fingerprint: Tuple[str, ...]
    forecast_policy: ForecastIssuancePolicy
    curb_policy: ForecastIssuancePolicy
    route_traffic_controller: RouteTrafficController
    arrival_detector: ArrivalDetector
    departure_detector: GeofenceDepartureDetector
    availability_monitor: AvailabilityMonitor
    route_monitor: RouteMonitor
    arrival_notice_quality_state: str
    arrival_notice_ready_thresholds: List[int]
    arrival_notice_monitor: ArrivalNoticeMonitor
    previous_forecast_sample: Optional[Dict[str, Any]] = None
    arrival_was_confirmed: bool = False
    arrival_outcome_recorded: bool = False
    departure_outcome_recorded: bool = False
    transition_outcome_state: Dict[str, Any] = field(
        default_factory=lambda: {"geofenceRecorded": False, "departureRecorded": False}
    )
    post_arrival_deadline: Optional[float] = None
    school_arrived_at: Optional[Any] = None
    collection_started: bool = False
    collection_ended: bool = False

    def reset_for_assignment(
        self,
        ctx: "WatchContext",
        trip: Dict[str, Any],
        forecast_direction: str,
        journey_id: Optional[str],
    ) -> None:
        """Replace every per-journey field with a fresh replacement journey."""
        replacement = new_journey_state(ctx, trip, forecast_direction, journey_id)
        vars(self).update(vars(replacement))

    def resume(self, persisted_state: Optional[Dict[str, Any]], previous_fix_at: Any) -> None:
        """Restore a restarted collector's checkpointed policy and latch state."""
        persisted = persisted_state or {}
        issuance = persisted.get("issuanceState", {})
        self.forecast_policy = ForecastIssuancePolicy(previous_fix_at=previous_fix_at)
        self.forecast_policy.restore_checkpoint(issuance.get("policyState"))
        self.curb_policy = ForecastIssuancePolicy(previous_fix_at=previous_fix_at)
        self.curb_policy.restore_checkpoint(issuance.get("curbPolicyState"))
        if persisted_state:
            self.arrival_notice_monitor.restore_state(persisted_state.get("thresholdState"))
        self.arrival_was_confirmed = bool(persisted.get("arrivalConfirmed", False))
        transition = issuance.get("transitionState", {})
        self.transition_outcome_state = {
            "geofenceRecorded": bool(transition.get("geofenceRecorded", self.arrival_was_confirmed)),
            "departureRecorded": bool(transition.get("departureRecorded", False)),
        }
        self.arrival_outcome_recorded = bool(self.transition_outcome_state["geofenceRecorded"])
        self.departure_outcome_recorded = bool(self.transition_outcome_state["departureRecorded"])


@dataclass
class WatchContext:
    """Run-wide inputs and loop bookkeeping that survive an assignment change.

    ``tk`` is the stoptime.tracker module.  Collaborators that tests patch on it
    (and the helpers that depend on them) are reached through ``tk`` at call
    time so those patches keep working; everything else is imported directly.
    """

    tk: Any
    args: argparse.Namespace
    run_state: Optional[CollectorRunState]
    client: Any
    student: Dict[str, Any]
    email: str
    history_model: HistoryModel
    api_failure_monitor: ServiceFailureMonitor
    watch_started_at: float
    normal_service_day: bool
    service_date: str = ""
    planning_traffic_settings: Dict[str, Any] = field(default_factory=dict)
    explicit_route_entries: Any = ()
    morning_observation_deadline: Optional[float] = None
    collection_lifecycle_owned: bool = True
    last_trip_refresh: float = 0.0
    assignment_discovery_pending: bool = False
    received_api_response: bool = False
    received_fresh_gps: bool = False
    post_arrival_minimum: Optional[float] = None
    calibration_terminal_called: bool = False
    calibration_target_hash: Optional[str] = None

    def recovery_deadline(self) -> Optional[dt.datetime]:
        return recovery_deadline(self.args, self.watch_started_at)


def recovery_deadline(args: argparse.Namespace, watch_started_at: float) -> Optional[dt.datetime]:
    if args.max_minutes is None:
        return None
    remaining = max(0.0, args.max_minutes * 60 - (time.monotonic() - watch_started_at))
    return dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=remaining)


def new_journey_state(
    ctx: WatchContext,
    trip: Dict[str, Any],
    forecast_direction: str,
    journey_id: Optional[str],
    route_monitor: Optional[RouteMonitor] = None,
) -> JourneyState:
    """Build the pristine state for one journey."""
    args = ctx.args
    quality_state, ready_thresholds, notice_monitor = configure_arrival_notices(args.notify_before)
    return JourneyState(
        trip=trip,
        forecast_direction=forecast_direction,
        journey_id=journey_id,
        assignment_fingerprint=trip_assignment_fingerprint(trip),
        forecast_policy=ForecastIssuancePolicy(),
        curb_policy=ForecastIssuancePolicy(),
        route_traffic_controller=RouteTrafficController(
            api_key=args.google_api_key, enabled=args.traffic_eta,
            interval_seconds=args.traffic_every, max_requests=args.traffic_max_requests,
            run_state=ctx.run_state, profile=args.leg_traffic_profile,
            forecast_departure=forecast_direction == "toSchool",
            poll_interval_seconds=max(30.0, args.interval),
        ),
        arrival_detector=ArrivalDetector(),
        departure_detector=GeofenceDepartureDetector(),
        availability_monitor=AvailabilityMonitor(),
        route_monitor=route_monitor or RouteMonitor(ctx.history_model.local_timezone),
        arrival_notice_quality_state=quality_state,
        arrival_notice_ready_thresholds=ready_thresholds,
        arrival_notice_monitor=notice_monitor,
    )
