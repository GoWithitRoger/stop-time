"""Deterministic, evidence-gated remaining-journey estimates.

This module deliberately has no dependency on tracker state or history. It
combines a fixed ordered route plan, provider leg evidence, and optional
validated progress into an arrival interval; it never infers a bus position.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, replace
from typing import Literal, Optional, Tuple

from stoptime.route_traffic import RouteTrafficEvidence, traffic_relevance_weight
from stoptime.telemetry import MAX_FRESH_FIX_AGE_SECONDS
from stoptime.route_matching import CurrentRouteMatch, weighted_quantile


UTC = dt.timezone.utc
DEFAULT_TRAFFIC_MAX_AGE = dt.timedelta(minutes=3)
DEFAULT_GPS_MAX_AGE = dt.timedelta(seconds=MAX_FRESH_FIX_AGE_SECONDS)
CONDITIONAL_UNCERTAINTY_SECONDS = 300
MAX_DEPARTURE_GRACE = dt.timedelta(minutes=5)


@dataclass(frozen=True)
class PlanStop:
    """A stop in route order; dwell is zero for a terminal target."""

    waypoint_id: str
    dwell_seconds: float = 0.0
    departure_floor_at: Optional[dt.datetime] = None
    departure_window_end_at: Optional[dt.datetime] = None
    scenario_departure_at: Optional[dt.datetime] = None


@dataclass(frozen=True)
class JourneyPlan:
    journey_id: str
    target_id: str
    route_id: str
    waypoints: Tuple[str, ...]
    stops: Tuple[PlanStop, ...]
    target_waypoint_id: str


@dataclass(frozen=True)
class CurrentProgress:
    """Validated observed progress; projection fields come from route matching."""

    fix_at: dt.datetime
    waypoint_index: int
    route_id: str
    journey_id: str
    target_id: str
    provider_leg_index: Optional[int] = None
    provider_leg_fraction: Optional[float] = None
    source_wait_seconds: float = 0.0
    provider_match_state: Literal[
        "exact_fix", "stationary_match", "validated_projection", "unmatched"
    ] = "unmatched"


@dataclass(frozen=True)
class HistoricalLegEvidence:
    """A caller-selected, exact-plan road-time decomposition from history."""

    journey_id: str
    target_id: str
    route_id: str
    waypoint_ids: Tuple[str, ...]
    leg_durations_seconds: Tuple[float, ...]
    evidence_cutoff_at: dt.datetime
    supporting_journeys: int


@dataclass(frozen=True)
class EstimateInput:
    plan: Optional[JourneyPlan]
    traffic: Optional[RouteTrafficEvidence]
    now: dt.datetime
    current_progress: Optional[CurrentProgress] = None
    identity_valid: bool = True
    target_valid: bool = True
    terminal: bool = False
    max_traffic_age: dt.timedelta = DEFAULT_TRAFFIC_MAX_AGE
    max_gps_age: dt.timedelta = DEFAULT_GPS_MAX_AGE
    route_plan_source: str = "unknown"
    historical_legs: Optional[HistoricalLegEvidence] = None
    current_match: Optional[CurrentRouteMatch] = None


@dataclass(frozen=True)
class EstimateOutcome:
    status: Literal["current", "conditional", "unavailable"]
    arrival_earliest: Optional[dt.datetime]
    arrival_latest: Optional[dt.datetime]
    evidence_at: Optional[dt.datetime]
    evidence_status: str
    reason: Optional[str]
    traffic_used: bool
    represented_legs: Tuple[str, ...]
    route_plan_source: str
    departure_assumed_at: Optional[dt.datetime]
    supporting_journeys: int = 0
    arrival_at: Optional[dt.datetime] = None
    traffic_weight: float = 1.0


def _aware(value: Optional[dt.datetime]) -> bool:
    return value is not None and value.tzinfo is not None and value.utcoffset() is not None


def _unavailable(reason: str, evidence_at: Optional[dt.datetime] = None,
                 evidence_status: str = "unavailable",
                 route_plan_source: str = "unknown") -> EstimateOutcome:
    return EstimateOutcome("unavailable", None, None, evidence_at, evidence_status,
                           reason, False, (), route_plan_source, None)


def estimate_remaining_journey(request: EstimateInput) -> EstimateOutcome:
    """Compose remaining time from eligible road evidence or observed journeys.

    Historical samples contain the whole remaining journey, including waits.
    They enter this same calculation when current road legs cannot describe
    the observed position; no stop wait or departure floor is added again.
    """
    route = (_estimate_ordered_legs(request) if request.plan is not None else
             _unavailable("route_plan_unavailable", route_plan_source=request.route_plan_source))
    if route.traffic_used:
        weight = traffic_relevance_weight(request.traffic, request.now, request.max_traffic_age.total_seconds())
        route = replace(route, traffic_weight=weight,
                        evidence_status="limited" if weight < 1 else route.evidence_status)
    at_origin = (request.current_progress is not None
                 and request.current_progress.waypoint_index == 0
                 and request.current_progress.provider_match_state == "stationary_match")
    if route.status == "current" or (route.status == "conditional" and route.traffic_used and at_origin):
        return route
    match = request.current_match
    if (match is None or not match.usable or not _aware(request.now)
            or not request.identity_valid or not request.target_valid or request.terminal
            or not _aware(match.source_fix_at)
            or (request.now - match.source_fix_at).total_seconds() < 0
            or request.now.date() != match.source_fix_at.date()):
        return route
    values = match.remaining_seconds
    if not values or any(not math.isfinite(value) or value < 0 for value in values):
        return route
    weights = [getattr(position, "evidence_weight", 1.0) for position in match.positions]
    def quantile(probability):
        return weighted_quantile(values, weights, probability)
    anchor = match.source_fix_at.astimezone(UTC)
    point = anchor + dt.timedelta(seconds=quantile(.5))
    mixed = match.route_variant_state == "mixed"
    buffer = 120 if len(values) == 1 else 60 if len(values) == 2 else 30
    gps_age = (request.now - match.source_fix_at).total_seconds()
    buffer += max(0, gps_age - request.max_gps_age.total_seconds()) * .5
    low = anchor + dt.timedelta(seconds=max(0, quantile(.1 if mixed else .2) - buffer))
    high = anchor + dt.timedelta(seconds=quantile(.9 if mixed else .8) + buffer)
    return EstimateOutcome("current", low, high, match.source_fix_at,
                           "limited" if gps_age > request.max_gps_age.total_seconds() else "historical", "matched_historical_remaining", False, (),
                           "matched_historical_journeys", None, len(values), point)


def _estimate_ordered_legs(request: EstimateInput) -> EstimateOutcome:
    """Estimate the target arrival from exact route evidence, or fail closed.

    Fixed-origin estimates are conditional on departure by the supported
    departure floor. They expire after a short grace period if departure is
    still unobserved; the clock is never re-anchored to ``now``.
    """

    plan, now, evidence = request.plan, request.now, request.traffic
    assert plan is not None
    source = request.route_plan_source
    if not _aware(now):
        return _unavailable("invalid_clock", evidence_status="invalid", route_plan_source=source)
    now = now.astimezone(UTC)
    if not request.identity_valid:
        return _unavailable("journey_identity_mismatch", evidence_status="invalid", route_plan_source=source)
    if not request.target_valid:
        return _unavailable("target_changed", evidence_status="invalid", route_plan_source=source)
    if request.terminal:
        return _unavailable("journey_terminal", evidence_status="invalid", route_plan_source=source)
    if (not plan.journey_id or not plan.target_id or not plan.route_id
            or not plan.waypoints or not plan.stops
            or len(plan.waypoints) < 2
            or len(set(plan.waypoints)) != len(plan.waypoints)
            or plan.stops[0].waypoint_id != plan.waypoints[0]
            or tuple(stop.waypoint_id for stop in plan.stops) != plan.waypoints
            or plan.target_waypoint_id != plan.waypoints[-1]):
        return _unavailable("route_plan_invalid", evidence_status="invalid", route_plan_source=source)
    try:
        if any(not math.isfinite(float(stop.dwell_seconds)) or float(stop.dwell_seconds) < 0
               for stop in plan.stops):
            return _unavailable("route_plan_invalid", evidence_status="invalid", route_plan_source=source)
    except (TypeError, ValueError, OverflowError):
        return _unavailable("route_plan_invalid", evidence_status="invalid", route_plan_source=source)
    historical = request.historical_legs if evidence is None else None
    if evidence is None and historical is None:
        return _unavailable("route_traffic_and_historical_legs_unavailable", route_plan_source=source)
    traffic_used = evidence is not None
    if evidence is not None:
        evidence_at = evidence.fetched_at if _aware(evidence.fetched_at) else None
        if evidence_at is None:
            return _unavailable("traffic_timestamp_invalid", evidence_status="invalid", route_plan_source=source)
        evidence_at = evidence_at.astimezone(UTC)
        if (evidence_at > now
                or not _aware(evidence.requested_at)
                or evidence.requested_at > evidence.fetched_at):
            return _unavailable("traffic_stale_or_invalid", evidence_at, "stale", source)
        if (evidence.journey_id != plan.journey_id or evidence.target_id != plan.target_id
                or evidence.route_id != plan.route_id):
            return _unavailable("traffic_identity_mismatch", evidence_at, "incompatible", source)
        waypoints = tuple(evidence.waypoint_ids)
        origin_kind = evidence.origin_kind
    else:
        assert historical is not None
        evidence_at = historical.evidence_cutoff_at if _aware(historical.evidence_cutoff_at) else None
        if evidence_at is None or evidence_at.astimezone(UTC) > now:
            return _unavailable("historical_evidence_clock_invalid", evidence_at, "invalid", source)
        evidence_at = evidence_at.astimezone(UTC)
        if (historical.journey_id != plan.journey_id or historical.target_id != plan.target_id
                or historical.route_id != plan.route_id):
            return _unavailable("historical_identity_mismatch", evidence_at, "incompatible", source)
        if historical.supporting_journeys < 1:
            return _unavailable("historical_support_missing", evidence_at, "incomplete", source)
        waypoints = tuple(historical.waypoint_ids)
        origin_kind = "fixed_stop"
        if waypoints != plan.waypoints or len(historical.leg_durations_seconds) != len(waypoints) - 1:
            return _unavailable("historical_route_incomplete_or_mismatched", evidence_at, "incomplete", source)

    progress = request.current_progress
    if progress is not None:
        if (not _aware(progress.fix_at) or progress.fix_at > now
                or now - progress.fix_at.astimezone(UTC) > request.max_gps_age):
            progress = None
        elif (progress.journey_id != plan.journey_id or progress.target_id != plan.target_id
              or progress.route_id != plan.route_id):
            return _unavailable("progress_identity_mismatch", evidence_at, "incompatible", source)
        elif not 0 <= progress.waypoint_index < len(plan.waypoints):
            return _unavailable("progress_outside_route", evidence_at, "incompatible", source)
        elif evidence is not None and evidence.origin_kind == "current_fix":
            if evidence.observed_gps_at is None or not _aware(evidence.observed_gps_at):
                return _unavailable("traffic_fix_missing", evidence_at, "incompatible", source)
            if progress.fix_at.astimezone(UTC) < evidence.observed_gps_at.astimezone(UTC):
                return _unavailable("traffic_fix_mismatch", evidence_at, "incompatible", source)

    if origin_kind == "current_fix":
        if progress is None:
            return _unavailable("fresh_progress_required_for_current_fix_route", evidence_at, "incompatible", source)
        if len(waypoints) < 2 or waypoints[1] not in plan.waypoints:
            return _unavailable("current_fix_origin_not_on_plan", evidence_at, "incompatible", source)
        source_plan_index = plan.waypoints.index(waypoints[1]) - 1
        if source_plan_index < 0:
            return _unavailable("current_fix_origin_not_on_plan", evidence_at, "incompatible", source)
        expected_waypoints = (waypoints[0], *plan.waypoints[source_plan_index + 1:])
        if len(expected_waypoints) < 2 or waypoints != expected_waypoints:
            return _unavailable("route_order_or_target_mismatch", evidence_at, "incompatible", source)
    else:
        if waypoints != plan.waypoints:
            return _unavailable("route_order_or_target_mismatch", evidence_at, "incompatible", source)
    expected = tuple(f"{a}->{b}" for a, b in zip(waypoints, waypoints[1:]))
    legs = tuple(evidence.legs) if evidence is not None else ()
    if traffic_used:
        actual = tuple(leg.leg_id for leg in legs)
        if actual != expected:
            return _unavailable("route_legs_incomplete_or_out_of_order", evidence_at, "incomplete", source)
        relevance = traffic_relevance_weight(evidence, now, request.max_traffic_age.total_seconds())
        raw_durations = tuple(
            (leg.static_duration_seconds + (leg.duration_seconds - leg.static_duration_seconds) * relevance)
            if leg.static_duration_seconds is not None else leg.duration_seconds
            for leg in legs)
    else:
        raw_durations = historical.leg_durations_seconds  # type: ignore[union-attr]
    leg_seconds = []
    for raw_duration in raw_durations:
        try:
            duration = float(raw_duration)
        except (TypeError, ValueError, OverflowError):
            return _unavailable("route_leg_invalid", evidence_at, "invalid", source)
        if not math.isfinite(duration) or duration < 0:
            return _unavailable("route_leg_invalid", evidence_at, "invalid", source)
        leg_seconds.append(duration)
    if len(leg_seconds) != len(expected):
        return _unavailable("route_legs_incomplete_or_out_of_order", evidence_at, "incomplete", source)
    if traffic_used:
        for index, leg in enumerate(legs):
            if (leg.origin_waypoint_id != waypoints[index]
                    or leg.destination_waypoint_id != waypoints[index + 1]):
                return _unavailable("route_leg_invalid", evidence_at, "invalid", source)

    represented: Tuple[str, ...]
    if progress is not None and origin_kind == "current_fix":
        departure = evidence.departure_hypothesis_at
        source_fix = evidence.observed_gps_at
        provider_departure = getattr(evidence, "provider_departure_at", None)
        if (not _aware(departure) or departure > now or not _aware(source_fix)
                or departure < source_fix or not _aware(provider_departure)
                or provider_departure > now
                or abs((provider_departure - departure).total_seconds()) > 30):
            return _unavailable("traffic_departure_clock_invalid", evidence_at, "invalid", source)
        try:
            source_plan_index = plan.waypoints.index(waypoints[1]) - 1
        except ValueError:
            return _unavailable("current_fix_origin_not_on_plan", evidence_at, "incompatible", source)
        if source_plan_index < 0:
            return _unavailable("current_fix_origin_not_on_plan", evidence_at, "incompatible", source)
        exact_fix = progress.fix_at.astimezone(UTC) == source_fix.astimezone(UTC)
        stationary_match = progress.provider_match_state == "stationary_match"
        if exact_fix or stationary_match:
            if (progress.provider_match_state not in {"unmatched", "exact_fix", "stationary_match"}
                    or progress.waypoint_index != source_plan_index):
                return _unavailable("source_progress_index_mismatch", evidence_at, "incompatible", source)
            leg_index = 0
            fraction = 0.0
            anchor = (progress.fix_at.astimezone(UTC) if stationary_match and not exact_fix
                      else provider_departure.astimezone(UTC))
            projected = stationary_match and not exact_fix
        else:
            try:
                leg_index = int(progress.provider_leg_index)  # type: ignore[arg-type]
                fraction = float(progress.provider_leg_fraction)  # type: ignore[arg-type]
            except (TypeError, ValueError, OverflowError):
                return _unavailable("validated_route_projection_missing", evidence_at, "incompatible", source)
            if (progress.provider_match_state != "validated_projection"
                    or not 0 <= leg_index < len(legs)
                    or not math.isfinite(fraction) or not 0 <= fraction <= 1):
                return _unavailable("validated_route_projection_missing", evidence_at, "incompatible", source)
            leg_start_index = source_plan_index if leg_index == 0 else plan.waypoints.index(waypoints[leg_index])
            leg_end_index = plan.waypoints.index(waypoints[leg_index + 1])
            if progress.waypoint_index != leg_start_index or leg_end_index != leg_start_index + 1:
                return _unavailable("projected_progress_route_mismatch", evidence_at, "incompatible", source)
            anchor = progress.fix_at.astimezone(UTC)
            projected = True
        represented = expected[leg_index:]
        if not math.isfinite(progress.source_wait_seconds) or not 0 <= progress.source_wait_seconds <= 3600:
            return _unavailable("source_wait_invalid", evidence_at, "invalid", source)
        remaining = progress.source_wait_seconds + leg_seconds[leg_index] * (1.0 - fraction) + sum(leg_seconds[leg_index + 1:])
        for stop in plan.stops[progress.waypoint_index + 1:-1]:
            remaining += float(stop.dwell_seconds)
        earliest = anchor + dt.timedelta(seconds=remaining)
        latest = earliest + dt.timedelta(seconds=CONDITIONAL_UNCERTAINTY_SECONDS)
        if source == "endpoints_only":
            return EstimateOutcome("conditional", earliest, latest, evidence_at, "projected" if projected else "fresh",
                                   "endpoint_route_not_proven_for_full_journey", True,
                                   represented, source, anchor)
        limited = projected and progress.provider_match_state == "stationary_match"
        return EstimateOutcome("current", earliest, latest, evidence_at,
                               "limited" if limited else "projected" if projected else "fresh",
                               "traffic_reused_at_stationary_source" if limited else
                               "traffic_route_projected_from_validated_progress" if projected else None,
                               True, represented, source, anchor)

    if progress is not None and origin_kind == "fixed_stop" and evidence is not None:
        provider_departure = getattr(evidence, "provider_departure_at", None)
        # A route measured after the GPS fix cannot describe observed progress
        # at that earlier time. A fix still at the fixed origin also cannot
        # turn an unobserved departure into a rolling depart-now arrival.
        at_fixed_origin = (
            progress.provider_leg_index == 0
            and isinstance(progress.provider_leg_fraction, (int, float))
            and math.isfinite(progress.provider_leg_fraction)
            and 0 <= progress.provider_leg_fraction <= 0.02
        )
        if (not _aware(provider_departure)
                or progress.fix_at.astimezone(UTC) < provider_departure.astimezone(UTC)
                or at_fixed_origin
                or progress.provider_match_state == "stationary_match"):
            progress = None
    if progress is not None and origin_kind == "fixed_stop" and evidence is not None:
        if progress.provider_match_state == "validated_projection":
            try:
                leg_index = int(progress.provider_leg_index)  # type: ignore[arg-type]
                fraction = float(progress.provider_leg_fraction)  # type: ignore[arg-type]
            except (TypeError, ValueError, OverflowError):
                return _unavailable("validated_route_projection_missing", evidence_at, "incompatible", source)
            if (not 0 <= leg_index < len(legs) or not math.isfinite(fraction)
                    or not 0 <= fraction <= 1 or progress.waypoint_index != leg_index):
                return _unavailable("validated_route_projection_missing", evidence_at, "incompatible", source)
            represented = expected[leg_index:]
            if not math.isfinite(progress.source_wait_seconds) or not 0 <= progress.source_wait_seconds <= 3600:
                return _unavailable("source_wait_invalid", evidence_at, "invalid", source)
            remaining = progress.source_wait_seconds + leg_seconds[leg_index] * (1.0 - fraction) + sum(leg_seconds[leg_index + 1:])
            remaining += sum(float(stop.dwell_seconds)
                             for stop in plan.stops[progress.waypoint_index + 1:-1])
            earliest = progress.fix_at.astimezone(UTC) + dt.timedelta(seconds=remaining)
            latest = earliest + dt.timedelta(seconds=CONDITIONAL_UNCERTAINTY_SECONDS)
            if source == "endpoints_only":
                return EstimateOutcome("conditional", earliest, latest, evidence_at,
                                       "projected",
                                       "endpoint_route_not_proven_for_full_journey", True,
                                       represented, source, progress.fix_at.astimezone(UTC))
            return EstimateOutcome("current", earliest, latest, evidence_at,
                                   "projected",
                                   "traffic_route_projected_from_validated_progress", True,
                                   represented, source, progress.fix_at.astimezone(UTC))

    origin = origin_kind == "fixed_stop"
    if not origin:
        return _unavailable("current_gps_required_for_route_origin", evidence_at, "incompatible", source)
    first = plan.stops[0]
    if traffic_used:
        provider_departure = getattr(evidence, "provider_departure_at", None)
        if not _aware(provider_departure):
            return _unavailable("provider_departure_missing", evidence_at, "invalid", source)
        # Google measures a fixed route at its actual provider departure
        # basis. This is an explicit if-departing-then scenario, never an
        # observation that the bus left the origin. Preserve the separate
        # schedule/scenario floor in provider provenance.
        departure = provider_departure.astimezone(UTC)
        window_end = departure
    else:
        floor = first.departure_floor_at or first.scenario_departure_at
        if not _aware(floor):
            return _unavailable("departure_floor_or_stable_scenario_missing", evidence_at, "incomplete", source)
        floor = floor.astimezone(UTC)
        window_end = first.departure_window_end_at
        if window_end is not None:
            if not _aware(window_end) or window_end < floor:
                return _unavailable("departure_window_invalid", evidence_at, "invalid", source)
            window_end = window_end.astimezone(UTC)
        else:
            window_end = floor
        if now > window_end + MAX_DEPARTURE_GRACE:
            return _unavailable("departure_not_observed_before_deadline", evidence_at, "expired", source)
        departure = floor
    travel = sum(leg_seconds)
    dwell = sum(float(stop.dwell_seconds) for stop in plan.stops[1:-1])
    earliest = departure + dt.timedelta(seconds=travel + dwell)
    latest = window_end + dt.timedelta(seconds=travel + dwell + CONDITIONAL_UNCERTAINTY_SECONDS)
    return EstimateOutcome("conditional", earliest, latest, evidence_at,
                           "fresh" if traffic_used else "historical",
                           "fixed_origin_departure_unconfirmed" if traffic_used
                           else "traffic_disabled_historical_leg_fallback",
                           traffic_used, expected, source, departure)
