"""Exact-scope matching of one current GPS fix to completed route journeys.

This module returns accepted historical positions and their raw remaining-time
samples.  It does not choose an ETA, apply traffic, or select a route leg.
"""

from __future__ import annotations

import datetime as dt
import math
import statistics
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence, Tuple

from stoptime.clock import parse_clock_minutes
from stoptime.telemetry import MAX_FRESH_FIX_AGE_SECONDS


EARTH_RADIUS_MILES = 3958.7613
HISTORY_HORIZON_DAYS = 90
CURRENT_FIX_MAX_AGE_SECONDS = float(MAX_FRESH_FIX_AGE_SECONDS)
HISTORY_MATCH_MAX_CLOCK_DIFFERENCE_MINUTES = 120.0
HISTORY_MATCH_MAX_DISTANCE_MILES = 0.5
MIN_MATCHED_JOURNEYS = 1


def _get(value: Any, name: str, default: Any = None) -> Any:
    return getattr(value, name, default)


def _number(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _identity(value: Any) -> str:
    return "".join(character for character in str(value or "").casefold() if character.isalnum())


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().casefold() in {"1", "true", "yes"}


def _coordinate(value: Any, *, latitude: bool) -> Optional[float]:
    result = _number(value)
    limit = 90.0 if latitude else 180.0
    return result if result is not None and -limit <= result <= limit else None


def _timestamp(value: Any) -> Optional[dt.datetime]:
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def _target_identity(sample: Mapping[str, Any]) -> str:
    latitude = _coordinate(sample.get("targetLatitude"), latitude=True)
    longitude = _coordinate(sample.get("targetLongitude"), latitude=False)
    if latitude is not None and longitude is not None:
        return f"geo:{latitude:.4f},{longitude:.4f}"
    value = sample.get("targetStopTime")
    minutes = parse_clock_minutes(value)
    return f"time:{minutes}" if minutes is not None else ""


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(a))


def _minutes_of_day(value: dt.datetime) -> float:
    return value.hour * 60 + value.minute + value.second / 60.0


def _clock_difference_minutes(left: dt.datetime, right: dt.datetime, timezone: dt.tzinfo) -> float:
    left_minute = _minutes_of_day(left.astimezone(timezone))
    right_minute = _minutes_of_day(right.astimezone(timezone))
    difference = abs(left_minute - right_minute)
    return min(difference, 1440.0 - difference)


def _signed_clock_difference_seconds(
    left: dt.datetime, right: dt.datetime, timezone: dt.tzinfo
) -> float:
    left_minute = _minutes_of_day(left.astimezone(timezone))
    right_minute = _minutes_of_day(right.astimezone(timezone))
    return ((_signed_clock_difference_minutes(left_minute, right_minute)) * 60.0)


def _signed_clock_difference_minutes(left: float, right: float) -> float:
    return (left - right + 720.0) % 1440.0 - 720.0


def _downsample_path(points: list[tuple[float, float]], limit: int = 20) -> list[tuple[float, float]]:
    if len(points) <= limit:
        return points
    indexes = {round(index * (len(points) - 1) / (limit - 1)) for index in range(limit)}
    return [points[index] for index in sorted(indexes)]


def _path_separation_miles(
    left: list[tuple[float, float]], right: list[tuple[float, float]]
) -> float:
    if not left or not right:
        return 0.0

    def directed(source: list[tuple[float, float]], target: list[tuple[float, float]]) -> float:
        return max(
            min(_haversine_miles(a[0], a[1], b[0], b[1]) for b in target)
            for a in source
        )

    return max(directed(left, right), directed(right, left))


@dataclass(frozen=True)
class MatchedPosition:
    """One accepted position in one completed journey.

    ``index`` indexes the journey sequence supplied to
    :func:`match_current_route`; downstream route selection can start from this
    exact accepted position without performing a second nearest-point search.
    """

    session_id: Tuple[str, ...]
    point: Any = field(repr=False, compare=False)
    index: int
    points: Tuple[Any, ...] = field(repr=False, compare=False)
    route_distance_miles: float
    remaining_seconds: float
    score: float
    evidence_weight: float = 1.0


@dataclass(frozen=True)
class CurrentRouteMatch:
    """Raw current-fix history evidence for one exact route scope."""

    reason: str
    observed_at: Optional[dt.datetime] = None
    source_fix_at: Optional[dt.datetime] = None
    history_cutoff_date: Optional[str] = None
    scope: Tuple[str, str, str, str] = ("", "", "", "")
    route_journey_count: int = 0
    route_distance_miles: Optional[float] = None
    positions: Tuple[MatchedPosition, ...] = ()
    remaining_seconds: Tuple[float, ...] = ()
    route_progress_delay_seconds: Tuple[float, ...] = ()
    route_variant_state: str = "unknown"

    @property
    def usable(self) -> bool:
        return (
            self.reason == "matched"
            and self.route_variant_state in {"consistent", "mixed"}
            and len(self.positions) >= MIN_MATCHED_JOURNEYS
            and self.observed_at is not None
            and self.source_fix_at is not None
            and self.observed_at.tzinfo is not None
            and self.source_fix_at.tzinfo is not None
            and len(self.remaining_seconds) == len(self.positions)
            and all(math.isfinite(value) and value >= 0 for value in self.remaining_seconds)
        )

    @property
    def route_progress_delay_median_seconds(self) -> Optional[float]:
        return (
            statistics.median(self.route_progress_delay_seconds)
            if self.route_progress_delay_seconds
            else None
        )


def _failed(
    reason: str,
    *,
    observed_at: Optional[dt.datetime] = None,
    source_fix_at: Optional[dt.datetime] = None,
    cutoff: Optional[str] = None,
    scope: Tuple[str, str, str, str] = ("", "", "", ""),
    state: str = "unknown",
    route_journey_count: int = 0,
    route_distance_miles: Optional[float] = None,
) -> CurrentRouteMatch:
    return CurrentRouteMatch(
        reason=reason,
        observed_at=observed_at,
        source_fix_at=source_fix_at,
        history_cutoff_date=cutoff,
        scope=scope,
        route_journey_count=route_journey_count,
        route_distance_miles=route_distance_miles,
        route_variant_state=state,
    )


def _fresh_fix(sample: Mapping[str, Any], *, allow_aged: bool = False) -> tuple[Optional[dt.datetime], Optional[str]]:
    observed_at = _timestamp(sample.get("observedAt"))
    if observed_at is None:
        return None, "invalid_timestamp"
    raw_fix = sample.get("gpsLastUpdate")
    if raw_fix in (None, ""):
        return None, "current_fix_missing"
    source_fix_at = _timestamp(raw_fix)
    if source_fix_at is None:
        return None, "invalid_timestamp"
    raw_age = str(sample.get("gpsAgeSeconds") or "").strip()
    age = _number(raw_age) if raw_age else None
    if raw_age and age is None:
        return None, "invalid_fix_age"
    if age is not None and (age < 0 or not allow_aged and age > CURRENT_FIX_MAX_AGE_SECONDS):
        return None, "stale_fix"
    measured_age = (observed_at - source_fix_at).total_seconds()
    if measured_age < -30 or (not allow_aged and measured_age > CURRENT_FIX_MAX_AGE_SECONDS):
        return None, "stale_fix"
    if allow_aged and source_fix_at.date() != observed_at.date():
        return None, "different_service_day_fix"
    telemetry_state = str(sample.get("telemetryState") or "").strip().casefold()
    allowed = {"fresh", "current", "stale", "unknown", "no_current_fix"} if allow_aged else {"fresh", "current"}
    if telemetry_state and telemetry_state not in allowed:
        return None, "telemetry_not_current"
    return source_fix_at, None


def _sample_scope(
    sample: Mapping[str, Any],
) -> tuple[Optional[Tuple[str, str, str, str]], Optional[str]]:
    route_code = str(sample.get("route_label") or "").strip()
    trip_type = _identity(sample.get("tripType"))
    run_code = str(sample.get("run_label") or "").strip()
    derived_target = _target_identity(sample)
    supplied_target = str(sample.get("_targetIdentity") or "").strip()
    if supplied_target and derived_target and supplied_target != derived_target:
        return None, "target_identity_mismatch"
    target_identity = supplied_target or derived_target
    if not target_identity:
        return None, "target_identity_missing"
    if not route_code or not trip_type or not run_code:
        return None, "route_scope_missing"
    return (route_code, trip_type, run_code, target_identity), None


def _previous_fix(
    sample: Optional[Mapping[str, Any]],
    current_observed_at: dt.datetime,
    scope: Tuple[str, str, str, str],
) -> Optional[tuple[dt.datetime, dt.datetime, float, float]]:
    if sample is None:
        return None
    previous_observed = _timestamp(sample.get("observedAt"))
    previous_fix = _timestamp(sample.get("gpsLastUpdate"))
    _, freshness_error = _fresh_fix(sample)
    previous_scope, _ = _sample_scope(sample)
    latitude = _coordinate(sample.get("busLatitude"), latitude=True)
    longitude = _coordinate(sample.get("busLongitude"), latitude=False)
    if (
        previous_observed is None
        or previous_fix is None
        or freshness_error is not None
        or str(sample.get("identityEvidenceState") or "").strip().casefold() != "matched"
        or any(
            _truthy(sample.get(key))
            for key in ("invalidTelemetry", "arrivalConfirmed", "assignmentChanged", "targetChanged", "quarantined")
        )
        or previous_scope != scope
        or latitude is None
        or longitude is None
        or not 0 <= (current_observed_at - previous_observed).total_seconds() <= 300
        or not -30 <= (previous_observed - previous_fix).total_seconds() <= CURRENT_FIX_MAX_AGE_SECONDS
    ):
        return None
    telemetry = str(sample.get("telemetryState") or "").strip().casefold()
    if telemetry and telemetry not in {"fresh", "current"}:
        return None
    return previous_observed, previous_fix, latitude, longitude


def _path_variant_ambiguous(
    positions: Sequence[MatchedPosition],
) -> bool:
    if len(positions) < 4:
        return False
    lower = _quantile([position.remaining_seconds / 60.0 for position in positions], 0.2)
    upper = _quantile([position.remaining_seconds / 60.0 for position in positions], 0.8)
    if upper - lower <= 8.0:
        return False
    paths: list[list[tuple[float, float]]] = []
    for position in positions:
        ordered = sorted(
            enumerate(position.points),
            key=lambda pair: (_timestamp(_get(pair[1], "fix_at")) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
                              _timestamp(_get(pair[1], "observed_at")) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)),
        )
        path = []
        for _, point in ordered:
            fix = _timestamp(_get(point, "fix_at"))
            latitude = _coordinate(_get(point, "latitude"), latitude=True)
            longitude = _coordinate(_get(point, "longitude"), latitude=False)
            if fix is not None and fix >= _timestamp(_get(position.point, "fix_at")) and latitude is not None and longitude is not None:
                path.append((latitude, longitude))
        paths.append(_downsample_path(path))
    for index, left in enumerate(positions):
        for other_index in range(index + 1, len(positions)):
            right = positions[other_index]
            if abs(left.remaining_seconds - right.remaining_seconds) <= 8.0 * 60:
                continue
            if _path_separation_miles(paths[index], paths[other_index]) > 0.5:
                return True
    return False


def _quantile(values: Sequence[float], fraction: float) -> float:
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


def weighted_quantile(values: Sequence[float], weights: Sequence[float], fraction: float) -> float:
    """Interpolate a weighted empirical distribution, retaining every sample.

    Equal weights reproduce the ordinary interpolated quantile. Weight affects
    influence, never whether an otherwise comparable completed day exists.
    """
    pairs = sorted((float(value), max(1e-12, float(weight))) for value, weight in zip(values, weights))
    if not pairs:
        raise ValueError("weighted quantile requires samples")
    if len(pairs) == 1:
        return pairs[0][0]
    if all(math.isclose(weight, pairs[0][1]) for _, weight in pairs):
        return _quantile([value for value, _ in pairs], fraction)
    total = math.fsum(weight for _, weight in pairs)
    centers = []
    cumulative = 0.0
    for _, weight in pairs:
        centers.append(cumulative + weight / 2)
        cumulative += weight
    target = fraction * total
    if target <= centers[0]:
        return pairs[0][0]
    for index in range(1, len(pairs)):
        if target <= centers[index]:
            share = (target - centers[index - 1]) / (centers[index] - centers[index - 1])
            return pairs[index - 1][0] + share * (pairs[index][0] - pairs[index - 1][0])
    return pairs[-1][0]


def afternoon_progress_bucket(
    sample: Mapping[str, Any], match: Optional[CurrentRouteMatch],
) -> Optional[int]:
    """Quantize an accepted observed position along school-to-target history.

    The five buckets describe path-distance fifths, never elapsed or remaining
    time. Their centers are schematic interior positions; lifecycle evidence
    alone places the bus at the school or target endpoint.
    """
    scope, error = _sample_scope(sample)
    fix, freshness_error = _fresh_fix(sample)
    if (error or freshness_error or scope[1] != "fromschool"
            or match is None or not match.usable or match.scope != scope
            or match.source_fix_at != fix
            or match.observed_at != _timestamp(sample.get("observedAt"))
            or str(sample.get("telemetryState") or "").casefold() != "fresh"
            or str(sample.get("identityEvidenceState") or "").casefold() != "matched"
            or any(_truthy(sample.get(key)) for key in (
                "invalidTelemetry", "arrivalConfirmed", "assignmentChanged", "targetChanged", "quarantined"))):
        return None
    origin = (_coordinate(sample.get("originLatitude"), latitude=True),
              _coordinate(sample.get("originLongitude"), latitude=False))
    target = (_coordinate(sample.get("targetLatitude"), latitude=True),
              _coordinate(sample.get("targetLongitude"), latitude=False))
    if None in (*origin, *target):
        return None
    fractions, weights = [], []
    for position in match.positions:
        if (position.session_id[1:5] != scope or not 0 <= position.index < len(position.points)
                or _get(position.points[position.index], "fix_at") != _get(position.point, "fix_at")):
            continue
        distinct = {}
        for point in position.points:
            stamp = _timestamp(_get(point, "fix_at"))
            lat = _coordinate(_get(point, "latitude"), latitude=True)
            lon = _coordinate(_get(point, "longitude"), latitude=False)
            if (stamp is not None and lat is not None and lon is not None
                    and _get(point, "route_code") == scope[0]
                    and _identity(_get(point, "trip_type")) == scope[1]
                    and _get(point, "target_identity") == scope[3]):
                distinct.setdefault(stamp, (lat, lon))
        ordered = sorted(distinct)
        matched_at = _timestamp(_get(position.point, "fix_at"))
        if matched_at not in distinct or len(ordered) < 2:
            continue
        points = [distinct[stamp] for stamp in ordered]
        index = ordered.index(matched_at)
        # Histories can begin before reaching school or after leaving it. Only
        # a witnessed school visit can anchor the complete displayed segment.
        start = next((i for i in range(index + 1)
                      if _haversine_miles(*origin, *points[i]) <= .10), None)
        if start is None or _haversine_miles(*target, *points[-1]) > .20:
            continue
        while start + 1 < len(points) and _haversine_miles(*origin, *points[start + 1]) <= .10:
            start += 1
        if index <= start:
            continue
        lengths = [_haversine_miles(*left, *right)
                   for left, right in zip(points[start:], points[start + 1:])]
        total = math.fsum(lengths)
        if total <= 0:
            continue
        fractions.append(math.fsum(lengths[:index - start]) / total)
        weights.append(position.evidence_weight)
    if not fractions:
        return None
    fraction = weighted_quantile(fractions, weights, .5)
    return min(4, max(0, int(fraction * 5)))


def _is_exact_prior_fix(
    point: Any,
    *,
    cutoff_date: dt.date,
    local_timezone: dt.tzinfo,
    route_code: str,
    trip_type: str,
    target_identity: str,
) -> bool:
    observed = _timestamp(_get(point, "observed_at"))
    if (
        observed is None
        or _timestamp(_get(point, "fix_at")) is None
        or not 0 < (cutoff_date - observed.astimezone(local_timezone).date()).days
        or str(_get(point, "target_identity", "") or "").strip() != target_identity
        or str(_get(point, "route_code", "") or "").strip() != route_code
        or _identity(_get(point, "trip_type", "")) != trip_type
    ):
        return False
    return (
        _coordinate(_get(point, "latitude"), latitude=True) is not None
        and _coordinate(_get(point, "longitude"), latitude=False) is not None
    )


def match_current_route(
    sample: Mapping[str, Any],
    completed_journeys: Mapping[Tuple[str, ...], Sequence[Any]],
    *,
    previous_sample: Optional[Mapping[str, Any]] = None,
    local_timezone: dt.tzinfo = dt.timezone.utc,
    max_route_distance_miles: float = HISTORY_MATCH_MAX_DISTANCE_MILES,
    max_clock_difference_minutes: float = HISTORY_MATCH_MAX_CLOCK_DIFFERENCE_MINUTES,
    min_journeys: int = MIN_MATCHED_JOURNEYS,
) -> CurrentRouteMatch:
    """Match the actual latest GPS fix to exact-scope completed prior journeys.

    Each accepted sample represents one journey and one route position.  The
    function returns those source points unchanged so downstream route and ETA
    stages can consume the identical accepted cohort.
    """

    observed_at = _timestamp(sample.get("observedAt"))
    source_fix_at, freshness_error = _fresh_fix(sample, allow_aged=True)
    if freshness_error:
        return _failed(
            freshness_error,
            observed_at=observed_at,
            source_fix_at=_timestamp(sample.get("gpsLastUpdate")),
        )
    assert observed_at is not None and source_fix_at is not None

    lifecycle_invalid = any(
        _truthy(sample.get(key))
        for key in ("invalidTelemetry", "arrivalConfirmed", "assignmentChanged", "targetChanged", "quarantined")
    )
    if lifecycle_invalid:
        return _failed(
            "prediction_quarantined",
            observed_at=observed_at,
            source_fix_at=source_fix_at,
        )
    if str(sample.get("identityEvidenceState") or "").strip().casefold() != "matched":
        return _failed(
            "identity_untrusted",
            observed_at=observed_at,
            source_fix_at=source_fix_at,
        )
    blocked = str(sample.get("predictionState") or "").strip().casefold()
    soft_block = str(sample.get("predictionBlockedReason") or "").casefold() in {"gps_stale", "gps_not_fresh", "no_current_fix", "awaiting_route_credible_fixes", "insufficient_route_baseline"}
    if blocked == "quarantined" or blocked == "blocked" and not soft_block:
        return _failed(
            "prediction_quarantined",
            observed_at=observed_at,
            source_fix_at=source_fix_at,
        )

    scope, scope_error = _sample_scope(sample)
    if scope_error:
        return _failed(
            scope_error,
            observed_at=observed_at,
            source_fix_at=source_fix_at,
        )
    assert scope is not None
    route_code, trip_type, run_code, target_identity = scope
    cutoff_date = observed_at.astimezone(local_timezone).date()
    cutoff_text = cutoff_date.isoformat()
    current_variant_state = _identity(sample.get("routeVariantState"))
    if current_variant_state in {"ambiguous", "unresolved"}:
        declared_ambiguous = True
    else:
        declared_ambiguous = False

    prior_journeys: dict[Tuple[str, ...], Sequence[Any]] = {}
    for session_id, points in completed_journeys.items():
        session = tuple(str(part) for part in session_id)
        if len(session) < 5 or session[1:5] != (route_code, trip_type, run_code, target_identity):
            continue
        try:
            service_date = dt.date.fromisoformat(session[0])
        except ValueError:
            continue
        age_days = (cutoff_date - service_date).days
        if age_days <= 0:
            continue
        exact_points = [
            point
            for point in points
            if _is_exact_prior_fix(
                point,
                cutoff_date=cutoff_date,
                local_timezone=local_timezone,
                route_code=route_code,
                trip_type=trip_type,
                target_identity=target_identity,
            )
        ]
        if exact_points:
            # Retain the original sequence and indices for downstream route
            # selection while counting only journeys with exact-scope fixes.
            prior_journeys[session] = points

    route_distance_miles: Optional[float] = None
    latitude = _coordinate(sample.get("busLatitude"), latitude=True)
    longitude = _coordinate(sample.get("busLongitude"), latitude=False)
    if latitude is not None and longitude is not None:
        exact_distances = []
        for points in prior_journeys.values():
            for point in points:
                if not _is_exact_prior_fix(
                    point,
                    cutoff_date=cutoff_date,
                    local_timezone=local_timezone,
                    route_code=route_code,
                    trip_type=trip_type,
                    target_identity=target_identity,
                ):
                    continue
                point_latitude = _coordinate(_get(point, "latitude"), latitude=True)
                point_longitude = _coordinate(_get(point, "longitude"), latitude=False)
                if point_latitude is not None and point_longitude is not None:
                    exact_distances.append(
                        _haversine_miles(latitude, longitude, point_latitude, point_longitude)
                    )
        route_distance_miles = min(exact_distances) if exact_distances else None
    route_journey_count = len(prior_journeys)
    if latitude is None or longitude is None:
        return _failed(
            "current_coordinates_missing",
            observed_at=observed_at,
            source_fix_at=source_fix_at,
            cutoff=cutoff_text,
            scope=scope,
            route_journey_count=route_journey_count,
            route_distance_miles=route_distance_miles,
        )

    previous = _previous_fix(previous_sample, observed_at, scope)
    candidates: dict[Tuple[str, ...], list[tuple[float, float, int, Any]]] = {}
    for session_id, points in prior_journeys.items():
        seen_fixes: set[dt.datetime] = set()
        for point_index, point in enumerate(points):
            if not _is_exact_prior_fix(
                point,
                cutoff_date=cutoff_date,
                local_timezone=local_timezone,
                route_code=route_code,
                trip_type=trip_type,
                target_identity=target_identity,
            ):
                continue
            point_fix = _timestamp(_get(point, "fix_at"))
            point_observed = _timestamp(_get(point, "observed_at"))
            point_latitude = _coordinate(_get(point, "latitude"), latitude=True)
            point_longitude = _coordinate(_get(point, "longitude"), latitude=False)
            remaining_minutes = _number(_get(point, "remaining_minutes"))
            if (
                point_fix is None
                or point_observed is None
                or point_latitude is None
                or point_longitude is None
                or remaining_minutes is None
                or not 0 <= remaining_minutes <= 180
                or point_fix in seen_fixes
            ):
                continue
            seen_fixes.add(point_fix)
            clock_difference = _clock_difference_minutes(
                source_fix_at, point_fix, local_timezone
            )
            if clock_difference > max_clock_difference_minutes:
                continue
            distance = _haversine_miles(latitude, longitude, point_latitude, point_longitude)
            if distance > max_route_distance_miles:
                continue
            score = distance + clock_difference / 6000.0
            candidates.setdefault(session_id, []).append((score, distance, point_index, point))

    accepted: list[MatchedPosition] = []
    for session_id, session_candidates in candidates.items():
        minimum_distance = min(entry[1] for entry in session_candidates)
        near_position = [entry for entry in session_candidates if entry[1] <= minimum_distance + 0.05]
        if previous is None:
            remaining = [_number(_get(entry[3], "remaining_minutes")) or 0.0 for entry in near_position]
            if max(remaining) - min(remaining) > 3.0:
                continue
            score, distance, point_index, point = min(near_position, key=lambda entry: entry[0])
        else:
            previous_observed, _, previous_latitude, previous_longitude = previous
            prior_candidates = []
            for point_index, point in enumerate(prior_journeys[session_id]):
                if not _is_exact_prior_fix(
                    point,
                    cutoff_date=cutoff_date,
                    local_timezone=local_timezone,
                    route_code=route_code,
                    trip_type=trip_type,
                    target_identity=target_identity,
                ):
                    continue
                point_fix = _timestamp(_get(point, "fix_at"))
                point_observed = _timestamp(_get(point, "observed_at"))
                point_latitude = _coordinate(_get(point, "latitude"), latitude=True)
                point_longitude = _coordinate(_get(point, "longitude"), latitude=False)
                if None in (point_fix, point_observed, point_latitude, point_longitude):
                    continue
                distance = _haversine_miles(
                    previous_latitude, previous_longitude, point_latitude, point_longitude
                )
                if distance > max_route_distance_miles:
                    continue
                clock_difference = _clock_difference_minutes(
                    previous_observed, point_observed, local_timezone
                )
                if clock_difference <= max_clock_difference_minutes:
                    prior_candidates.append((distance + clock_difference / 6000.0, point_fix))
            progress_pairs = []
            for current_score, current_distance, point_index, point in session_candidates:
                point_fix = _timestamp(_get(point, "fix_at"))
                for prior_score, prior_fix in prior_candidates:
                    if prior_fix <= point_fix:
                        progress_pairs.append(
                            (current_score + prior_score, current_distance, point_index, point)
                        )
            if not progress_pairs:
                continue
            # Ordering alone cannot resolve a repeated position (including a
            # stationary previous fix). Keep the same ambiguity tolerance as
            # the single-fix branch after excluding impossible prior pairs.
            nearest = min(entry[1] for entry in progress_pairs)
            near_pairs = [entry for entry in progress_pairs if entry[1] <= nearest + 0.05]
            remaining = [_number(_get(entry[3], "remaining_minutes")) or 0.0 for entry in near_pairs]
            if max(remaining) - min(remaining) > 3.0:
                continue
            score, distance, point_index, point = min(progress_pairs, key=lambda entry: entry[0])

        remaining_minutes = _number(_get(point, "remaining_minutes"))
        if remaining_minutes is None:
            continue
        accepted.append(
            MatchedPosition(
                session_id=session_id,
                point=point,
                index=point_index,
                points=tuple(prior_journeys[session_id]),
                route_distance_miles=distance,
                remaining_seconds=remaining_minutes * 60.0,
                score=score,
                evidence_weight=(2.0 ** (-(cutoff_date - dt.date.fromisoformat(session_id[0])).days / 28.0)
                                 / (1.0 + (distance / 0.12) ** 2)),
            )
        )

    accepted.sort(key=lambda position: position.session_id)
    variant_ambiguous = declared_ambiguous or _path_variant_ambiguous(accepted)
    state = "mixed" if variant_ambiguous else ("consistent" if accepted else "unknown")
    remaining_seconds = tuple(position.remaining_seconds for position in accepted)
    delays = tuple(
        _signed_clock_difference_seconds(
            observed_at,
            _timestamp(_get(position.point, "observed_at")) or observed_at,
            local_timezone,
        )
        for position in accepted
    )
    # Different remaining paths widen the distribution; they do not erase an
    # exact-scope bus position shared by otherwise comparable completed days.
    reason = "matched"
    min_journeys = max(MIN_MATCHED_JOURNEYS, int(min_journeys))
    if len(accepted) < min_journeys:
        reason = "history_not_comparable"
    return CurrentRouteMatch(
        reason=reason,
        observed_at=observed_at,
        source_fix_at=source_fix_at,
        history_cutoff_date=cutoff_text,
        scope=scope,
        route_journey_count=route_journey_count,
        route_distance_miles=route_distance_miles,
        positions=tuple(accepted),
        remaining_seconds=remaining_seconds,
        route_progress_delay_seconds=delays,
        route_variant_state=state,
    )


class RouteMonitor:
    """Track route anomalies from distinct fresh fixes and a raw route match."""

    def __init__(self, local_timezone: dt.tzinfo):
        self.local_timezone = local_timezone
        self._scope: Optional[Tuple[str, str, str, str]] = None
        self._last_fix_at: Optional[dt.datetime] = None
        self._route_entry_established = False
        self._condition_counts: dict[str, int] = {}
        self._clear_counts: dict[str, int] = {}
        self._active_alerts: set[str] = set()
        self._pause_id: Optional[str] = None
        self._pause_since: Optional[dt.datetime] = None
        self._pause_position: Optional[tuple[float, float]] = None

    def _reset(self, scope: Tuple[str, str, str, str]) -> None:
        self._scope = scope
        self._last_fix_at = None
        self._route_entry_established = False
        self._condition_counts.clear()
        self._clear_counts.clear()
        self._active_alerts.clear()
        self._pause_id = None
        self._pause_since = None
        self._pause_position = None

    def _advance(self, code: str, candidate: bool, *, threshold: int = 3) -> bool:
        count = self._condition_counts.get(code, 0)
        clear_count = self._clear_counts.get(code, 0)
        newly_active = False
        if candidate:
            count += 1
            clear_count = 0
            if count >= threshold and code not in self._active_alerts:
                self._active_alerts.add(code)
                newly_active = True
        else:
            count = 0
            clear_count += 1
            if clear_count >= 2:
                self._active_alerts.discard(code)
        self._condition_counts[code] = count
        self._clear_counts[code] = clear_count
        return newly_active

    def _arrival_schedule_variance(
        self,
        sample: Mapping[str, Any],
        arrival_at: Optional[dt.datetime],
        observed_at: dt.datetime,
    ) -> Optional[float]:
        if arrival_at is None:
            return None
        scheduled_minutes = parse_clock_minutes(sample.get("targetStopTime"))
        if scheduled_minutes is None:
            return None
        whole_seconds = int(round(scheduled_minutes * 60.0)) % 86400
        scheduled_clock = dt.time(
            whole_seconds // 3600,
            (whole_seconds % 3600) // 60,
            whole_seconds % 60,
        )
        observed_local = observed_at.astimezone(self.local_timezone)
        scheduled_at = dt.datetime.combine(
            observed_local.date(), scheduled_clock, tzinfo=self.local_timezone
        )
        clock_offset = (scheduled_at - observed_local).total_seconds()
        if clock_offset < -12 * 3600:
            scheduled_at += dt.timedelta(days=1)
        elif clock_offset > 12 * 3600:
            scheduled_at -= dt.timedelta(days=1)
        return (
            arrival_at.astimezone(self.local_timezone) - scheduled_at
        ).total_seconds() / 60.0

    def _at_origin_geofence(self, sample: Mapping[str, Any]) -> bool:
        if _identity(sample.get("tripType")) != "fromschool":
            return False
        if _truthy(sample.get("originGeofence")) or str(
            sample.get("routeProgressState") or ""
        ).strip().casefold() == "at_departure_anchor":
            return True
        bus_lat = _coordinate(sample.get("busLatitude"), latitude=True)
        bus_lon = _coordinate(sample.get("busLongitude"), latitude=False)
        origin_lat = _coordinate(sample.get("originLatitude"), latitude=True)
        origin_lon = _coordinate(sample.get("originLongitude"), latitude=False)
        return (
            None not in (bus_lat, bus_lon, origin_lat, origin_lon)
            and _haversine_miles(bus_lat, bus_lon, origin_lat, origin_lon) <= 0.12
        )

    def observe(
        self,
        sample: Mapping[str, Any],
        match: CurrentRouteMatch,
        *,
        arrival_at: Optional[dt.datetime] = None,
        pause_id: Optional[str] = None,
        typical_dwell_seconds: float = 0,
        departure_window_end: Any = None,
    ) -> dict[str, str]:
        """Advance anomaly hysteresis for one fresh fix.

        The selected absolute ``arrival_at`` is used only for anomaly
        comparisons; the result contains alert codes and never returns an ETA.
        """

        scope, scope_error = _sample_scope(sample)
        if scope is not None and scope != self._scope:
            self._reset(scope)

        active = ";".join(sorted(self._active_alerts))
        observed_at = _timestamp(sample.get("observedAt"))
        source_fix_at, freshness_error = _fresh_fix(sample)
        if (
            scope_error is not None
            or scope is None
            or scope != match.scope
            or observed_at is None
            or source_fix_at is None
            or freshness_error is not None
            or str(sample.get("identityEvidenceState") or "").strip().casefold() != "matched"
            or str(sample.get("predictionState") or "").strip().casefold() in {"blocked", "quarantined"}
            or any(
                _truthy(sample.get(key))
                for key in ("invalidTelemetry", "arrivalConfirmed", "assignmentChanged", "targetChanged", "quarantined")
            )
        ):
            return {"alertCodes": active, "newAlertCodes": ""}

        if self._last_fix_at is not None and source_fix_at <= self._last_fix_at:
            return {"alertCodes": active, "newAlertCodes": ""}
        self._last_fix_at = source_fix_at

        newly_active: list[str] = []
        route_journeys = match.route_journey_count
        route_distance = match.route_distance_miles
        if route_journeys >= 5:
            off_route = route_distance is not None and route_distance > 0.75
            if route_distance is not None and route_distance <= 0.75:
                self._route_entry_established = True
            if self._route_entry_established and self._advance("off_learned_route", off_route):
                newly_active.append("off_learned_route")
        else:
            self._advance("off_learned_route", False)

        if len(match.positions) >= 5 and match.route_variant_state != "ambiguous":
            delay = match.route_progress_delay_median_seconds
            late_progress = delay is not None and delay > 5 * 60
            if self._advance("late_route_progress", late_progress):
                newly_active.append("late_route_progress")
        else:
            self._advance("late_route_progress", False)

        fix_arrival = _timestamp(arrival_at)
        if (
            len(match.positions) >= 5
            and match.route_variant_state != "ambiguous"
            and fix_arrival is not None
        ):
            historical_upper = _quantile(match.remaining_seconds, 0.8)
            selected_duration = (fix_arrival - source_fix_at).total_seconds()
            unusually_long = selected_duration > historical_upper + max(
                3 * 60.0, historical_upper * 0.25
            )
            if self._advance("unusual_travel_time", unusually_long):
                newly_active.append("unusual_travel_time")
        else:
            self._advance("unusual_travel_time", False)

        schedule_variance = self._arrival_schedule_variance(
            sample, fix_arrival, observed_at
        )
        if len(match.positions) >= 5:
            arrival_late = schedule_variance is not None and schedule_variance >= 5.0
            if self._advance("arrival_later_than_schedule", arrival_late):
                newly_active.append("arrival_later_than_schedule")
        else:
            self._advance("arrival_later_than_schedule", False)

        window_minutes = parse_clock_minutes(departure_window_end)
        if route_journeys >= 5 and window_minutes is not None and self._at_origin_geofence(sample):
            observed_local = observed_at.astimezone(self.local_timezone)
            after_window = _signed_clock_difference_minutes(
                _minutes_of_day(observed_local), window_minutes
            )
            late_departure = after_window > 5.0
            if self._advance("late_departure", late_departure):
                newly_active.append("late_departure")
        else:
            self._advance("late_departure", False)

        current_pause = str(pause_id or "").strip()
        latitude = _coordinate(sample.get("busLatitude"), latitude=True)
        longitude = _coordinate(sample.get("busLongitude"), latitude=False)
        unusual_dwell = False
        if current_pause and latitude is not None and longitude is not None:
            current_position = (latitude, longitude)
            if current_pause != self._pause_id:
                self._pause_id = current_pause
                self._pause_since = source_fix_at
                self._pause_position = current_position
            elif self._pause_position is not None and _haversine_miles(
                self._pause_position[0], self._pause_position[1], latitude, longitude
            ) > 0.05:
                self._pause_since = source_fix_at
                self._pause_position = current_position
            if self._pause_since is not None:
                typical = _number(typical_dwell_seconds) or 0.0
                dwell = (source_fix_at - self._pause_since).total_seconds()
                unusual_dwell = dwell > max(180.0, typical * 2.0)
        else:
            self._pause_id = None
            self._pause_since = None
            self._pause_position = None
        if self._advance("unusual_dwell", unusual_dwell, threshold=2):
            newly_active.append("unusual_dwell")

        return {
            "alertCodes": ";".join(sorted(self._active_alerts)),
            "newAlertCodes": ";".join(sorted(newly_active)),
        }
