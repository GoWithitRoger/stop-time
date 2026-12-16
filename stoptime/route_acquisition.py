"""Independent, budgeted route-traffic acquisition for one collector journey."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from typing import Any, Optional

from stoptime.remaining_journey import CurrentProgress
from stoptime.http_json import HttpJsonError
from stoptime.forecasting import traffic_refresh_lead_seconds
from stoptime.route_plan import RouteSelection
from stoptime.route_traffic import RouteTrafficEvidence, RouteWaypoint, compute_route_traffic


def _time(value: Any) -> Optional[dt.datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(dt.timezone.utc) if parsed.tzinfo else None


def _distance_miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dlat, dlon = lat2 - lat1, math.radians(b[1] - a[1])
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 3958.7613 * 2 * math.asin(min(1.0, math.sqrt(h)))


def _decode_polyline(encoded: str) -> list[tuple[float, float]]:
    result: list[tuple[float, float]] = []
    index = latitude = longitude = 0
    while index < len(encoded) and len(result) < 10000:
        values = []
        for _ in range(2):
            shift = value = 0
            while True:
                if index >= len(encoded):
                    return []
                item = ord(encoded[index]) - 63
                index += 1
                value |= (item & 0x1f) << shift
                shift += 5
                if item < 0x20:
                    break
                if shift > 35:
                    return []
            values.append((~(value >> 1)) if value & 1 else value >> 1)
        latitude += values[0]
        longitude += values[1]
        result.append((latitude / 100000.0, longitude / 100000.0))
    return result if index == len(encoded) else []


def _leg_projection(
    evidence: RouteTrafficEvidence, latitude: float, longitude: float,
    *, max_off_route_miles: float = 0.08,
) -> Optional[tuple[int, float]]:
    """Locate a current fix on one provider road leg, without inventing progress."""
    candidates: list[tuple[float, int, float]] = []
    origin = (latitude, longitude)
    scale = math.cos(math.radians(latitude))
    for leg_index, leg in enumerate(evidence.legs):
        points = _decode_polyline(leg.encoded_polyline or "")
        if len(points) < 2:
            continue
        lengths = [_distance_miles(a, b) for a, b in zip(points, points[1:])]
        total = sum(lengths)
        if total <= 0:
            continue
        passed = 0.0
        for (a, b), length in zip(zip(points, points[1:]), lengths):
            ax, ay = (a[1] - longitude) * scale, a[0] - latitude
            bx, by = (b[1] - longitude) * scale, b[0] - latitude
            dx, dy = bx - ax, by - ay
            denominator = dx * dx + dy * dy
            fraction = max(0.0, min(1.0, -(ax * dx + ay * dy) / denominator)) if denominator else 0.0
            projected = (a[0] + (b[0] - a[0]) * fraction,
                         a[1] + (b[1] - a[1]) * fraction)
            off = _distance_miles(origin, projected)
            route_fraction = (passed + length * fraction) / total
            if off <= max_off_route_miles:
                candidates.append((off, leg_index, route_fraction))
            passed += length
    if not candidates:
        return None
    candidates.sort()
    best = candidates[0]
    # Crossing or looping geometry can have several equally close positions.
    # Never choose a later bus stop just because it wins by a few feet.
    for other in candidates[1:]:
        if other[0] > min(max_off_route_miles, best[0] + 0.015):
            break
        if other[1] != best[1] or abs(other[2] - best[2]) > 0.15:
            return None
    return best[1], best[2]


@dataclass(frozen=True)
class RouteTrafficResult:
    evidence: Optional[RouteTrafficEvidence]
    progress: Optional[CurrentProgress]
    attempted: bool
    reason: str
    scenario_departure_at: Optional[dt.datetime]
    forecast_max_age_seconds: Optional[float] = None


class RouteTrafficController:
    """One shared attempt counter/cache; requests do not depend on live GPS."""

    def __init__(self, *, api_key: Optional[str], enabled: bool, interval_seconds: float,
                 max_requests: int, run_state: Any = None, profile: str = "disabled",
                 forecast_departure: bool = False, poll_interval_seconds: Optional[float] = None) -> None:
        self.api_key = api_key
        # The caller's poll period decides how early a refresh must be due.
        self.refresh_lead_seconds = traffic_refresh_lead_seconds(poll_interval_seconds)
        self.enabled = bool(enabled and api_key)
        self.run_state = run_state
        self.forecast_departure = bool(forecast_departure)
        self.interval_seconds = max(60.0, float(interval_seconds),
                                    180.0 if profile == "leg-traffic-v1" else 360.0 if profile == "constrained" else 0.0)
        self.max_requests = min(48, int(max_requests), 20 if profile == "constrained" else 48)
        self.upstream_reserve = 8 if profile == "leg-traffic-v1" else 6 if profile == "constrained" else 0
        state = run_state.current_state() if run_state is not None else None
        budget = state.get("requestBudget", {}) if isinstance(state, dict) else {}
        self.attempts = max(0, int(budget.get("attempts") or 0))
        self.failures = max(0, int(budget.get("consecutiveFailures") or 0))
        self.next_allowed_at = _time(budget.get("nextAllowedAt"))
        self.last_attempt_at = _time(budget.get("lastAttemptAt"))
        self.saved = (state.get("routeTrafficState") or {}) if isinstance(state, dict) else {}
        self.evidence: Optional[RouteTrafficEvidence] = None
        self.route_id = str(self.saved.get("scenarioRouteId") or "")
        self.scenario_departure_at = _time(self.saved.get("scenarioDepartureAt"))
        self.last_progress: Optional[tuple[int, float]] = None
        self.pause_id = str(self.saved.get("pauseId") or "")
        self.pause_entered_at = _time(self.saved.get("pauseEnteredAt"))
        configure_budget = getattr(run_state, "configure_route_traffic_budget", None)
        if callable(configure_budget):
            configure_budget(profile=profile, interval_seconds=self.interval_seconds,
                             max_attempts=self.max_requests,
                             upstream_reserve=self.upstream_reserve, enabled=self.enabled)

    def _save(self) -> None:
        if self.run_state is not None:
            self.run_state.set_route_traffic_state({
                "pauseId": self.pause_id or None,
                "pauseEnteredAt": self.pause_entered_at.isoformat() if self.pause_entered_at else None,
                "scenarioRouteId": self.route_id,
                "scenarioDepartureAt": self.scenario_departure_at.isoformat() if self.scenario_departure_at else None,
                "evidence": self.evidence.to_state(include_private_geometry=True) if self.evidence is not None else self.saved.get("evidence"),
            })

    def _waypoints(self, selection: RouteSelection, *, fresh_fix: Optional[tuple[float, float, dt.datetime]]) -> tuple[RouteWaypoint, ...]:
        points = selection.waypoints
        if (selection.source == "historical_traffic_proxy" and fresh_fix is not None and points
                and _distance_miles((fresh_fix[0], fresh_fix[1]),
                                    (points[0].latitude, points[0].longitude)) <= .2):
            # A school-position fix is not a bus departure. Keep the same
            # fixed-origin road comparator used by the historical residuals.
            return points
        if fresh_fix is None or selection.plan is None:
            return points
        if (selection.current_waypoint_index is not None
                and selection.current_fix_at == fresh_fix[2]
                and 0 <= selection.current_waypoint_index < len(points) - 1):
            return (RouteWaypoint("current_bus_fix", fresh_fix[0], fresh_fix[1], "current_fix"),
                    *points[selection.current_waypoint_index + 1:])
        if self.evidence is not None and self.evidence.origin_kind == "fixed_stop" and self.evidence.route_id == selection.plan.route_id:
            projected = _leg_projection(self.evidence, fresh_fix[0], fresh_fix[1])
            if projected is not None:
                return (RouteWaypoint("current_bus_fix", fresh_fix[0], fresh_fix[1], "current_fix"),
                        *points[projected[0] + 1:])
        return points

    def acquire(self, selection: RouteSelection, *, now: dt.datetime,
                fresh_fix: Optional[tuple[float, float, dt.datetime]] = None,
                identity_state: str = "missing",
                terminal: bool = False) -> RouteTrafficResult:
        if selection.plan is None:
            return RouteTrafficResult(None, None, False, selection.reason, None)
        if self.route_id != selection.plan.route_id:
            self.route_id = selection.plan.route_id
            self.evidence = None
            self.saved = {}
            self.scenario_departure_at = None
            self.last_progress = None
            self.pause_id, self.pause_entered_at = "", None
        if terminal or identity_state == "mismatch":
            self.evidence = None
            return RouteTrafficResult(None, None, False, "journey_terminal" if terminal else "identity_mismatch", None)
        if selection.current_fix_at is not None and (
                fresh_fix is None or fresh_fix[2] != selection.current_fix_at
                or selection.current_waypoint_index is None):
            return RouteTrafficResult(None, None, False, "historical_suffix_fix_required", None)
        if self.scenario_departure_at is None and selection.plan.stops[0].departure_floor_at is None:
            self.scenario_departure_at = now
            self._save()
        points = self._waypoints(selection, fresh_fix=fresh_fix)
        fixed_points = selection.waypoints
        if self.evidence is None and isinstance(self.saved.get("evidence"), dict):
            expected_options = [points, fixed_points]
            saved_evidence = self.saved["evidence"]
            private = saved_evidence.get("private_geometry")
            # A moving source has different coordinates after restart. Keep
            # the original saved source and match its entire downstream suffix
            # to today's exact canonical plan before attempting restoration.
            if saved_evidence.get("origin_kind") == "current_fix" and isinstance(private, dict):
                try:
                    saved_ids = tuple(saved_evidence["waypoint_ids"])
                    source_index = selection.plan.waypoints.index(saved_ids[1])
                    source = private["waypoint_coordinates"][0]
                    expected_options.append((RouteWaypoint(saved_ids[0], source[0], source[1], "current_fix"),
                                             *selection.waypoints[source_index:]))
                except (IndexError, KeyError, TypeError, ValueError):
                    pass
            for expected in expected_options:
                try:
                    restored = RouteTrafficEvidence.from_state(self.saved["evidence"], expected)
                except (ValueError, TypeError):
                    continue
                if (restored.journey_id, restored.target_id, restored.route_id) == (
                    selection.plan.journey_id, selection.plan.target_id, selection.plan.route_id
                ):
                    self.evidence = restored
                    break
        evidence = self.evidence
        # A prefix selected solely to name a validated current suffix cannot
        # resurrect a fixed-origin scenario from a previous cached request.
        if selection.current_fix_at is not None and evidence is not None and evidence.origin_kind == "fixed_stop":
            self.evidence = None
            evidence = None
        floor = selection.plan.stops[0].departure_floor_at or self.scenario_departure_at or now
        # Future road evidence belongs to its original clock. A changed or
        # elapsed expected departure cannot slide that cached road time forward.
        if (self.forecast_departure and evidence is not None and evidence.origin_kind == "fixed_stop"
                and (evidence.departure_hypothesis_at != floor
                     or evidence.provider_departure_explicit and now >= evidence.provider_departure_at)):
            self.evidence = evidence = None
            self.saved = {}
        early_forecast = bool(self.forecast_departure and points[0].kind == "fixed_stop"
                              and floor - now > dt.timedelta(minutes=30))
        interval_seconds = max(self.interval_seconds, 1800.0) if early_forecast else self.interval_seconds
        # Refresh on the last poll before the response reaches interval_seconds of
        # age, not on the first poll after it; otherwise every cycle lapses.
        cadence_seconds = max(60.0, interval_seconds - self.refresh_lead_seconds)
        # A shorter near-route cadence may bring a successful early probe due
        # sooner. A failed request's persisted backoff is never shortened.
        budget = (self.run_state.current_state() or {}).get("requestBudget", {}) if self.run_state else {}
        last_attempt = _time(budget.get("lastAttemptAt")) or self.last_attempt_at
        if self.failures == 0 and last_attempt is not None and self.next_allowed_at is not None:
            self.next_allowed_at = min(self.next_allowed_at, last_attempt + dt.timedelta(seconds=cadence_seconds))
        same_shape = evidence is not None and evidence.waypoint_ids == tuple(point.waypoint_id for point in points) and evidence.waypoint_coordinates == tuple((point.latitude, point.longitude) for point in points)
        # Respect both the persisted backoff and the new profile cadence.
        due = bool(self.enabled and self.attempts < self.max_requests
                   and (self.next_allowed_at is None or now >= self.next_allowed_at))
        if points[0].kind == "fixed_stop" and self.attempts >= self.max_requests - self.upstream_reserve:
            due = False
        if same_shape and evidence is not None and now - evidence.fetched_at < dt.timedelta(seconds=cadence_seconds):
            due = False
        attempted = False
        reason = "cached" if evidence is not None else "traffic_not_requested"
        if due:
            attempted = True
            departure = now if points[0].kind == "current_fix" else floor
            succeeded = False
            request_stamp = now.isoformat()
            self.last_attempt_at = now
            # Count the attempt before the HTTP call. A crash or forced stop
            # consumes budget rather than escaping the persisted cap.
            self.attempts += 1
            self.failures += 1
            if self.run_state is not None:
                self.run_state.record_traffic_request(
                    succeeded=False, request_at=request_stamp,
                    interval_seconds=interval_seconds,
                )
            try:
                result = compute_route_traffic(
                    api_key=self.api_key or "", waypoints=points,
                    journey_id=selection.plan.journey_id, target_id=selection.plan.target_id,
                    route_id=selection.plan.route_id, requested_at=now,
                    departure_hypothesis_at=departure,
                    observed_gps_at=fresh_fix[2] if points[0].kind == "current_fix" and fresh_fix else None,
                )
                self.evidence = result
                evidence = result
                self.last_progress = None
                succeeded = True
                reason = "traffic_received"
            except (ValueError, OSError, HttpJsonError):
                reason = "traffic_unavailable"
            if succeeded:
                self.failures = 0
            delay = max(interval_seconds, min(1440.0, interval_seconds * (2 ** min(max(0, self.failures - 1), 2))))
            self.next_allowed_at = now + dt.timedelta(seconds=delay)
            if self.run_state is not None:
                self.run_state.complete_reserved_route_request(
                    request_at=request_stamp, succeeded=succeeded,
                    interval_seconds=interval_seconds,
                )
            self._save()
        progress = None
        def source_wait(index: int, leg_fraction: float) -> Optional[float]:
            if fresh_fix is None:
                return None
            fix_at = fresh_fix[2]
            if (selection.current_fix_at == fix_at and selection.current_waypoint_index == index):
                typical = selection.current_source_wait_seconds
                point = selection.waypoints[index]
                near = _distance_miles((fresh_fix[0], fresh_fix[1]), (point.latitude, point.longitude)) <= .03
                if typical > 0 and near:
                    if self.pause_id != point.waypoint_id or self.pause_entered_at is None:
                        self.pause_id, self.pause_entered_at = point.waypoint_id, fix_at
                        self._save()
                    return max(0.0, typical - max(0.0, (fix_at - self.pause_entered_at).total_seconds()))
                if self.pause_id:
                    self.pause_id, self.pause_entered_at = "", None
                    self._save()
                return typical
            floor = selection.plan.stops[0].departure_floor_at
            if index == 0 and leg_fraction <= 0.02 and floor is not None:
                return max(0.0, (floor - fix_at).total_seconds())
            return 0.0
        if fresh_fix is not None and evidence is not None and evidence.origin_kind == "fixed_stop":
            projection = _leg_projection(evidence, fresh_fix[0], fresh_fix[1])
            wait = source_wait(projection[0], projection[1]) if projection is not None else None
            if (projection is not None and wait is not None
                    and (projection[0] > 0 or projection[1] > 0.02)
                    and (self.last_progress is None or projection >= self.last_progress)):
                self.last_progress = projection
                progress = CurrentProgress(
                    fresh_fix[2], projection[0], selection.plan.route_id,
                    selection.plan.journey_id, selection.plan.target_id,
                    provider_leg_index=projection[0], provider_leg_fraction=projection[1],
                    source_wait_seconds=wait,
                    provider_match_state="validated_projection",
                )
        if fresh_fix is not None and evidence is not None and evidence.origin_kind == "current_fix":
            fix_at = fresh_fix[2]
            try:
                source_index = selection.plan.waypoints.index(evidence.waypoint_ids[1]) - 1
            except (IndexError, ValueError):
                source_index = -1
            if source_index < 0:
                return RouteTrafficResult(evidence, None, attempted, "route_source_not_on_plan", self.scenario_departure_at)
            if evidence.observed_gps_at == fix_at:
                wait = source_wait(source_index, 0.0)
                if wait is not None:
                    progress = CurrentProgress(fix_at, source_index, selection.plan.route_id,
                                               selection.plan.journey_id, selection.plan.target_id,
                                               source_wait_seconds=wait,
                                               provider_match_state="exact_fix")
            elif evidence.observed_gps_at is not None and fix_at > evidence.observed_gps_at:
                projection = _leg_projection(evidence, fresh_fix[0], fresh_fix[1])
                if projection is not None and (self.last_progress is None or projection >= self.last_progress):
                    self.last_progress = projection
                    leg_index = projection[0]
                    index = source_index if leg_index == 0 else selection.plan.waypoints.index(evidence.waypoint_ids[leg_index])
                    wait = source_wait(index, projection[1])
                    if wait is not None:
                        progress = CurrentProgress(fix_at, index, selection.plan.route_id,
                                                   selection.plan.journey_id, selection.plan.target_id,
                                                   provider_leg_index=leg_index,
                                                   provider_leg_fraction=projection[1],
                                                   source_wait_seconds=wait,
                                                   provider_match_state="validated_projection")
                elif _distance_miles((fresh_fix[0], fresh_fix[1]), evidence.waypoint_coordinates[0]) <= 0.03:
                    wait = source_wait(source_index, 0.0)
                    if wait is not None:
                        progress = CurrentProgress(fix_at, source_index, selection.plan.route_id,
                                                   selection.plan.journey_id, selection.plan.target_id,
                                                   source_wait_seconds=wait,
                                                   provider_match_state="stationary_match")
        if (progress is None and fresh_fix is not None and evidence is not None
                and evidence.origin_kind == "fixed_stop"
                and _distance_miles((fresh_fix[0], fresh_fix[1]),
                                    (selection.waypoints[0].latitude, selection.waypoints[0].longitude)) <= .03):
            progress = CurrentProgress(fresh_fix[2], 0, selection.plan.route_id,
                                       selection.plan.journey_id, selection.plan.target_id,
                                       provider_match_state="stationary_match")
        return RouteTrafficResult(evidence, progress, attempted, reason, self.scenario_departure_at,
                                  min(1800.0, max(180.0, interval_seconds, cadence_seconds + self.refresh_lead_seconds)) if self.forecast_departure and evidence is not None
                                  and evidence.origin_kind == "fixed_stop" and evidence.provider_departure_explicit
                                  and evidence.provider_departure_at > now else None)
