"""Learn recurring route stops and journey components from completed trips.

The learner consumes already-loaded, already-scoped journey fixes.  It owns
the route-learning rules and caches, but does not read CSVs, match a live bus,
call a routing provider, or calculate an ETA.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import statistics
from dataclasses import dataclass, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from stoptime.household import household


EARTH_RADIUS_MILES = 3958.7613
LIVE_HISTORY_HORIZON_DAYS = 90
SessionId = Tuple[str, ...]


def _local_timezone(value: Any = None) -> dt.tzinfo:
    if isinstance(value, dt.tzinfo):
        return value
    name = str(value or "").strip() or household().timezone
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown local timezone: {name}") from exc


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(a))


def _minutes_of_day(value: dt.datetime) -> float:
    local = value
    return local.hour * 60 + local.minute + local.second / 60.0


def _quantile(values: Iterable[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _finite_nonnegative(value: Any, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return max(0.0, float(default))
    if not math.isfinite(parsed):
        return max(0.0, float(default))
    return max(0.0, parsed)


def _route_session_identity(session_id: SessionId) -> Tuple[str, ...]:
    """Return route identity without service day or opaque journey key."""

    return session_id[1:5]


def _opaque_stop_id(
    route_code: str,
    run_code: str,
    trip_type: str,
    target_identity: str,
    latitude: float,
    longitude: float,
    cluster_key: Optional[str] = None,
) -> str:
    """Create a stable private stop key without exposing its coordinates."""

    spatial_key = cluster_key or f"medoid:{latitude:.4f},{longitude:.4f}"
    payload = "|".join((route_code, run_code, trip_type, target_identity, spatial_key)).encode("utf-8")
    return "stop-" + hashlib.sha256(payload).hexdigest()[:16]


@dataclass(frozen=True)
class LearnedStop:
    """A recurring dwell inference; it is not an official scheduled stop."""

    route_code: str
    run_code: str
    trip_type: str
    latitude: float
    longitude: float
    journey_count: int
    median_dwell_seconds: float
    median_minutes_before_target: float
    evidence_state: str
    position_before_target: int
    target_identity: str = ""
    physical_stop_id: str = ""
    occurrence_role: str = "stop"
    relative_ordinal_to_target: int = 0
    variant_ids: Tuple[str, ...] = ()
    support_journeys: Tuple[str, ...] = ()
    label: str = "learned_stop"
    median_arrival_minute: Optional[float] = None
    median_departure_minute: Optional[float] = None
    dwell_clock_supported: bool = False
    canonical_cluster_key: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """Return coordinate-private provenance for this learned stop."""

        return {
            "physicalStopId": self.physical_stop_id,
            "occurrenceRole": self.occurrence_role,
            "relativeOrdinalToTarget": self.relative_ordinal_to_target,
            "journeyCount": self.journey_count,
            "supportingJourneys": len(self.support_journeys) or self.journey_count,
            "evidenceState": self.evidence_state,
            "label": self.label,
            "medianDwellSeconds": _finite_nonnegative(self.median_dwell_seconds),
            "dwellClockSupported": self.dwell_clock_supported,
        }


@dataclass(frozen=True)
class DepartureProfile:
    """A recurring from-school origin and its observed departure window."""

    route_code: str
    run_code: str
    trip_type: str
    latitude: float
    longitude: float
    journey_count: int
    median_departure_minute: float
    low_departure_minute: float
    high_departure_minute: float
    evidence_state: str
    target_identity: str = ""


@dataclass(frozen=True)
class _DwellEvent:
    session_id: SessionId
    latitude: float
    longitude: float
    dwell_seconds: float
    minutes_before_target: float
    arrival_at: Optional[dt.datetime] = None
    departure_at: Optional[dt.datetime] = None
    episode_center_latitude: Optional[float] = None
    episode_center_longitude: Optional[float] = None


class RouteLearner:
    """Learn stops and coherent journey components from complete prior trips.

    ``journeys`` is keyed by ``(serviceDate, route_label, normalizedTrip,
    run_label, targetIdentity)`` and contains the existing history point records.
    The input boundary stays structural so the learner does not depend on the
    CSV loader or the forecast model's ``HistoryPoint`` class.
    """

    def __init__(
        self,
        journeys: Mapping[SessionId, Sequence[Any]],
        local_timezone: Any = None,
        *,
        history_horizon_days: int = LIVE_HISTORY_HORIZON_DAYS,
    ) -> None:
        if history_horizon_days <= 0:
            raise ValueError("history_horizon_days must be positive")
        self.local_timezone = _local_timezone(local_timezone)
        self.history_horizon_days = int(history_horizon_days)
        self.journeys: Dict[SessionId, Tuple[Any, ...]] = {
            tuple(session_id): tuple(points)
            for session_id, points in journeys.items()
        }
        self.points: Tuple[Any, ...] = tuple(
            point for journey in self.journeys.values() for point in journey
        )
        self.completed_runs = len(self.journeys)
        self._learned_stop_cache: Dict[Tuple[Any, ...], Tuple[LearnedStop, ...]] = {}
        self._departure_profile_cache: Dict[Tuple[Any, ...], Tuple[DepartureProfile, ...]] = {}
        self._journey_component_cache: Dict[Tuple[Any, ...], Tuple[Dict[str, Any], ...]] = {}
        self._dwell_clock_cache: Dict[Tuple[Any, ...], Mapping[str, Any]] = {}
        self._prior_cache: Dict[dt.date, "RouteLearner"] = {}

    @staticmethod
    def _distinct_journey_points(points: Iterable[Any]) -> List[Any]:
        distinct: Dict[dt.datetime, Any] = {}
        for point in sorted(points, key=lambda item: (item.fix_at, item.observed_at)):
            distinct.setdefault(point.fix_at, point)
        return list(distinct.values())

    def before(self, service_date: dt.date) -> "RouteLearner":
        """Return a cached learner using only the configured prior-day window."""

        if not isinstance(service_date, dt.date) or isinstance(service_date, dt.datetime):
            raise TypeError("service_date must be a date")
        cached = self._prior_cache.get(service_date)
        if cached is not None:
            return cached
        eligible: Dict[SessionId, Tuple[Any, ...]] = {}
        for session_id, points in self.journeys.items():
            prior_points = tuple(
                point for point in points
                if 0 < (service_date - point.observed_at.astimezone(self.local_timezone).date()).days
                <= self.history_horizon_days
            )
            if prior_points:
                eligible[session_id] = prior_points
        if len(eligible) == len(self.journeys) and all(
            len(eligible[key]) == len(points) for key, points in self.journeys.items()
        ):
            self._prior_cache[service_date] = self
            return self
        prior = RouteLearner(
            eligible, self.local_timezone,
            history_horizon_days=self.history_horizon_days,
        )
        self._prior_cache[service_date] = prior
        return prior

    def departure_profiles(
        self,
        *,
        min_journeys: int = 3,
        confirmed_journeys: int = 5,
        anchor_radius_miles: float = 0.1,
        merge_radius_miles: float = 0.15,
        min_anchor_dwell_seconds: float = 120.0,
        origin_match_radius_miles: float = 0.2,
        max_interfix_seconds: float = 300.0,
    ) -> List[DepartureProfile]:
        """Infer recurring from-school origin dwells and departure windows."""

        cache_key = (
            min_journeys, confirmed_journeys, anchor_radius_miles,
            merge_radius_miles, min_anchor_dwell_seconds,
            origin_match_radius_miles, max_interfix_seconds,
        )
        cached = self._departure_profile_cache.get(cache_key)
        if cached is not None:
            return list(cached)

        anchors: List[Tuple[SessionId, float, float, float]] = []
        for session_id, points in self.journeys.items():
            if len(session_id) < 5 or session_id[2] != "fromschool":
                continue
            ordered = self._distinct_journey_points(points)
            if len(ordered) < 3:
                continue
            cluster = [ordered[0]]
            first_outside = None
            for point in ordered[1:]:
                center_latitude = statistics.median(item.latitude for item in cluster)
                center_longitude = statistics.median(item.longitude for item in cluster)
                if _haversine_miles(center_latitude, center_longitude, point.latitude, point.longitude) > anchor_radius_miles:
                    first_outside = point
                    break
                cluster.append(point)
            if first_outside is None or len(cluster) < 2:
                continue
            origin_latitude, origin_longitude = ordered[0].origin_latitude, ordered[0].origin_longitude
            if origin_latitude is None or origin_longitude is None:
                continue
            center_latitude = statistics.median(item.latitude for item in cluster)
            center_longitude = statistics.median(item.longitude for item in cluster)
            if _haversine_miles(center_latitude, center_longitude, origin_latitude, origin_longitude) > origin_match_radius_miles:
                continue
            dwell_seconds = (cluster[-1].fix_at - cluster[0].fix_at).total_seconds()
            if dwell_seconds < min_anchor_dwell_seconds:
                continue
            if any(
                not 0 < (right.fix_at - left.fix_at).total_seconds() <= max_interfix_seconds
                for left, right in zip(cluster, cluster[1:])
            ):
                continue
            if not 0 < (first_outside.fix_at - cluster[-1].fix_at).total_seconds() <= max_interfix_seconds:
                continue
            departure_at = cluster[-1].fix_at + (first_outside.fix_at - cluster[-1].fix_at) / 2
            anchors.append((session_id, center_latitude, center_longitude, _minutes_of_day(departure_at.astimezone(self.local_timezone))))

        groups: List[List[Tuple[SessionId, float, float, float]]] = []
        for anchor in anchors:
            best_group = None
            best_distance = None
            for group in groups:
                if _route_session_identity(group[0][0]) != _route_session_identity(anchor[0]):
                    continue
                distance = max(_haversine_miles(item[1], item[2], anchor[1], anchor[2]) for item in group)
                if distance <= merge_radius_miles and (best_distance is None or distance < best_distance):
                    best_group, best_distance = group, distance
            if best_group is None:
                groups.append([anchor])
            else:
                best_group.append(anchor)

        profiles = []
        for group in groups:
            if len(group) < min_journeys:
                continue
            minutes = [item[3] for item in group]
            profiles.append(DepartureProfile(
                route_code=group[0][0][1], run_code=group[0][0][3],
                trip_type=group[0][0][2],
                latitude=statistics.median(item[1] for item in group),
                longitude=statistics.median(item[2] for item in group),
                journey_count=len(group), median_departure_minute=statistics.median(minutes),
                low_departure_minute=_quantile(minutes, 0.2),
                high_departure_minute=_quantile(minutes, 0.8),
                evidence_state="confirmed" if len(group) >= confirmed_journeys else "provisional",
                target_identity=group[0][0][4] if len(group[0][0]) > 4 else "",
            ))
        profiles.sort(key=lambda item: (item.route_code, item.trip_type, item.run_code))
        self._departure_profile_cache[cache_key] = tuple(profiles)
        return list(profiles)

    def learned_stops(
        self,
        *,
        min_journeys: int = 3,
        confirmed_journeys: int = 5,
        dwell_radius_miles: float = 0.04,
        merge_radius_miles: float = 0.15,
        min_dwell_seconds: float = 20.0,
        target_exclusion_minutes: float = 1.0,
        max_interfix_seconds: float = 120.0,
    ) -> List[LearnedStop]:
        """Infer recurring ordered dwell clusters from completed journeys."""

        cache_key = (
            min_journeys, confirmed_journeys, dwell_radius_miles,
            merge_radius_miles, min_dwell_seconds,
            target_exclusion_minutes, max_interfix_seconds,
        )
        cached = self._learned_stop_cache.get(cache_key)
        if cached is not None:
            return list(cached)

        events: List[_DwellEvent] = []
        for session_id, raw_points in self.journeys.items():
            ordered = self._distinct_journey_points(raw_points)
            cluster: List[Any] = []

            def finish_cluster() -> None:
                if len(cluster) < 2:
                    return
                dwell_seconds = (cluster[-1].fix_at - cluster[0].fix_at).total_seconds()
                if dwell_seconds < min_dwell_seconds:
                    return
                if any(
                    not 0 < (right.fix_at - left.fix_at).total_seconds() <= max_interfix_seconds
                    for left, right in zip(cluster, cluster[1:])
                ):
                    return
                remaining = statistics.median(point.remaining_minutes for point in cluster)
                if remaining <= target_exclusion_minutes:
                    return
                events.append(_DwellEvent(
                    session_id=session_id,
                    latitude=statistics.median(point.latitude for point in cluster),
                    longitude=statistics.median(point.longitude for point in cluster),
                    dwell_seconds=dwell_seconds, minutes_before_target=remaining,
                ))

            for point in ordered:
                if cluster:
                    center_latitude = statistics.median(item.latitude for item in cluster)
                    center_longitude = statistics.median(item.longitude for item in cluster)
                    if _haversine_miles(center_latitude, center_longitude, point.latitude, point.longitude) > dwell_radius_miles:
                        finish_cluster()
                        cluster = []
                cluster.append(point)
            finish_cluster()

        dwell_groups: List[List[_DwellEvent]] = []
        for event in events:
            best_group = None
            best_distance = None
            for group in dwell_groups:
                if _route_session_identity(group[0].session_id) != _route_session_identity(event.session_id):
                    continue
                if any(item.session_id == event.session_id for item in group):
                    continue
                distance = max(_haversine_miles(item.latitude, item.longitude, event.latitude, event.longitude) for item in group)
                if distance <= merge_radius_miles and (best_distance is None or distance < best_distance):
                    best_group, best_distance = group, distance
            if best_group is None:
                dwell_groups.append([event])
            else:
                best_group.append(event)

        candidates: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = {}
        departure_profiles = self.departure_profiles()
        events_by_session: Dict[SessionId, List[_DwellEvent]] = {}
        for event in events:
            events_by_session.setdefault(event.session_id, []).append(event)
        for group in dwell_groups:
            if len(group) < min_journeys:
                continue
            route_code, trip_type, run_code = group[0].session_id[1:4]
            target_identity = group[0].session_id[4] if len(group[0].session_id) > 4 else ""
            center_latitude = statistics.median(event.latitude for event in group)
            center_longitude = statistics.median(event.longitude for event in group)
            anchor_event = min(group, key=lambda event: (event.session_id[0], event.session_id))
            anchor_events = sorted(
                events_by_session.get(anchor_event.session_id, []),
                key=lambda event: (-event.minutes_before_target, event.latitude, event.longitude),
            )
            anchor_ordinal = next((ordinal for ordinal, event in enumerate(anchor_events, 1) if event is anchor_event), 1)
            canonical_cluster_key = f"anchor:{anchor_event.session_id[0]}:{anchor_ordinal}"
            if any(
                profile.route_code == route_code and profile.run_code == run_code
                and profile.trip_type == trip_type
                and (not target_identity or not profile.target_identity or profile.target_identity == target_identity)
                and _haversine_miles(center_latitude, center_longitude, profile.latitude, profile.longitude) <= merge_radius_miles
                for profile in departure_profiles
            ):
                continue
            candidates.setdefault((route_code, trip_type, run_code, target_identity), []).append({
                "latitude": center_latitude, "longitude": center_longitude,
                "journey_count": len(group),
                "dwell_seconds": statistics.median(event.dwell_seconds for event in group),
                "remaining_minutes": statistics.median(event.minutes_before_target for event in group),
                "canonical_cluster_key": canonical_cluster_key,
            })

        learned: List[LearnedStop] = []
        for (route_code, trip_type, run_code, target_identity), route_candidates in sorted(candidates.items()):
            route_candidates.sort(key=lambda item: item["remaining_minutes"])
            for position, candidate in enumerate(route_candidates, start=1):
                count = candidate["journey_count"]
                learned.append(LearnedStop(
                    route_code=route_code, run_code=run_code, trip_type=trip_type,
                    latitude=candidate["latitude"], longitude=candidate["longitude"],
                    journey_count=count, median_dwell_seconds=candidate["dwell_seconds"],
                    median_minutes_before_target=candidate["remaining_minutes"],
                    evidence_state="confirmed" if count >= confirmed_journeys else "provisional",
                    position_before_target=position, target_identity=target_identity,
                    canonical_cluster_key=str(candidate.get("canonical_cluster_key") or ""),
                ))

        enriched: List[LearnedStop] = []
        for stop in learned:
            supporting_sessions: List[str] = []
            variants: set[str] = set()
            for session_id, journey_points in self.journeys.items():
                if (
                    len(session_id) < 5 or session_id[1] != stop.route_code
                    or session_id[2] != stop.trip_type or session_id[3] != stop.run_code
                    or (stop.target_identity and session_id[4] != stop.target_identity)
                ):
                    continue
                if any(
                    _haversine_miles(point.latitude, point.longitude, stop.latitude, stop.longitude) <= merge_radius_miles
                    for point in journey_points
                ):
                    supporting_sessions.append("|".join(session_id))
                    variants.update(str(point.route_variant_id) for point in journey_points if point.route_variant_id)
            physical_id = _opaque_stop_id(
                stop.route_code, stop.run_code, stop.trip_type, stop.target_identity,
                stop.latitude, stop.longitude,
                cluster_key=stop.canonical_cluster_key or f"ordered-cluster:{stop.position_before_target}",
            )
            enriched.append(replace(
                stop, physical_stop_id=physical_id,
                occurrence_role=f"stop_before_target_{stop.position_before_target}",
                relative_ordinal_to_target=stop.position_before_target,
                variant_ids=tuple(sorted(variants)), support_journeys=tuple(sorted(supporting_sessions)),
                label="learned_stop",
            ))
        self._learned_stop_cache[cache_key] = tuple(enriched)
        return list(enriched)

    def _journey_episode_events(
        self,
        session_id: SessionId,
        *,
        dwell_radius_miles: float = 0.04,
        min_dwell_seconds: float = 20.0,
        target_exclusion_minutes: float = 1.0,
        max_interfix_seconds: float = 120.0,
    ) -> List[Dict[str, Any]]:
        """Extract one journey's bounded dwell episodes from distinct fixes."""

        points = self._distinct_journey_points(self.journeys.get(session_id, ()))
        episodes: List[Dict[str, Any]] = []
        cluster: List[Any] = []

        def finish() -> None:
            if len(cluster) < 2:
                return
            span = (cluster[-1].fix_at - cluster[0].fix_at).total_seconds()
            if span < min_dwell_seconds or any(
                not 0 < (right.fix_at - left.fix_at).total_seconds() <= max_interfix_seconds
                for left, right in zip(cluster, cluster[1:])
            ):
                return
            remaining = statistics.median(item.remaining_minutes for item in cluster)
            if remaining <= target_exclusion_minutes:
                return
            episodes.append({
                "sessionId": session_id, "arrivalAt": cluster[0].fix_at,
                "lastInsideAt": cluster[-1].fix_at, "departureAt": cluster[-1].fix_at,
                "departureIntervalSeconds": span, "dwellSeconds": span,
                "latitude": statistics.median(item.latitude for item in cluster),
                "longitude": statistics.median(item.longitude for item in cluster),
                "remainingMinutes": remaining,
                "routeVariantId": next((item.route_variant_id for item in cluster if item.route_variant_id), None),
            })

        for point in points:
            if cluster:
                center_latitude = statistics.median(item.latitude for item in cluster)
                center_longitude = statistics.median(item.longitude for item in cluster)
                gap = (point.fix_at - cluster[-1].fix_at).total_seconds()
                if gap <= 0 or gap > max_interfix_seconds or _haversine_miles(
                    center_latitude, center_longitude, point.latitude, point.longitude
                ) > dwell_radius_miles:
                    finish()
                    cluster = []
            cluster.append(point)
        finish()
        return episodes

    def journey_components(
        self,
        *,
        route_code: str = "",
        run_code: str = "",
        trip_type: str = "",
        target_identity: str = "",
    ) -> List[Dict[str, Any]]:
        """Return each completed journey's coherent ordered stop/leg record."""

        trip_type = "".join(character for character in str(trip_type or "").casefold() if character.isalnum())
        key = (route_code, run_code, trip_type, target_identity)
        cached = self._journey_component_cache.get(key)
        if cached is not None:
            return [dict(item) for item in cached]
        stops = self.learned_stops()
        result: List[Dict[str, Any]] = []
        for session_id, raw_points in sorted(self.journeys.items()):
            if len(session_id) < 5 or (route_code and session_id[1] != route_code):
                continue
            if run_code and session_id[3] != run_code:
                continue
            if trip_type and session_id[2] != trip_type:
                continue
            if target_identity and session_id[4] != target_identity:
                continue
            ordered = self._distinct_journey_points(raw_points)
            if not ordered:
                continue
            episodes = self._journey_episode_events(session_id)
            public_stops: List[Dict[str, Any]] = []
            for episode in episodes:
                nearest = min(
                    (stop for stop in stops
                     if stop.route_code == session_id[1] and stop.run_code == session_id[3]
                     and stop.trip_type == session_id[2]
                     and (not stop.target_identity or stop.target_identity == session_id[4])),
                    key=lambda stop: _haversine_miles(
                        episode["latitude"], episode["longitude"], stop.latitude, stop.longitude
                    ), default=None,
                )
                if nearest is None or _haversine_miles(
                    episode["latitude"], episode["longitude"], nearest.latitude, nearest.longitude
                ) > 0.15:
                    continue
                episode["physicalStopId"] = nearest.physical_stop_id
                public_stops.append({
                    "physicalStopId": nearest.physical_stop_id,
                    "occurrenceRole": nearest.occurrence_role,
                    "arrivalAt": episode["arrivalAt"].isoformat(timespec="seconds"),
                    "departureAt": episode["departureAt"].isoformat(timespec="seconds"),
                    "dwellSeconds": _finite_nonnegative(episode["dwellSeconds"]),
                })
            arrival_at = ordered[-1].fix_at
            legs: List[Dict[str, Any]] = []
            cursor = ordered[0].fix_at
            cursor_stop: Optional[str] = None
            for episode in sorted(episodes, key=lambda item: item["arrivalAt"]):
                stop_id = episode.get("physicalStopId")
                if stop_id is None:
                    continue
                legs.append({
                    "fromPhysicalStopId": cursor_stop,
                    "toPhysicalStopId": stop_id,
                    "travelSeconds": _finite_nonnegative((episode["arrivalAt"] - cursor).total_seconds()),
                })
                cursor = episode["departureAt"]
                cursor_stop = stop_id
            legs.append({
                "fromPhysicalStopId": cursor_stop,
                "toPhysicalStopId": "student_stop",
                "travelSeconds": _finite_nonnegative((arrival_at - cursor).total_seconds()),
            })
            result.append({
                "journeyId": "|".join(session_id), "serviceDate": session_id[0],
                "routeVariantId": next((point.route_variant_id for point in ordered if point.route_variant_id), None),
                "stops": public_stops, "legs": legs,
                "arrivalAt": arrival_at.isoformat(timespec="seconds"),
                "totalMinutes": _finite_nonnegative((arrival_at - ordered[0].fix_at).total_seconds() / 60.0),
            })
        self._journey_component_cache[key] = tuple(result)
        return [dict(item) for item in result]

    def dwell_clock_models(self) -> Dict[str, Dict[str, Any]]:
        """Fit interpretable early/on-time/late release-clock dwell models."""

        key = ("all",)
        cached = self._dwell_clock_cache.get(key)
        if cached is not None:
            return {name: dict(value) for name, value in cached.items()}
        stops = self.learned_stops()
        by_stop: Dict[str, List[Dict[str, Any]]] = {stop.physical_stop_id: [] for stop in stops}
        for session_id in self.journeys:
            episodes = self._journey_episode_events(session_id)
            for episode in episodes:
                nearest = min(
                    stops,
                    key=lambda stop: _haversine_miles(episode["latitude"], episode["longitude"], stop.latitude, stop.longitude),
                    default=None,
                )
                if nearest is None or _haversine_miles(
                    episode["latitude"], episode["longitude"], nearest.latitude, nearest.longitude
                ) > 0.15:
                    continue
                episode = dict(episode)
                episode["physicalStopId"] = nearest.physical_stop_id
                by_stop.setdefault(nearest.physical_stop_id, []).append(episode)
        models: Dict[str, Dict[str, Any]] = {}
        for stop_id, episodes in by_stop.items():
            sessions = {"|".join(item["sessionId"]) for item in episodes}
            arrivals = [_minutes_of_day(item["arrivalAt"].astimezone(self.local_timezone)) for item in episodes]
            dwells = [_finite_nonnegative(item["dwellSeconds"]) for item in episodes]
            if len(sessions) < 5:
                continue
            anchor = statistics.median(arrivals)
            bins = {int(((minute - anchor + 720.0) % 1440.0 - 720.0) // 5) for minute in arrivals}
            if len(bins) < 2:
                continue
            unwrapped = [anchor + ((minute - anchor + 720.0) % 1440.0 - 720.0) for minute in arrivals]
            observed_departures = [arrival + dwell / 60.0 for arrival, dwell in zip(unwrapped, dwells)]
            release = statistics.median(observed_departures)
            minimum = _quantile(dwells, 0.2) / 60.0
            modeled = [max(release, arrival + minimum) for arrival in unwrapped]
            unconditional = statistics.median(dwells) / 60.0
            model_error = statistics.median(abs(actual - predicted) for actual, predicted in zip(observed_departures, modeled))
            baseline_error = statistics.median(
                abs(actual - (arrival + unconditional))
                for actual, arrival in zip(observed_departures, unwrapped)
            )
            if model_error >= baseline_error:
                continue
            models[stop_id] = {
                "physicalStopId": stop_id,
                "releaseClockMinutes": release % 1440.0,
                "minimumServiceDwellSeconds": _finite_nonnegative(minimum * 60.0),
                "supportingJourneys": len(sessions),
                "arrivalClockBins": len(bins),
                "fitErrorMinutes": model_error,
                "evidenceState": "confirmed",
                "supported": True,
            }
        self._dwell_clock_cache[key] = {name: dict(value) for name, value in models.items()}
        return models

    def conditional_dwell_seconds(
        self,
        stop: LearnedStop | str,
        arrival_at: dt.datetime,
        *,
        elapsed_seconds: float = 0.0,
    ) -> Optional[float]:
        """Project remaining dwell from a supported release clock."""

        stop_id = stop if isinstance(stop, str) else stop.physical_stop_id
        model = self.dwell_clock_models().get(stop_id)
        if not model or arrival_at.tzinfo is None or arrival_at.utcoffset() is None:
            return None
        arrival_minutes = _minutes_of_day(arrival_at.astimezone(self.local_timezone))
        release = float(model["releaseClockMinutes"])
        minimum = _finite_nonnegative(model.get("minimumServiceDwellSeconds"))
        release_wait = (release - arrival_minutes) % 1440.0
        if release_wait > 720.0:
            release_wait = 0.0
        predicted = max(minimum, release_wait * 60.0)
        return _finite_nonnegative(predicted - _finite_nonnegative(elapsed_seconds))

    def prior_origin_departure_evidence(
        self,
        *,
        service_date: dt.date,
        route_code: str,
        run_code: str,
        target_identity: str,
        latitude: float,
        longitude: float,
    ) -> Optional[Dict[str, Any]]:
        """Summarize prior exact-scope school departures at the supplied anchor."""

        prior = self.before(service_date)
        departures: List[float] = []
        for session_id, raw_points in prior.journeys.items():
            if len(session_id) < 5 or session_id[1:5] != (route_code, "fromschool", run_code, target_identity):
                continue
            points = prior._distinct_journey_points(raw_points)
            inside = [point for point in points if _haversine_miles(
                latitude, longitude, point.latitude, point.longitude
            ) <= 0.12]
            if len(inside) < 2:
                continue
            last_inside = inside[-1]
            first_outside = next((point for point in points if point.fix_at > last_inside.fix_at
                                  and _haversine_miles(latitude, longitude, point.latitude, point.longitude) > 0.12), None)
            if first_outside is None or not 0 < (first_outside.fix_at - last_inside.fix_at).total_seconds() <= 120:
                continue
            departure = last_inside.fix_at + (first_outside.fix_at - last_inside.fix_at) / 2
            departures.append(_minutes_of_day(departure.astimezone(prior.local_timezone)))
        if len(departures) < 5:
            return None
        return {
            "source": "observed_origin_departures",
            "supportingJourneys": len(departures),
            "medianDepartureMinute": statistics.median(departures),
        }
