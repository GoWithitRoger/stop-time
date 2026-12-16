"""Strict one-request adapter for Google Routes API ordered-route evidence."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import math
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

from stoptime.http_json import http_json

ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
FIELD_MASK = (
    "routes.duration,routes.staticDuration,routes.distanceMeters,routes.polyline.encodedPolyline,"
    "routes.legs.duration,routes.legs.staticDuration,routes.legs.distanceMeters,"
    "routes.legs.polyline.encodedPolyline,fallbackInfo"
)
MAX_INTERMEDIATES = 25
MAX_POLYLINE_LENGTH = 200_000
GEOFENCE_RADIUS_METERS = 321.8688  # Canonical 0.2-mile app arrival boundary.
_EARTH_RADIUS_METERS = 3958.7613 * 1609.344  # Match the app's haversine radius.
_MAX_POLYLINE_POINTS = 10_000


def traffic_relevance_weight(evidence: Any, now: dt.datetime, scale_seconds: float = 180.0) -> float:
    """Age reduces influence continuously; impossible provider clocks reject it."""
    fetched = getattr(evidence, "fetched_at", None)
    requested = getattr(evidence, "requested_at", None)
    if (not isinstance(fetched, dt.datetime) or fetched.tzinfo is None
            or not isinstance(requested, dt.datetime) or requested.tzinfo is None
            or requested > fetched or fetched > now):
        return 0.0
    scale = max(1.0, float(scale_seconds))
    return 2.0 ** (-max(0.0, (now - fetched).total_seconds() - scale) / scale)


def _time(value: dt.datetime, name: str) -> dt.datetime:
    if not isinstance(value, dt.datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(dt.timezone.utc)


def _id(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError(f"{name} must be a non-empty string of at most 256 characters")
    return value


def _number(value: Any, name: str, maximum: float) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be numeric") from None
    if not math.isfinite(number) or not 0 <= number <= maximum:
        raise ValueError(f"{name} is out of range")
    return number


def _coordinate(value: Any, name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be numeric") from None
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError(f"{name} is out of range")
    return number


def _duration(value: Any, name: str) -> float:
    if not isinstance(value, str) or not value.endswith("s"):
        raise ValueError(f"{name} is missing or malformed")
    return _number(value[:-1], name, 86_400)


def _polyline(value: Any, name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, Mapping) or not isinstance(value.get("encodedPolyline"), str):
        raise ValueError(f"{name} is malformed")
    result = value["encodedPolyline"]
    if not result or len(result) > MAX_POLYLINE_LENGTH:
        raise ValueError(f"{name} is malformed")
    return result


def _parse_time(value: Any, name: str) -> dt.datetime:
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError(f"{name} must be an ISO timestamp")
    try:
        return _time(dt.datetime.fromisoformat(value.replace("Z", "+00:00")), name)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be an ISO timestamp") from None


def _waypoint_fingerprint(points: Sequence["RouteWaypoint"]) -> str:
    canonical = [[point.waypoint_id, point.latitude, point.longitude, point.kind] for point in points]
    encoded = json.dumps(canonical, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class RouteWaypoint:
    waypoint_id: str
    latitude: float
    longitude: float
    kind: str = "fixed_stop"

    def __post_init__(self) -> None:
        object.__setattr__(self, "waypoint_id", _id(self.waypoint_id, "waypoint_id"))
        object.__setattr__(self, "latitude", _coordinate(self.latitude, "latitude", -90, 90))
        object.__setattr__(self, "longitude", _coordinate(self.longitude, "longitude", -180, 180))
        if not isinstance(self.kind, str) or self.kind not in {"fixed_stop", "current_fix"}:
            raise ValueError("waypoint kind must be fixed_stop or current_fix")


@dataclass(frozen=True)
class RouteLegEvidence:
    leg_id: str
    origin_waypoint_id: str
    destination_waypoint_id: str
    duration_seconds: float
    distance_meters: float
    encoded_polyline: Optional[str] = None
    static_duration_seconds: Optional[float] = None

    def __post_init__(self) -> None:
        for name in ("leg_id", "origin_waypoint_id", "destination_waypoint_id"):
            object.__setattr__(self, name, _id(getattr(self, name), name))
        object.__setattr__(self, "duration_seconds", _number(self.duration_seconds, "duration_seconds", 86_400))
        object.__setattr__(self, "distance_meters", _number(self.distance_meters, "distance_meters", 1_609_344))
        if self.static_duration_seconds is not None:
            object.__setattr__(self, "static_duration_seconds", _number(self.static_duration_seconds, "static_duration_seconds", 86_400))
        if self.encoded_polyline is not None:
            object.__setattr__(self, "encoded_polyline", _polyline({"encodedPolyline": self.encoded_polyline}, "encoded_polyline"))


@dataclass(frozen=True)
class RouteGeofenceMapping:
    """Bounded road-center to first geofence-entry mapping, with no private shape.

    Driving time within the containing leg is proportional to polyline distance:
    this is a uniform-speed approximation, even with an intersected road shape.
    The radius-distance method is an explicit fallback, not a circle intersection.
    """

    radius_meters: float
    leg_index: int
    leg_distance_fraction: float
    method: str
    version: int = 1

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version != 1:
            raise ValueError("unsupported geofence mapping version")
        if not isinstance(self.radius_meters, (int, float)) or not isinstance(self.leg_distance_fraction, (int, float)):
            raise ValueError("geofence mapping radius and fraction must be numbers")
        radius = _number(self.radius_meters, "radius_meters", GEOFENCE_RADIUS_METERS)
        if radius != GEOFENCE_RADIUS_METERS:
            raise ValueError("geofence mapping must use the canonical 0.2-mile radius")
        if (isinstance(self.leg_index, bool) or not isinstance(self.leg_index, int)
                or not 0 <= self.leg_index <= MAX_INTERMEDIATES):
            raise ValueError("geofence mapping leg_index is out of range")
        fraction = _number(self.leg_distance_fraction, "leg_distance_fraction", 1)
        if (not isinstance(self.method, str)
                or self.method not in {"polyline_circle_intersection", "ordered_distance_radius_approximation"}):
            raise ValueError("unsupported geofence mapping method")
        object.__setattr__(self, "radius_meters", radius)
        object.__setattr__(self, "leg_distance_fraction", fraction)

    def to_state(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "radius_meters": self.radius_meters,
            "leg_index": self.leg_index,
            "leg_distance_fraction": self.leg_distance_fraction,
            "method": self.method,
        }

    @classmethod
    def from_state(cls, value: Any) -> "RouteGeofenceMapping":
        if not isinstance(value, Mapping) or set(value) != {
            "version", "radius_meters", "leg_index", "leg_distance_fraction", "method",
        }:
            raise ValueError("saved geofence mapping is malformed")
        return cls(**value)

    def suffix_driving_seconds(self, legs: Sequence[RouteLegEvidence]) -> float:
        """Driving after entry, assuming uniform speed within the entry leg."""
        if self.leg_index >= len(legs) or any(not isinstance(leg, RouteLegEvidence) for leg in legs):
            raise ValueError("geofence mapping does not match the ordered legs")
        return (legs[self.leg_index].duration_seconds * (1 - self.leg_distance_fraction)
                + sum(leg.duration_seconds for leg in legs[self.leg_index + 1:]))

    def suffix_dwell_waypoint_ids(self, waypoint_ids: Sequence[str]) -> Tuple[str, ...]:
        """Intermediate stop dwells at/after entry; the center target has no dwell."""
        if self.leg_index >= len(waypoint_ids) - 1:
            raise ValueError("geofence mapping does not match the ordered waypoints")
        return tuple(waypoint_ids[self.leg_index + 1:-1])


def _decode_leg_polyline(encoded: Optional[str]) -> Tuple[Tuple[float, float], ...]:
    """Bounded Google precision-5 decoder; unusable geometry never invalidates ETA."""
    if not encoded:
        return ()
    result = []
    index = latitude = longitude = 0
    while index < len(encoded) and len(result) < _MAX_POLYLINE_POINTS:
        values = []
        for _ in range(2):
            shift = value = 0
            while True:
                if index >= len(encoded):
                    return ()
                item = ord(encoded[index]) - 63
                index += 1
                if not 0 <= item <= 63:
                    return ()
                value |= (item & 0x1f) << shift
                shift += 5
                if item < 0x20:
                    break
                if shift > 35:
                    return ()
            values.append(~(value >> 1) if value & 1 else value >> 1)
        latitude += values[0]
        longitude += values[1]
        point = latitude / 100000.0, longitude / 100000.0
        if not -90 <= point[0] <= 90 or not -180 <= point[1] <= 180:
            return ()
        result.append(point)
    return tuple(result) if index == len(encoded) else ()


def _unit_vector(point: Tuple[float, float]) -> Tuple[float, float, float]:
    latitude, longitude = math.radians(point[0]), math.radians(point[1])
    scale = math.cos(latitude)
    return scale * math.cos(longitude), scale * math.sin(longitude), math.sin(latitude)


def _dot(a: Tuple[float, ...], b: Tuple[float, ...]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _cross(a: Tuple[float, ...], b: Tuple[float, ...]) -> Tuple[float, float, float]:
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _arc_angle(a: Tuple[float, ...], b: Tuple[float, ...]) -> float:
    cross = _cross(a, b)
    return math.atan2(math.sqrt(_dot(cross, cross)), max(-1.0, min(1.0, _dot(a, b))))


def _segment_circle_entry(
    a: Tuple[float, ...], b: Tuple[float, ...], center: Tuple[float, ...], angle: float,
) -> Optional[float]:
    """First spherical-cap entry on the shortest great-circle segment, as 0..1."""
    radius_angle = GEOFENCE_RADIUS_METERS / _EARTH_RADIUS_METERS
    if _arc_angle(a, center) <= radius_angle:
        return 0.0
    if angle <= 1e-12:
        return None
    # Antipodal endpoints do not identify a unique path. The caller rejects them.
    normal = _cross(a, b)
    norm = math.sqrt(_dot(normal, normal))
    tangent = _cross(tuple(value / norm for value in normal), a)
    first, second = _dot(center, a), _dot(center, tangent)
    amplitude = math.hypot(first, second)
    threshold = math.cos(radius_angle)
    if amplitude < threshold:
        return None
    half_width = math.acos(max(-1.0, min(1.0, threshold / amplitude)))
    phase = math.atan2(second, first)
    for turn in (-1, 0, 1):
        start = phase - half_width + turn * 2 * math.pi
        end = phase + half_width + turn * 2 * math.pi
        if end >= 0 and start <= angle:
            return max(0.0, min(1.0, start / angle))
    return None


def derive_geofence_mapping(
    evidence: "RouteTrafficEvidence", *, allow_distance_approximation: bool = False,
) -> Optional[RouteGeofenceMapping]:
    """Map first ordered road entry into the circle around the final waypoint.

    Earlier legs must be usable to assert a FIRST intersection. The opt-in
    fallback uses the final radius metres of raw ordered leg distance and can
    neither establish circle intersection nor detect an earlier loop into it.
    Existing validated scalar mappings also work after geometry-free restart.
    """
    if evidence.geofence_mapping is not None:
        return evidence.geofence_mapping
    center = _unit_vector(evidence.waypoint_coordinates[-1])
    for index, leg in enumerate(evidence.legs):
        points = _decode_leg_polyline(leg.encoded_polyline)
        if len(points) < 2:
            break
        vectors = tuple(_unit_vector(point) for point in points)
        angles = tuple(_arc_angle(a, b) for a, b in zip(vectors, vectors[1:]))
        total = sum(angles)
        if any(math.pi - angle < 1e-10 for angle in angles):
            break
        if total <= 1e-12 and leg.distance_meters > 0:
            break
        passed = 0.0
        for a, b, angle in zip(vectors, vectors[1:], angles):
            entry = _segment_circle_entry(a, b, center, angle)
            if entry is not None:
                fraction = (passed + angle * entry) / total if total > 1e-12 else 0.0
                return RouteGeofenceMapping(GEOFENCE_RADIUS_METERS, index,
                                            max(0.0, min(1.0, fraction)),
                                            "polyline_circle_intersection")
            passed += angle
    if not allow_distance_approximation:
        return None
    total_distance = sum(leg.distance_meters for leg in evidence.legs)
    if total_distance <= 0:
        return None
    entry_distance = max(0.0, total_distance - GEOFENCE_RADIUS_METERS)
    if entry_distance == 0:
        return RouteGeofenceMapping(GEOFENCE_RADIUS_METERS, 0, 0,
                                    "ordered_distance_radius_approximation")
    passed = 0.0
    for index, leg in enumerate(evidence.legs):
        if leg.distance_meters > 0 and passed + leg.distance_meters >= entry_distance:
            return RouteGeofenceMapping(GEOFENCE_RADIUS_METERS, index,
                                        (entry_distance - passed) / leg.distance_meters,
                                        "ordered_distance_radius_approximation")
        passed += leg.distance_meters
    return None


@dataclass(frozen=True)
class RouteTrafficEvidence:
    journey_id: str
    target_id: str
    route_id: str
    origin_kind: str
    observed_gps_at: Optional[dt.datetime]
    requested_at: dt.datetime
    fetched_at: dt.datetime
    departure_hypothesis_at: dt.datetime
    provider_departure_at: dt.datetime
    provider_departure_explicit: bool
    waypoint_ids: Tuple[str, ...]
    waypoint_coordinates: Tuple[Tuple[float, float], ...]
    legs: Tuple[RouteLegEvidence, ...]
    duration_seconds: float
    distance_meters: float
    encoded_polyline: Optional[str] = None
    geofence_mapping: Optional[RouteGeofenceMapping] = None
    static_duration_seconds: Optional[float] = None

    def to_state(self, *, include_private_geometry: bool = False) -> dict[str, Any]:
        """Return redacted evidence, optionally with owner-only restart geometry.

        The opt-in block is only for the private collector cache. Default
        serialization continues to omit coordinates and provider polylines.
        """
        state = {
            "schema": "route-traffic-evidence-v1",
            "journey_id": self.journey_id,
            "target_id": self.target_id,
            "route_id": self.route_id,
            "origin_kind": self.origin_kind,
            "observed_gps_at": self.observed_gps_at.isoformat().replace("+00:00", "Z") if self.observed_gps_at else None,
            "requested_at": self.requested_at.isoformat().replace("+00:00", "Z"),
            "fetched_at": self.fetched_at.isoformat().replace("+00:00", "Z"),
            "departure_hypothesis_at": self.departure_hypothesis_at.isoformat().replace("+00:00", "Z"),
            "provider_departure_at": self.provider_departure_at.isoformat().replace("+00:00", "Z"),
            "provider_departure_explicit": self.provider_departure_explicit,
            "waypoint_ids": list(self.waypoint_ids),
            "waypoint_fingerprint": _waypoint_fingerprint(tuple(
                RouteWaypoint(waypoint_id, lat, lon, kind)
                for waypoint_id, (lat, lon), kind in zip(
                    self.waypoint_ids, self.waypoint_coordinates,
                    (self.origin_kind,) + ("fixed_stop",) * (len(self.waypoint_ids) - 1),
                )
            )),
            "legs": [
                {
                    "leg_id": leg.leg_id,
                    "origin_waypoint_id": leg.origin_waypoint_id,
                    "destination_waypoint_id": leg.destination_waypoint_id,
                    "duration_seconds": leg.duration_seconds,
                    "distance_meters": leg.distance_meters,
                    **({"static_duration_seconds": leg.static_duration_seconds} if leg.static_duration_seconds is not None else {}),
                }
                for leg in self.legs
            ],
            "duration_seconds": self.duration_seconds,
            "distance_meters": self.distance_meters,
        }
        if self.static_duration_seconds is not None:
            state["static_duration_seconds"] = self.static_duration_seconds
        if self.geofence_mapping is not None:
            state["geofence_mapping"] = self.geofence_mapping.to_state()
        if include_private_geometry:
            polylines = [leg.encoded_polyline for leg in self.legs]
            # Preserve the original source even when unusually large provider
            # geometry cannot fit the bounded private cache. Missing geometry
            # never licenses a fabricated current-position projection.
            if sum(len(polyline or "") for polyline in polylines) > 48_000:
                polylines = [None] * len(self.legs)
            state["private_geometry"] = {
                "waypoint_coordinates": [list(point) for point in self.waypoint_coordinates],
                "leg_polylines": polylines,
            }
            if len(json.dumps(state)) > 60_000:
                state["private_geometry"]["leg_polylines"] = [None] * len(self.legs)
        return state

    @classmethod
    def from_state(
        cls, value: Any, expected_waypoints: Sequence["RouteWaypoint"]
    ) -> "RouteTrafficEvidence":
        """Restore only when current ordered IDs and coordinates match the saved fingerprint."""
        if not isinstance(value, Mapping) or value.get("schema") != "route-traffic-evidence-v1":
            raise ValueError("unsupported route traffic state")
        allowed_fields = {
            "schema", "journey_id", "target_id", "route_id", "origin_kind",
            "observed_gps_at", "requested_at", "fetched_at",
            "departure_hypothesis_at", "provider_departure_at",
            "provider_departure_explicit", "waypoint_ids",
            "waypoint_fingerprint", "legs", "duration_seconds", "distance_meters",
        }
        if set(value) - {"geofence_mapping", "static_duration_seconds", "private_geometry"} != allowed_fields:
            raise ValueError("saved route state has missing or unsupported fields")
        points = tuple(expected_waypoints)
        if not 2 <= len(points) <= MAX_INTERMEDIATES + 2 or any(not isinstance(p, RouteWaypoint) for p in points):
            raise ValueError("expected_waypoints must contain 2 to 27 RouteWaypoint values")
        if any(point.kind != "fixed_stop" for point in points[1:]):
            raise ValueError("only the route origin may be a current_fix")
        expected_ids = tuple(point.waypoint_id for point in points)
        if tuple(value.get("waypoint_ids", ())) != expected_ids:
            raise ValueError("saved waypoint IDs do not match the expected ordered route")
        fingerprint = value.get("waypoint_fingerprint")
        if not isinstance(fingerprint, str) or len(fingerprint) != 64 or not hmac.compare_digest(
            fingerprint, _waypoint_fingerprint(points)
        ):
            raise ValueError("saved waypoint geometry does not match the expected route")
        private = value.get("private_geometry")
        polylines = [None] * (len(points) - 1)
        if private is not None:
            if (not isinstance(private, Mapping)
                    or set(private) != {"waypoint_coordinates", "leg_polylines"}
                    or not isinstance(private["waypoint_coordinates"], list)
                    or len(private["waypoint_coordinates"]) != len(points)
                    or not isinstance(private["leg_polylines"], list)
                    or len(private["leg_polylines"]) != len(points) - 1):
                raise ValueError("saved private route geometry is malformed")
            coordinates = []
            for point in private["waypoint_coordinates"]:
                if not isinstance(point, (list, tuple)) or len(point) != 2:
                    raise ValueError("saved private waypoint is malformed")
                coordinates.append((_coordinate(point[0], "latitude", -90, 90),
                                    _coordinate(point[1], "longitude", -180, 180)))
            if tuple(coordinates) != tuple((point.latitude, point.longitude) for point in points):
                raise ValueError("saved private geometry differs from the scoped route")
            polylines = private["leg_polylines"]
        raw_legs = value.get("legs")
        if not isinstance(raw_legs, list) or len(raw_legs) != len(points) - 1:
            raise ValueError("saved leg count does not match expected waypoints")
        legs = []
        for index, leg in enumerate(raw_legs):
            if not isinstance(leg, Mapping) or set(leg) - {"static_duration_seconds"} != {
                "leg_id", "origin_waypoint_id", "destination_waypoint_id",
                "duration_seconds", "distance_meters",
            }:
                raise ValueError("saved leg is malformed")
            legs.append(RouteLegEvidence(
                leg_id=leg.get("leg_id"),
                origin_waypoint_id=leg.get("origin_waypoint_id"),
                destination_waypoint_id=leg.get("destination_waypoint_id"),
                duration_seconds=leg.get("duration_seconds"),
                distance_meters=leg.get("distance_meters"),
                encoded_polyline=polylines[index],
                static_duration_seconds=leg.get("static_duration_seconds"),
            ))
        observed_raw = value.get("observed_gps_at")
        for required in ("journey_id", "target_id", "route_id", "origin_kind",
                         "requested_at", "fetched_at", "departure_hypothesis_at",
                         "provider_departure_at", "provider_departure_explicit",
                         "duration_seconds", "distance_meters"):
            if required not in value:
                raise ValueError(f"saved route state is missing {required}")
        return cls(
            journey_id=value["journey_id"],
            target_id=value["target_id"],
            route_id=value["route_id"],
            origin_kind=value["origin_kind"],
            observed_gps_at=_parse_time(observed_raw, "observed_gps_at") if observed_raw is not None else None,
            requested_at=_parse_time(value["requested_at"], "requested_at"),
            fetched_at=_parse_time(value["fetched_at"], "fetched_at"),
            departure_hypothesis_at=_parse_time(value["departure_hypothesis_at"], "departure_hypothesis_at"),
            provider_departure_at=_parse_time(value["provider_departure_at"], "provider_departure_at"),
            provider_departure_explicit=value["provider_departure_explicit"],
            waypoint_ids=expected_ids,
            waypoint_coordinates=tuple((p.latitude, p.longitude) for p in points),
            legs=tuple(legs),
            duration_seconds=value["duration_seconds"],
            distance_meters=value["distance_meters"],
            encoded_polyline=None,
            static_duration_seconds=value.get("static_duration_seconds"),
            geofence_mapping=(RouteGeofenceMapping.from_state(value["geofence_mapping"])
                              if "geofence_mapping" in value else None),
        )

    def __post_init__(self) -> None:
        for name in ("journey_id", "target_id", "route_id"):
            object.__setattr__(self, name, _id(getattr(self, name), name))
        if self.origin_kind not in {"fixed_stop", "current_fix"}:
            raise ValueError("origin_kind must be fixed_stop or current_fix")
        for name in ("requested_at", "fetched_at", "departure_hypothesis_at"):
            object.__setattr__(self, name, _time(getattr(self, name), name))
        object.__setattr__(self, "provider_departure_at", _time(self.provider_departure_at, "provider_departure_at"))
        if not isinstance(self.provider_departure_explicit, bool):
            raise ValueError("provider_departure_explicit must be boolean")
        if self.observed_gps_at is not None:
            object.__setattr__(self, "observed_gps_at", _time(self.observed_gps_at, "observed_gps_at"))
        if self.origin_kind == "current_fix" and self.observed_gps_at is None:
            raise ValueError("current-fix evidence requires observed_gps_at")
        if self.origin_kind == "fixed_stop" and self.observed_gps_at is not None:
            raise ValueError("fixed-stop evidence cannot claim an observed GPS clock")
        if self.fetched_at < self.requested_at:
            raise ValueError("fetched_at must not precede requested_at")
        ids = tuple(_id(x, "waypoint_id") for x in self.waypoint_ids)
        coords = tuple((_coordinate(p[0], "latitude", -90, 90),
                        _coordinate(p[1], "longitude", -180, 180))
                       for p in self.waypoint_coordinates)
        legs = tuple(self.legs)
        if not 2 <= len(ids) <= MAX_INTERMEDIATES + 2 or len(set(ids)) != len(ids):
            raise ValueError("waypoints must be unique and contain 2 to 27 entries")
        if len(coords) != len(ids) or len(legs) != len(ids) - 1:
            raise ValueError("waypoint coordinates and ordered legs must be complete")
        expected = tuple((ids[i], ids[i + 1]) for i in range(len(ids) - 1))
        if tuple((leg.origin_waypoint_id, leg.destination_waypoint_id) for leg in legs) != expected:
            raise ValueError("legs must match every adjacent ordered waypoint pair")
        if tuple(leg.leg_id for leg in legs) != tuple(f"{a}->{b}" for a, b in expected):
            raise ValueError("leg IDs must identify adjacent ordered waypoint pairs")
        object.__setattr__(self, "waypoint_ids", ids)
        object.__setattr__(self, "waypoint_coordinates", coords)
        object.__setattr__(self, "legs", legs)
        object.__setattr__(self, "duration_seconds", _number(self.duration_seconds, "duration_seconds", 86_400))
        object.__setattr__(self, "distance_meters", _number(self.distance_meters, "distance_meters", 1_609_344))
        if self.static_duration_seconds is not None:
            object.__setattr__(self, "static_duration_seconds", _number(self.static_duration_seconds, "static_duration_seconds", 86_400))
        if self.encoded_polyline is not None:
            object.__setattr__(self, "encoded_polyline", _polyline({"encodedPolyline": self.encoded_polyline}, "encoded_polyline"))
        if self.geofence_mapping is not None:
            if (not isinstance(self.geofence_mapping, RouteGeofenceMapping)
                    or self.geofence_mapping.leg_index >= len(legs)):
                raise ValueError("geofence mapping does not match the ordered route")
        else:
            object.__setattr__(self, "geofence_mapping", derive_geofence_mapping(self))


def compute_route_traffic(
    *, api_key: str, waypoints: Sequence[RouteWaypoint], journey_id: str, target_id: str,
    route_id: str, requested_at: dt.datetime, departure_hypothesis_at: dt.datetime,
    observed_gps_at: Optional[dt.datetime] = None,
    request_json: Optional[Callable[..., Any]] = None,
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc),
    timeout: float = 8.0,
) -> RouteTrafficEvidence:
    """Request one complete ordered route; invalid input never reaches the provider."""
    if not isinstance(api_key, str) or not api_key:
        raise ValueError("api_key must be non-empty")
    points = tuple(waypoints)
    if not 2 <= len(points) <= MAX_INTERMEDIATES + 2:
        raise ValueError("route must have at most 25 intermediates")
    if any(not isinstance(point, RouteWaypoint) for point in points):
        raise ValueError("waypoints must be RouteWaypoint values")
    if any(point.kind != "fixed_stop" for point in points[1:]):
        raise ValueError("only the route origin may be a current_fix")
    ids = tuple(point.waypoint_id for point in points)
    if len(set(ids)) != len(ids):
        raise ValueError("waypoint IDs must be unique")
    requested = _time(requested_at, "requested_at")
    departure = _time(departure_hypothesis_at, "departure_hypothesis_at")
    observed = _time(observed_gps_at, "observed_gps_at") if observed_gps_at is not None else None
    origin_kind = points[0].kind
    if origin_kind == "current_fix" and observed is None:
        raise ValueError("current-fix origin requires observed_gps_at")
    if origin_kind == "fixed_stop" and observed is not None:
        raise ValueError("observed_gps_at is only valid for current-fix origins")
    body: dict[str, Any] = {
        "origin": {"location": {"latLng": {"latitude": points[0].latitude, "longitude": points[0].longitude}}},
        "destination": {"location": {"latLng": {"latitude": points[-1].latitude, "longitude": points[-1].longitude}}},
        "intermediates": [
            {"location": {"latLng": {"latitude": point.latitude, "longitude": point.longitude}}}
            for point in points[1:-1]
        ],
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE",
        "computeAlternativeRoutes": False,
        "optimizeWaypointOrder": False,
        "languageCode": "en-US",
        "units": "METRIC",
    }
    request_basis = _time(clock(), "clock")
    provider_departure_explicit = departure > request_basis
    provider_departure = departure if provider_departure_explicit else request_basis
    if provider_departure_explicit:
        body["departureTime"] = departure.isoformat(timespec="microseconds").replace("+00:00", "Z")
    requester = request_json or http_json
    raw = requester(
        ROUTES_URL, method="POST",
        headers={"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": FIELD_MASK},
        body=body, timeout=timeout,
    )
    fetched = _time(clock(), "clock")
    routes = raw.get("routes") if isinstance(raw, Mapping) else None
    if not isinstance(routes, list) or len(routes) != 1 or not isinstance(routes[0], Mapping):
        raise ValueError("provider response must contain exactly one route")
    route = routes[0]
    fallback = raw.get("fallbackInfo") if isinstance(raw, Mapping) else None
    if fallback is not None:
        if not isinstance(fallback, Mapping):
            raise ValueError("provider fallback information is malformed")
        reason = fallback.get("reason", fallback.get("fallbackReason", ""))
        mode = fallback.get("routingMode", fallback.get("fallbackRoutingMode", ""))
        if reason not in (None, "", "FALLBACK_REASON_UNSPECIFIED") or mode not in (None, "", "TRAFFIC_AWARE"):
            raise ValueError("provider downgraded traffic-aware routing")
    raw_legs = route.get("legs")
    if not isinstance(raw_legs, list) or len(raw_legs) != len(points) - 1:
        raise ValueError("provider leg count does not match ordered waypoints")
    legs = []
    for i, raw_leg in enumerate(raw_legs):
        if not isinstance(raw_leg, Mapping):
            raise ValueError("provider leg is malformed")
        legs.append(RouteLegEvidence(
            f"{ids[i]}->{ids[i + 1]}", ids[i], ids[i + 1],
            _duration(raw_leg.get("duration"), f"legs[{i}].duration"),
            _number(raw_leg.get("distanceMeters"), f"legs[{i}].distanceMeters", 1_609_344),
            _polyline(raw_leg.get("polyline"), f"legs[{i}].polyline"),
            _duration(raw_leg["staticDuration"], f"legs[{i}].staticDuration") if "staticDuration" in raw_leg else None,
        ))
    return RouteTrafficEvidence(
        journey_id=journey_id, target_id=target_id, route_id=route_id,
        origin_kind=origin_kind, observed_gps_at=observed,
        requested_at=requested, fetched_at=fetched, departure_hypothesis_at=departure,
        provider_departure_at=provider_departure,
        provider_departure_explicit=provider_departure_explicit,
        waypoint_ids=ids,
        waypoint_coordinates=tuple((point.latitude, point.longitude) for point in points),
        legs=tuple(legs),
        duration_seconds=_duration(route.get("duration"), "route.duration"),
        distance_meters=_number(route.get("distanceMeters"), "route.distanceMeters", 1_609_344),
        encoded_polyline=_polyline(route.get("polyline"), "route.polyline"),
        static_duration_seconds=_duration(route["staticDuration"], "route.staticDuration") if "staticDuration" in route else None,
    )
