"""Select one scoped, ordered school-to-student route for ETA evidence.

Explicit private plans support a family's first journey. Confirmed learned
stops are a fallback only when their order and variant agree.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from stoptime.household import household
from stoptime.remaining_journey import HistoricalLegEvidence, JourneyPlan, PlanStop
from stoptime.route_traffic import RouteWaypoint
from stoptime.route_matching import CurrentRouteMatch
from stoptime.clock import parse_clock_minutes
from stoptime.telemetry import MAX_FRESH_FIX_AGE_SECONDS


EARTH_RADIUS_MILES = 3958.7613


def _distance_miles(a, b):
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    haversine = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(haversine))


def _identity(value: Any) -> str:
    return "".join(character for character in str(value or "").casefold() if character.isalnum())


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().casefold() in {"1", "true", "yes"}


def _target_identity(sample: Mapping[str, Any]) -> str:
    latitude = _coordinate(sample.get("targetLatitude"), 90)
    longitude = _coordinate(sample.get("targetLongitude"), 180)
    if latitude is not None and longitude is not None:
        return f"geo:{latitude:.4f},{longitude:.4f}"
    minutes = parse_clock_minutes(sample.get("targetStopTime"))
    return f"time:{minutes}" if minutes is not None else ""


def _timestamp(value: Any) -> Optional[dt.datetime]:
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(text)
        except (TypeError, ValueError):
            return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def _distinct_points(points: Sequence[Any]) -> list[Any]:
    distinct = {}
    for point in sorted(points, key=lambda item: (item.fix_at, item.observed_at)):
        distinct.setdefault(point.fix_at, point)
    return list(distinct.values())


def _resample_path(points: Sequence[tuple[float, float]], limit: int = 20) -> list[tuple[float, float]]:
    if len(points) <= limit:
        return list(points)
    indexes = {round(index * (len(points) - 1) / (limit - 1)) for index in range(limit)}
    return [points[index] for index in sorted(indexes)]


def _path_separation_miles(left: Sequence[tuple[float, float]], right: Sequence[tuple[float, float]]) -> float:
    if not left or not right:
        return 0.0

    def directed(source, target):
        return max(min(_distance_miles(a, b) for b in target) for a in source)

    return max(directed(left, right), directed(right, left))


def _local_timezone(value: Any = None):
    if isinstance(value, dt.tzinfo):
        return value
    return ZoneInfo(str(value or household().timezone))


@dataclass(frozen=True)
class RouteSelection:
    plan: Optional[JourneyPlan]
    waypoints: tuple[RouteWaypoint, ...] = ()
    source: str = "unavailable"
    reason: str = "route_plan_unavailable"
    historical_legs: Optional[HistoricalLegEvidence] = None
    departure_evidence: Optional[Mapping[str, Any]] = None
    current_waypoint_index: Optional[int] = None
    current_fix_at: Optional[dt.datetime] = None
    current_source_wait_seconds: float = 0.0
    current_wait_source: Optional[str] = None
    preceding_origin: Optional[tuple[float, float]] = None


def _observed_learned_order(
    prior: Any,
    learned: Sequence[Any],
    sample: Mapping[str, Any],
    current_match: Optional[CurrentRouteMatch],
):
    """Select a jointly observed order, and independently agree on its live suffix.

    Stop dwells are intermittently sampled. Their marginal clock ranks cannot
    establish order, so use visits on complete, scoped historical trajectories.
    """
    journeys = getattr(prior, "journeys", None)
    if not isinstance(journeys, Mapping):
        return None
    route = str(sample.get("route_label") or "").strip()
    run = str(sample.get("run_label") or "").strip()
    trip = _identity(sample.get("tripType"))
    target = str(sample.get("_targetIdentity") or "").strip()
    target = target or _target_identity(sample)
    lat = _coordinate(sample.get("busLatitude"), 90)
    lon = _coordinate(sample.get("busLongitude"), 180)
    fix_at = _timestamp(sample.get("gpsLastUpdate"))
    observed = _timestamp(sample.get("observedAt"))
    scope = (route, trip, run, target)
    fresh = bool(
        current_match is not None
        and current_match.usable
        and current_match.scope == scope
        and current_match.source_fix_at == fix_at
        and current_match.observed_at == observed
        and fix_at is not None and observed is not None
        and -30 <= (observed - fix_at).total_seconds() <= MAX_FRESH_FIX_AGE_SECONDS
        and str(sample.get("telemetryState") or "").casefold() == "fresh"
        and str(sample.get("identityEvidenceState") or "").casefold() == "matched"
        and not any(_truthy(sample.get(key)) for key in ("invalidTelemetry", "arrivalConfirmed", "assignmentChanged", "targetChanged", "quarantined"))
        and None not in (lat, lon)
    )
    if not fresh:
        fix_at = None
    cohorts: dict[tuple[str, ...], list[Any]] = {}
    journey_records = {}
    by_id = {stop.physical_stop_id: stop for stop in learned}
    for session, raw_points in journeys.items():
        if len(session) < 5 or (session[1], session[2], session[3], session[4]) != (route, trip, run, target):
            continue
        points = _distinct_points(raw_points)
        if len(points) < 2:
            continue
        visits = []
        for stop in learned:
            distances = [_distance_miles((stop.latitude, stop.longitude), (p.latitude, p.longitude)) for p in points]
            nearest = min(range(len(points)), key=distances.__getitem__)
            if distances[nearest] <= .08:
                visits.append((nearest, stop.physical_stop_id))
        visits.sort()
        # One sampled point cannot independently establish two stop visits.
        if len({index for index, _ in visits}) != len(visits):
            continue
        order = tuple(identifier for _, identifier in visits)
        if not order:
            continue
        path = [(p.latitude, p.longitude) for p in points]
        cohorts.setdefault(order, []).append(path)
        journey_records[tuple(session)] = (order, visits, points, path)
    supported = {order: paths for order, paths in cohorts.items() if len(paths) >= 3}
    if not supported and not fresh:
        return (None, None, None, "learned_route_order_unsupported")
    suffix: Optional[tuple[str, ...]] = None
    if fresh:
        assert current_match is not None
        matches = []
        for position in current_match.positions:
            record = journey_records.get(tuple(position.session_id))
            if record is None:
                continue
            order, visits, points, path = record
            if (position.index < 0 or position.index >= len(position.points)
                    or position.points[position.index].fix_at != position.point.fix_at):
                continue
            point_index_by_fix = {point.fix_at: index for index, point in enumerate(points)}
            index = point_index_by_fix.get(position.point.fix_at)
            if index is None:
                continue
            if _distance_miles((lat, lon), (position.point.latitude, position.point.longitude)) > .05:
                continue
            if not path[index:]:
                continue
            current_stop = min(learned, key=lambda stop: _distance_miles(
                (lat, lon), (stop.latitude, stop.longitude)
            ))
            at_stop = _distance_miles((lat, lon), (current_stop.latitude, current_stop.longitude)) <= .03
            if at_stop and current_stop.physical_stop_id in order:
                remaining = order[order.index(current_stop.physical_stop_id) + 1:]
            else:
                remaining = tuple(identifier for visit, identifier in visits if visit > index)
            variants = {str(point.route_variant_id) for point in points[index:] if point.route_variant_id}
            matches.append((remaining, path[index:], variants, order))
        if len(matches) < 3 or len({item[0] for item in matches}) != 1:
            return (None, None, None, "historical_current_suffix_ambiguous")
        variants = set().union(*(item[2] for item in matches))
        if len(variants) > 1:
            return (None, None, None, "historical_current_variant_ambiguous")
        paths = [_resample_path(item[1]) for item in matches]
        if any(_path_separation_miles(left, right) > .5
               for i, left in enumerate(paths) for right in paths[i+1:]):
            return (None, None, None, "historical_current_path_ambiguous")
        suffix = matches[0][0]
        compatible = {
            order: paths for order, paths in cohorts.items()
            if not suffix or order[-len(suffix):] == suffix
        }
        matched_order_counts: dict[tuple[str, ...], int] = {}
        for item in matches:
            matched_order_counts[item[3]] = matched_order_counts.get(item[3], 0) + 1
        if not compatible:
            compatible = {order: [] for order in matched_order_counts}
        if not compatible:
            return (None, None, None, "historical_current_suffix_unsupported")
        order = max(compatible, key=lambda candidate: (
            len(compatible[candidate]), matched_order_counts.get(candidate, 0), candidate
        ))
        selected_paths = [item[1] for item in matches if item[3] == order]
        if not selected_paths:
            selected_paths = compatible[order]
    elif len(supported) != 1:
        return (None, None, None, "learned_route_order_ambiguous")
    else:
        order, selected_paths = next(iter(supported.items()))
    sampled = [_resample_path(path) for path in selected_paths] if suffix is None else []
    if any(_path_separation_miles(left, right) > .5
           for i, left in enumerate(sampled) for right in sampled[i+1:]):
        return (None, None, None, "learned_route_path_ambiguous")
    if fresh and suffix == () and trip == "fromschool":
        origin_lat = _coordinate(sample.get("originLatitude"), 90)
        origin_lon = _coordinate(sample.get("originLongitude"), 180)
        if None not in (origin_lat, origin_lon) and _distance_miles((lat, lon), (origin_lat, origin_lon)) <= .15:
            # School is a fixed departure origin. An empty downstream suffix
            # must not turn it into a rolling current-fix route or erase its
            # departure floor.
            return ([by_id[identifier] for identifier in order], None, None, "")
    return ([by_id[identifier] for identifier in order], suffix, fix_at if fresh else None, "")


def _historical_leg_evidence(
    prior: Any, sample: Mapping[str, Any], plan: JourneyPlan,
    morning: bool,
) -> Optional[HistoricalLegEvidence]:
    """Use only completed runs with the exact ordered learned stop sequence."""
    if not morning:
        # The first from-school component begins at the first tracked fix,
        # not an observed school departure. Its duration can absorb an
        # unknown predeparture wait and cannot anchor the schedule floor.
        return None
    route_code = str(sample.get("route_label") or "")
    run_code = str(sample.get("run_label") or "")
    target_identity = str(sample.get("_targetIdentity") or "").strip() or _target_identity(sample)
    try:
        components = prior.journey_components(
            route_code=route_code, run_code=run_code,
            trip_type=str(sample.get("tripType") or ""), target_identity=target_identity,
        )
    except (AttributeError, TypeError, ValueError):
        return None
    wanted = list(plan.waypoints[:-1])
    if len({name.split("@")[0] for name in wanted}) != len(wanted):
        return None
    samples: list[tuple[float, ...]] = []
    cutoffs: list[dt.datetime] = []
    for component in components:
        if not isinstance(component, Mapping):
            continue
        stops = component.get("stops")
        legs = component.get("legs")
        if not isinstance(stops, list) or not isinstance(legs, list):
            continue
        ordered = [f"{stop.get('physicalStopId')}@{stop.get('occurrenceRole')}"
                   for stop in stops if isinstance(stop, Mapping)]
        if ordered != wanted:
            continue
        selected = legs[1:]
        if len(selected) != len(plan.waypoints) - 1:
            continue
        physical = [name.split("@")[0] for name in plan.waypoints[:-1]]
        if any(
            not isinstance(leg, Mapping)
            or str(leg.get("fromPhysicalStopId") or "") != physical[index]
            or str(leg.get("toPhysicalStopId") or "") != (
                physical[index + 1] if index + 1 < len(physical) else "student_stop"
            )
            for index, leg in enumerate(selected)
        ):
            continue
        try:
            durations = tuple(float(leg["travelSeconds"]) for leg in selected)
            cutoff = dt.datetime.fromisoformat(str(component["arrivalAt"]).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            continue
        if (cutoff.tzinfo is None or any(not math.isfinite(value) or value < 0 or value > 86400
                                          for value in durations)):
            continue
        samples.append(durations)
        cutoffs.append(cutoff.astimezone(dt.timezone.utc))
    if len(samples) < 3:
        return None
    # Select one complete representative journey. Summing independent leg
    # medians would synthesize a trip that no prior bus actually made.
    representative = sorted(samples, key=lambda row: (sum(row), row))[len(samples) // 2]
    return HistoricalLegEvidence(plan.journey_id, plan.target_id, plan.route_id,
                                 plan.waypoints, representative, max(cutoffs), len(samples))


def _coordinate(value: Any, bound: int) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and -bound <= number <= bound else None


def _clock_on_service_day(value: Any, service_date: str, timezone: Any) -> Optional[dt.datetime]:
    if not isinstance(value, str):
        return None
    try:
        hour, minute = map(int, value.strip().split(":"))
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            return None
        day = dt.date.fromisoformat(service_date)
        zone = _local_timezone(timezone)
    except (TypeError, ValueError, KeyError):
        return None
    return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=zone).astimezone(dt.timezone.utc)


def load_private_route_plans(path: Optional[Path]) -> tuple[Mapping[str, Any], ...]:
    """Load owner-only local plan data; never publish its coordinates."""
    if path is None:
        return ()
    source = Path(path).expanduser()
    info = os.lstat(source)
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("route plan must be an owner-only regular file")
    raw = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schemaVersion") != 1 or not isinstance(raw.get("routes"), list):
        raise ValueError("route plan must contain schemaVersion 1 and routes")
    return tuple(item for item in raw["routes"] if isinstance(item, dict))


def _explicit_entry(entries: Sequence[Mapping[str, Any]], sample: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    matches = []
    for entry in entries:
        if any(str(entry.get(key) or "").strip().casefold() != str(sample.get(key) or "").strip().casefold()
               for key in ("route_label", "run_label", "tripType")):
            continue
        target = entry.get("target")
        if not isinstance(target, Mapping):
            continue
        if any(_coordinate(target.get(name), bound) != _coordinate(sample.get(sample_name), bound)
               for name, sample_name, bound in (("latitude", "targetLatitude", 90), ("longitude", "targetLongitude", 180))):
            continue
        if str(target.get("time") or "").strip() != str(sample.get("targetStopTime") or "").strip():
            continue
        matches.append(entry)
    return matches[0] if len(matches) == 1 else None


def _select_route_plan_strict(
    sample: Mapping[str, Any], *, journey_id: str, target_id: str,
    explicit_entries: Sequence[Mapping[str, Any]] = (), learner: Any = None,
    current_match: Optional[CurrentRouteMatch] = None,
    service_timezone: Any = None,
) -> RouteSelection:
    """Return a fully scoped school-origin route or an explicit refusal."""
    service_date = str(sample.get("serviceDate") or "")
    if not journey_id or not target_id or not service_date:
        return RouteSelection(None, reason="route_scope_missing")
    origin = (_coordinate(sample.get("originLatitude"), 90), _coordinate(sample.get("originLongitude"), 180))
    target = (_coordinate(sample.get("targetLatitude"), 90), _coordinate(sample.get("targetLongitude"), 180))
    morning = _identity(sample.get("tripType")) == "toschool"
    sample_target_identity = str(sample.get("_targetIdentity") or "").strip() or _target_identity(sample)
    if None in target or (not morning and None in origin):
        return RouteSelection(None, reason="route_endpoint_missing")
    zone = service_timezone if service_timezone is not None else (
        getattr(learner, "local_timezone", None) or _local_timezone(None)
    )
    entry = _explicit_entry(explicit_entries, sample)
    # An exact-scope private entry may supply only an authoritative departure
    # clock while retaining the learned ordered stops. An explicit empty stop
    # list remains a confirmed direct route.
    source = "explicit" if entry is not None and "stops" in entry else "learned"
    stops: list[tuple[str, float, float, float]] = []
    origin_id = "route_origin"
    departure_clock = None
    observed_suffix = None
    matched_fix_at = None
    if entry is not None:
        departure_clock = entry.get("departureTime")
        zone = entry.get("timezone") or zone
        if source == "explicit":
            raw_stops = entry.get("stops")
            if not isinstance(raw_stops, list):
                return RouteSelection(None, reason="explicit_stops_invalid")
            for item in raw_stops:
                if not isinstance(item, Mapping):
                    return RouteSelection(None, reason="explicit_stops_invalid")
                lat, lon = _coordinate(item.get("latitude"), 90), _coordinate(item.get("longitude"), 180)
                dwell = item.get("dwellSeconds", 0)
                try:
                    dwell = float(dwell)
                except (TypeError, ValueError):
                    return RouteSelection(None, reason="explicit_stops_invalid")
                if lat is None or lon is None or not math.isfinite(dwell) or not 0 <= dwell <= 3600:
                    return RouteSelection(None, reason="explicit_stops_invalid")
                stop_id = str(item.get("id") or "").strip()
                if not stop_id or len(stop_id) > 128:
                    return RouteSelection(None, reason="explicit_stops_invalid")
                stops.append((stop_id, lat, lon, dwell))
    prior = None
    if learner is not None:
        try:
            prior = learner.before(dt.date.fromisoformat(service_date))
        except (AttributeError, TypeError, ValueError):
            prior = None
    if source == "learned" and prior is not None:
        try:
            learned = [stop for stop in prior.learned_stops()
                       if stop.evidence_state == "confirmed"
                       and str(stop.route_code or "") == str(sample.get("route_label") or "").strip()
                       and str(stop.run_code or "") == str(sample.get("run_label") or "").strip()
                       and _identity(stop.trip_type) == _identity(sample.get("tripType"))
                       and str(stop.target_identity or "") == sample_target_identity]
        except (AttributeError, TypeError, ValueError):
            learned = []
        if learned:
            observed_order = _observed_learned_order(prior, learned, sample, current_match)
            if observed_order is None:
                return RouteSelection(None, reason="learned_route_order_unsupported")
            learned, observed_suffix, matched_fix_at, reason = observed_order
            if learned is None:
                return RouteSelection(None, reason=reason)
            variants = [set(stop.variant_ids) for stop in learned if stop.variant_ids]
            if variants and not set.intersection(*variants):
                return RouteSelection(None, reason="learned_route_variants_diverge")
            stops = [(f"{stop.physical_stop_id}@{stop.occurrence_role}", float(stop.latitude), float(stop.longitude),
                      max(0.0, float(stop.median_dwell_seconds or 0.0))) for stop in learned]
    if morning:
        explicit_origin = entry.get("origin") if entry is not None else None
        if isinstance(explicit_origin, Mapping):
            lat = _coordinate(explicit_origin.get("latitude"), 90)
            lon = _coordinate(explicit_origin.get("longitude"), 180)
            identifier = str(explicit_origin.get("id") or "").strip()
            if lat is None or lon is None or not identifier or len(identifier) > 128:
                return RouteSelection(None, reason="explicit_origin_invalid")
            origin, origin_id = (lat, lon), identifier
        elif stops:
            # On a morning trip the opposite endpoint is the *later*
            # school drop-off. The earliest ordered preceding stop is the
            # supported start of this student-pickup route segment.
            origin_id, lat, lon, _dwell = stops.pop(0)
            origin = (lat, lon)
        else:
            return RouteSelection(None, reason="morning_preceding_origin_unavailable")
    if not stops and source == "learned":
        # The authorized school and student stop still support a traffic
        # request. Without confirmed intervening stops this is an endpoint
        # scenario, never verified coverage of the bus route.
        source = "endpoints_only"
    if len(stops) > 25:
        return RouteSelection(None, reason="route_waypoint_limit")
    ids = [origin_id, *(item[0] for item in stops), "student_target"]
    if len(set(ids)) != len(ids):
        return RouteSelection(None, reason="route_stop_identity_ambiguous")
    waypoints = (RouteWaypoint(ids[0], origin[0], origin[1], "fixed_stop"),
                 *(RouteWaypoint(item[0], item[1], item[2], "fixed_stop") for item in stops),
                 RouteWaypoint(ids[-1], target[0], target[1], "fixed_stop"))
    # From-school origin time is a school pickup/departure floor. A to-school
    # origin has no supported departure clock unless privately supplied.
    if departure_clock is None and _identity(sample.get("tripType")) == "fromschool":
        departure_clock = sample.get("originStopTime")
    official_floor = _clock_on_service_day(departure_clock, service_date, zone)
    floor = official_floor
    departure_evidence: Optional[dict[str, Any]] = None
    if not morning:
        departure_evidence = {
            "officialAt": official_floor.isoformat() if official_floor else None,
            "officialSource": "private_route_plan" if entry is not None and departure_clock is not None
                              else "parent_portal_schedule" if official_floor else None,
            "historicalMedianAt": None,
            "supportingJourneys": 0,
            "selectedSource": "official" if official_floor else None,
        }
        if learner is not None and None not in origin:
            try:
                prior_departure = prior.prior_origin_departure_evidence(
                    service_date=dt.date.fromisoformat(service_date),
                    route_code=str(sample.get("route_label") or "").strip(),
                    run_code=str(sample.get("run_label") or "").strip(),
                    target_identity=sample_target_identity,
                    latitude=origin[0], longitude=origin[1],
                )
                if prior_departure is not None:
                    median_local = (dt.datetime.combine(dt.date.fromisoformat(service_date),
                                                        dt.time(), tzinfo=prior.local_timezone)
                                    + dt.timedelta(minutes=float(prior_departure["medianDepartureMinute"])))
                    historical_floor = median_local.astimezone(dt.timezone.utc)
                    departure_evidence["historicalMedianAt"] = historical_floor.isoformat()
                    departure_evidence["supportingJourneys"] = int(prior_departure["supportingJourneys"])
                    if floor is None or historical_floor > floor:
                        floor = historical_floor
                        departure_evidence["selectedSource"] = "historical_median"
            except (AttributeError, KeyError, TypeError, ValueError):
                pass
        departure_evidence["selectedDepartureAt"] = floor.isoformat() if floor else None
    if morning and learner is not None:
        from stoptime.predeparture import historical_preceding_departure_evidence
        historical_departure=historical_preceding_departure_evidence(sample,learner,origin)
        departure_evidence={
            'officialAt':official_floor.isoformat() if official_floor else None,
            'officialSource':'private_route_plan' if official_floor else None,
            'historicalMedianAt':None,'supportingJourneys':0,
            'selectedSource':'official' if official_floor else None,
        }
        if historical_departure is not None:
            historical_floor=(dt.datetime.combine(dt.date.fromisoformat(service_date),dt.time(),tzinfo=_local_timezone(zone))
                +dt.timedelta(minutes=historical_departure['medianDepartureMinute'])).astimezone(dt.timezone.utc)
            departure_evidence.update(historicalMedianAt=historical_floor.isoformat(),
                                     supportingJourneys=historical_departure['supportingJourneys'])
            if floor is None or historical_floor>floor:
                floor=historical_floor;departure_evidence['selectedSource']='historical_median'
        departure_evidence['selectedDepartureAt']=floor.isoformat() if floor else None
    plan_stops = (PlanStop(ids[0], departure_floor_at=floor),
                  *(PlanStop(item[0], item[3]) for item in stops), PlanStop(ids[-1]))
    identity = [(point.waypoint_id, round(point.latitude, 7), round(point.longitude, 7)) for point in waypoints]
    route_hash = hashlib.sha256(json.dumps([journey_id, target_id, source, identity], separators=(",", ":")).encode()).hexdigest()[:24]
    plan = JourneyPlan(journey_id, target_id, f"route-v1:{route_hash}", tuple(ids), tuple(plan_stops), ids[-1])
    historical = None
    if source == "learned" and prior is not None:
        historical = _historical_leg_evidence(prior, sample, plan, morning)
    current_index = None
    source_wait = 0.0
    wait_source = None
    if observed_suffix is not None:
        if observed_suffix:
            first = next((index for index, identifier in enumerate(ids)
                          if identifier.split("@")[0] == observed_suffix[0]), None)
            current_index = first - 1 if first is not None and first > 0 else None
        else:
            current_index = len(ids) - 2
        if current_index is not None:
            lat, lon = _coordinate(sample.get("busLatitude"), 90), _coordinate(sample.get("busLongitude"), 180)
            point = waypoints[current_index]
            if None not in (lat, lon) and _distance_miles((lat, lon), (point.latitude, point.longitude)) <= .03:
                source_wait = plan_stops[current_index].dwell_seconds
                wait_source = "historical_typical"
    return RouteSelection(plan, tuple(waypoints), source, "", historical, departure_evidence,
                          current_index, matched_fix_at, source_wait, wait_source)


def select_route_plan(sample, *, journey_id, target_id, explicit_entries=(), learner=None,
                      current_match=None, service_timezone=None):
    """Acquire comparable road evidence for history models, with route fallback."""
    from stoptime.predeparture import historical_predeparture
    now = _timestamp(sample.get('observedAt'))
    origin = (_coordinate(sample.get('originLatitude'), 90),
              _coordinate(sample.get('originLongitude'), 180))
    target = (_coordinate(sample.get('targetLatitude'), 90),
              _coordinate(sample.get('targetLongitude'), 180))
    current = (_coordinate(sample.get('busLatitude'), 90),
               _coordinate(sample.get('busLongitude'), 180))
    scope = (str(sample.get('route_label') or ''), _identity(sample.get('tripType')),
             str(sample.get('run_label') or ''), str(sample.get('_targetIdentity') or ''))
    valid_match = bool(current_match is not None and current_match.usable
        and current_match.scope == scope
        and current_match.source_fix_at == _timestamp(sample.get('gpsLastUpdate'))
        and str(sample.get('identityEvidenceState') or '').casefold() == 'matched'
        and str(sample.get('telemetryState') or '').casefold() == 'fresh'
        and not any(sample.get(k) for k in ('arrivalConfirmed','assignmentChanged',
            'targetChanged','invalidTelemetry','quarantined')))
    if journey_id and target_id and now is not None and None not in target:
        preliminary = historical_predeparture(sample, learner, now=now)
        at_origin = None not in (*current, *origin) and _distance_miles(current, origin) <= .12
        fresh_fix = _timestamp(sample.get('gpsLastUpdate'))
        trusted_away = (None not in (*current, *origin) and fresh_fix is not None
            and -30 <= (now - fresh_fix).total_seconds() <= MAX_FRESH_FIX_AGE_SECONDS
            and str(sample.get('identityEvidenceState') or '').casefold() == 'matched'
            and str(sample.get('telemetryState') or '').casefold() == 'fresh'
            and not any(sample.get(k) for k in ('assignmentChanged', 'targetChanged', 'invalidTelemetry', 'quarantined'))
            and _distance_miles(current, origin) > .2)
        assumed = (_timestamp(preliminary.provenance.estimate.get('departureAssumedAt'))
                   if preliminary is not None else None)
        if (scope[1] == "fromschool" and preliminary is not None and None not in origin and not trusted_away
                and (not valid_match or at_origin and assumed is not None and now < assumed)):
            points = (RouteWaypoint('route_origin', *origin, 'fixed_stop'),
                      RouteWaypoint('student_target', *target))
            identity = [journey_id, target_id, 'history-origin', origin, target]
            route_id = 'history-origin:' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
            plan = JourneyPlan(journey_id, target_id, route_id,
                tuple(p.waypoint_id for p in points),
                (PlanStop('route_origin', departure_floor_at=assumed), PlanStop('student_target')),
                'student_target')
            return RouteSelection(plan, points, 'historical_traffic_proxy', 'history_origin_road_probe')
        if valid_match and None not in current:
            points = (RouteWaypoint('current_bus_fix', *current, 'current_fix'),
                      RouteWaypoint('student_target', *target))
            route_id = 'history-current:' + hashlib.sha256((journey_id + target_id).encode()).hexdigest()[:24]
            plan = JourneyPlan(journey_id, target_id, route_id,
                tuple(p.waypoint_id for p in points),
                (PlanStop('current_bus_fix'), PlanStop('student_target')), 'student_target')
            preceding_origin = None
            if scope[1] == "toschool":
                # The proxy plan has no fixed origin; the strict plan knows the
                # preceding stop a waiting bus is expected to leave.
                try:
                    strict = _select_route_plan_strict(sample, journey_id=journey_id, target_id=target_id,
                        explicit_entries=explicit_entries, learner=learner, current_match=current_match,
                        service_timezone=service_timezone)
                    first = strict.waypoints[0] if strict.plan is not None and strict.waypoints else None
                    if first is not None and first.kind == "fixed_stop":
                        preceding_origin = (first.latitude, first.longitude)
                except Exception:
                    preceding_origin = None
            return RouteSelection(plan, points, 'historical_traffic_proxy', 'history_current_road_probe',
                                  current_waypoint_index=0, current_fix_at=current_match.source_fix_at,
                                  preceding_origin=preceding_origin)
    return _select_route_plan_strict(sample, journey_id=journey_id, target_id=target_id,
        explicit_entries=explicit_entries, learner=learner, current_match=current_match,
        service_timezone=service_timezone)
