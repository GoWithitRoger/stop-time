"""Load completed journey observations and expose learned route data."""

from __future__ import annotations

import csv
import copy
import datetime as dt
import fcntl
import math
import os
import stat
import statistics
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from stoptime.adjudication import JourneyAdjudicationLedger
from stoptime.clock import parse_clock_minutes as _parse_clock_minutes
from stoptime.household import household
from stoptime.route_learning import (
    LIVE_HISTORY_HORIZON_DAYS,
    LearnedStop,
    RouteLearner,
)

FORECAST_MODEL_VERSION = "eta-history-1"
EARTH_RADIUS_MILES = 3958.7613
ARRIVAL_RADIUS_MILES = 0.2
ARRIVAL_APPROACH_RADIUS_MILES = 0.5
ARRIVAL_MAX_EARLY_MINUTES = 30.0

def _local_timezone(value: Any = None) -> dt.tzinfo:
    """Resolve the configured wall-clock zone without relying on host settings."""

    if isinstance(value, dt.tzinfo):
        return value
    name = str(value or "").strip() or household().timezone
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown local timezone: {name}") from exc


def _number(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _coordinate(value: Any, *, latitude: bool) -> Optional[float]:
    result = _number(value)
    limit = 90.0 if latitude else 180.0
    return result if result is not None and -limit <= result <= limit else None


def _timestamp(value: Any) -> Optional[dt.datetime]:
    """Parse an aware timestamp, rejecting ambiguous host-time assumptions.

    A timestamp without an offset is not an instant.  Treating it as UTC (the
    former behaviour) silently changes service-day and elapsed-time matching.
    Callers that have a wall-clock schedule must combine it with a verified
    service date and ``HistoryModel.local_timezone`` before calling this helper.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        result = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if result.tzinfo is None or result.utcoffset() is None:
        return None
    return result


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(a))


def _minutes_of_day(value: dt.datetime) -> float:
    return value.hour * 60 + value.minute + value.second / 60.0


def _clock_text(minutes: float) -> str:
    rounded = int(round(minutes)) % 1440
    return f"{rounded // 60:02d}:{rounded % 60:02d}"


def _identity(value: Any) -> str:
    return "".join(character for character in str(value or "").casefold() if character.isalnum())


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().casefold() in {"1", "true", "yes"}


def _adjudication_direction(trip_type: Any) -> str:
    """Return the stable direction vocabulary used by adjudications."""

    value = _identity(trip_type)
    if value == "toschool":
        return "morning"
    if value == "fromschool":
        return "afternoon"
    return value


def _route_session_identity(session_id: Tuple[str, ...]) -> Tuple[str, ...]:
    """Return route identity without the service day or opaque journey key."""

    return session_id[1:5]


def _default_adjudication_resolver(history_path: Path) -> Any:
    """Load a private co-located adjudication ledger when present."""

    ledger = history_path.parent / "adjudications.jsonl"
    try:
        info = os.lstat(ledger)
    except OSError:
        return None
    # Adjudications can affect every downstream metric, so only consume a
    # private ledger.  A world/group-readable sibling is not safe evidence.
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        return None
    return JourneyAdjudicationLedger(ledger)


def _target_identity(
    latitude: Optional[float],
    longitude: Optional[float],
    scheduled_time: Any,
) -> str:
    if latitude is not None and longitude is not None:
        return f"geo:{latitude:.4f},{longitude:.4f}"
    scheduled_minute = _parse_clock_minutes(scheduled_time)
    return f"time:{scheduled_minute}" if scheduled_minute is not None else ""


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


def _normal_stage(value: Any) -> str:
    normalized = _identity(value)
    aliases = {
        "prelive": "pre_live",
        "atintermediatestop": "at_intermediate_stop",
        "atprecedingstop": "at_preceding_stop",
        "finalleginferred": "final_leg",
        "finalleg": "final_leg",
        "arrived": "arrived",
        "terminal": "terminal",
        "upstream": "upstream",
        "unknown": "unknown",
    }
    return aliases.get(normalized, str(value or "").strip().casefold() or "unknown")



@dataclass(frozen=True)
class HistoryPoint:
    session_id: Tuple[str, ...]
    observed_at: dt.datetime
    fix_at: dt.datetime
    route_code: str
    trip_type: str
    latitude: float
    longitude: float
    remaining_minutes: float
    traffic_eta_minutes: Optional[float]
    trend_eta_minutes: Optional[float]
    origin_latitude: Optional[float]
    origin_longitude: Optional[float]
    target_identity: str = ""
    # Traffic provenance is intentionally nullable.  Legacy rows with a
    # duration but no exact request/fix/fetch origin remain unknown and cannot
    # participate in traffic residual calibration.
    traffic_request_departure_at: Optional[dt.datetime] = None
    traffic_fetched_at: Optional[dt.datetime] = None
    traffic_source_fix_at: Optional[dt.datetime] = None
    traffic_source_latitude: Optional[float] = None
    traffic_source_longitude: Optional[float] = None
    traffic_duration_seconds: Optional[float] = None
    traffic_road_miles: Optional[float] = None
    traffic_provider: Optional[str] = None
    traffic_method: Optional[str] = None
    traffic_destination_identity: Optional[str] = None
    # Additive route-stage evidence.  Older CSVs do not contain these fields;
    # leaving them unknown is deliberate and keeps old history read-compatible.
    route_variant_id: Optional[str] = None
    route_stage: Optional[str] = None
    route_stage_evidence_kind: Optional[str] = None
    movement_state: Optional[str] = None
    remaining_stop_signature: Optional[str] = None
    # Optional route-progress evidence used only for online stop departure
    # hysteresis.  Missing progress is deliberately not treated as movement.
    route_progress_miles: Optional[float] = None
    route_progress_compatible: Optional[bool] = None



@dataclass(frozen=True)
class EstimateProvenance:
    """How an estimator arrived at its result, returned with the evaluation.

    ``traffic`` and ``estimate`` are the outward provenance mappings later
    rendered under the outlook's ``provenance.traffic`` / ``remainingJourney``.
    ``status_reason`` is the estimator's own reason, ``evidence_id`` identifies
    the road evidence used, ``predeparture_history`` summarizes pre-departure
    history, and ``valid_until`` bounds how long a pre-departure result holds.
    """

    traffic: Mapping[str, Any] = field(default_factory=dict)
    estimate: Mapping[str, Any] = field(default_factory=dict)
    status_reason: Optional[str] = None
    evidence_id: Optional[str] = None
    predeparture_history: Optional[Mapping[str, Any]] = None
    valid_until: Optional[str] = None

    def overlay(self, base: "Optional[EstimateProvenance]") -> "EstimateProvenance":
        """Fill optional fields this result lacks from an earlier estimate of the same sample."""
        if base is None:
            return self
        return replace(
            self,
            evidence_id=self.evidence_id or base.evidence_id,
            predeparture_history=(self.predeparture_history
                                  if self.predeparture_history is not None else base.predeparture_history),
            valid_until=self.valid_until or base.valid_until,
        )


@dataclass(frozen=True)
class CandidateEvaluation:
    """The deterministic model result consumed by the issuance policy.

    ``estimate_minutes`` may be absent while ``low_minutes``/``high_minutes``
    remain useful for an ambiguity bounds-only outlook.  ``confidence_percent``
    is deliberately fixed at ``None`` until a future held-out calibration
    release.
    """

    estimate_minutes: Optional[float] = None
    low_minutes: Optional[float] = None
    high_minutes: Optional[float] = None
    method: str = "none"
    status: str = "insufficient_evidence"
    reason: str = ""
    candidates: Tuple[Dict[str, Any], ...] = ()
    exclusions: Tuple[str, ...] = ()
    evidence_at: Optional[dt.datetime] = None
    fix_at: Optional[dt.datetime] = None
    route_variant_state: str = "unknown"
    comparable_journeys: int = 0
    confidence_percent: None = None
    details: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)
    evidence_status: str = "not_applicable"
    baseline_applicability: bool = False
    history_cutoff_date: Optional[str] = None
    model_version: str = FORECAST_MODEL_VERSION

    arrival_at: Optional[dt.datetime] = None
    low_at: Optional[dt.datetime] = None
    high_at: Optional[dt.datetime] = None
    route_stage: str = "unknown"
    movement_state: str = "unknown"
    remaining_stops: Tuple[str, ...] = ()
    uncertainty_state: str = "provisional"
    supporting_journeys: int = 0
    residual_journeys: int = 0
    provenance: Optional[EstimateProvenance] = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        for name in ("evidence_at", "fix_at", "arrival_at", "low_at", "high_at"):
            value = getattr(self, name)
            if value is not None:
                if value.tzinfo is None or value.utcoffset() is None:
                    raise ValueError(f"{name} must be an aware timestamp")
                object.__setattr__(self, name, value.astimezone(dt.timezone.utc))
        if self.arrival_at is None and self.estimate_minutes is not None and self.evidence_at is not None:
            object.__setattr__(self, "arrival_at", self.evidence_at + dt.timedelta(minutes=self.estimate_minutes))

    def to_dict(self) -> Dict[str, Any]:
        def iso(value: Optional[dt.datetime]) -> Optional[str]:
            return value.isoformat(timespec="seconds") if value is not None else None

        return {
            "estimateMinutes": max(0.0, self.estimate_minutes) if self.estimate_minutes is not None else None,
            "lowMinutes": max(0.0, self.low_minutes) if self.low_minutes is not None else None,
            "highMinutes": max(0.0, self.high_minutes) if self.high_minutes is not None else None,
            "method": self.method,
            "status": self.status,
            "reason": self.reason,
            "candidateEstimates": [dict(item) for item in self.candidates],
            "exclusionReasons": list(self.exclusions),
            "evidenceAt": iso(self.evidence_at),
            "fixAt": iso(self.fix_at),
            "predictedArrivalAt": iso(self.arrival_at),
            "predictedArrivalLowAt": iso(self.low_at),
            "predictedArrivalHighAt": iso(self.high_at),
            "routeVariantState": self.route_variant_state,
            "comparableJourneys": self.comparable_journeys,
            "confidencePercent": None,
            "evidenceStatus": self.evidence_status,
            "baselineApplicability": self.baseline_applicability,
            "historyCutoffDate": self.history_cutoff_date,
            "modelVersion": self.model_version,
            "routeStage": self.route_stage,
            "movementState": self.movement_state,
            "remainingStops": list(self.remaining_stops),
            "uncertaintyState": self.uncertainty_state,
            "supportingJourneys": self.supporting_journeys,
            "residualJourneys": self.residual_journeys,
        }



@dataclass(frozen=True)
class DwellGeometryResult:
    """Read-only stop-entry/exit evidence for the online stage state machine."""

    state: str = "outside"
    associated: bool = False
    entry_confirmed: bool = False
    departure_confirmed: bool = False
    reason: str = ""
    episode_center_latitude: Optional[float] = None
    episode_center_longitude: Optional[float] = None
    inside_fix_count: int = 0
    outside_fix_count: int = 0
    last_distinct_fix_at: Optional[dt.datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "associated": self.associated,
            "entryConfirmed": self.entry_confirmed,
            "departureConfirmed": self.departure_confirmed,
            "reason": self.reason,
            "episodeCenterLatitude": self.episode_center_latitude,
            "episodeCenterLongitude": self.episode_center_longitude,
            "insideFixCount": self.inside_fix_count,
            "outsideFixCount": self.outside_fix_count,
            "lastDistinctFixAt": (
                self.last_distinct_fix_at.isoformat(timespec="seconds")
                if self.last_distinct_fix_at is not None
                else None
            ),
        }



class HistoryModel:
    """Read completed route observations and attach their route learner."""

    def __init__(
        self,
        points: List[HistoryPoint],
        completed_runs: int,
        local_timezone: Any = None,
        *,
        history_horizon_days: int = LIVE_HISTORY_HORIZON_DAYS,
    ):
        self._points = points
        self.completed_runs = completed_runs
        inferred_timezone = points[0].observed_at.tzinfo if points else None
        self.local_timezone = _local_timezone(
            inferred_timezone if local_timezone is None else local_timezone
        )
        self.history_horizon_days = int(history_horizon_days)
        self._journeys: Dict[Tuple[str, ...], List[HistoryPoint]] = {}
        for point in points:
            self._journeys.setdefault(point.session_id, []).append(point)
        self.learning = RouteLearner(
            self._journeys,
            self.local_timezone,
            history_horizon_days=self.history_horizon_days,
        )
        self._evidence_snapshot_cache: Optional[dict[str, Any]] = None

    def evidence_inputs(self, *, captured_at: dt.datetime) -> dict[str, Any]:
        """Describe the exact loaded history cohort without rereading its CSV.

        This records normalized evidence consumed by the learner, not enough
        implementation state to claim a complete estimator replay.
        """
        if captured_at.tzinfo is None or captured_at.utcoffset() is None:
            raise ValueError("captured_at must be timezone-aware")
        if self._evidence_snapshot_cache is None:
            points = []
            for point in self._points:
                points.append({
                    "sessionId": point.session_id, "observedAt": point.observed_at,
                    "fixAt": point.fix_at, "route_label": point.route_code,
                    "tripType": point.trip_type, "latitude": point.latitude,
                    "longitude": point.longitude, "remainingMinutes": point.remaining_minutes,
                    "trafficEtaMinutes": point.traffic_eta_minutes,
                    "trendEtaMinutes": point.trend_eta_minutes,
                    "originLatitude": point.origin_latitude, "originLongitude": point.origin_longitude,
                    "targetIdentity": point.target_identity,
                    "trafficRequestDepartureAt": point.traffic_request_departure_at,
                    "trafficFetchedAt": point.traffic_fetched_at,
                    "trafficSourceFixAt": point.traffic_source_fix_at,
                    "trafficSourceLatitude": point.traffic_source_latitude,
                    "trafficSourceLongitude": point.traffic_source_longitude,
                    "trafficDurationSeconds": point.traffic_duration_seconds,
                    "trafficRoadMiles": point.traffic_road_miles,
                    "trafficProvider": point.traffic_provider, "trafficMethod": point.traffic_method,
                    "trafficDestinationIdentity": point.traffic_destination_identity,
                    "routeVariantId": point.route_variant_id, "routeStage": point.route_stage,
                    "routeStageEvidenceKind": point.route_stage_evidence_kind,
                    "movementState": point.movement_state,
                    "remainingStopSignature": point.remaining_stop_signature,
                    "routeProgressMiles": point.route_progress_miles,
                    "routeProgressCompatible": point.route_progress_compatible,
                })
            self._evidence_snapshot_cache = {
                "capturedAt": captured_at,
                "localTimezone": str(getattr(self.local_timezone, "key", self.local_timezone)),
                "historyHorizonDays": self.history_horizon_days,
                "completedRuns": self.completed_runs,
                "trainingPoints": points,
                "normalizedInputSha256": None,
            }
        return copy.deepcopy(self._evidence_snapshot_cache)

    @classmethod
    def from_csv(
        cls,
        path: Path,
        *,
        arrival_radius_miles: float = ARRIVAL_RADIUS_MILES,
        arrival_approach_radius_miles: float = ARRIVAL_APPROACH_RADIUS_MILES,
        arrival_max_early_minutes: float = ARRIVAL_MAX_EARLY_MINUTES,
        local_timezone: Any = None,
        timezone: Any = None,
        adjudication_resolver: Any = None,
        history_horizon_days: int = LIVE_HISTORY_HORIZON_DAYS,
    ) -> "HistoryModel":
        if timezone is not None:
            if local_timezone is not None:
                raise ValueError("Specify only one of local_timezone or timezone.")
            local_timezone = timezone
        timezone = _local_timezone(local_timezone)
        groups: Dict[Tuple[str, ...], List[Dict[str, Any]]] = {}
        blocked_sessions: set[Tuple[str, ...]] = set()
        blocked_journey_ids: set[str] = set()
        legacy_sessions: set[Tuple[str, ...]] = set()
        matched_sessions: set[Tuple[str, ...]] = set()
        path = Path(path).expanduser()
        if adjudication_resolver is None:
            adjudication_resolver = _default_adjudication_resolver(path)
        try:
            before_open = os.lstat(path)
        except OSError as exc:
            raise OSError(f"Could not inspect history log {path}: {exc}") from None
        if not stat.S_ISREG(before_open.st_mode):
            raise OSError(f"History log {path} is not a safe regular file.")

        flags = os.O_RDONLY
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            # Avoid hanging if a path is swapped for a FIFO between lstat and open.
            flags |= os.O_NONBLOCK
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise OSError(f"Could not open history log {path}: {exc}") from None
        try:
            opened = os.fstat(descriptor)
            current = os.lstat(path)
            if (
                not stat.S_ISREG(opened.st_mode)
                or not stat.S_ISREG(current.st_mode)
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
            ):
                raise OSError(f"History log {path} changed or is not a safe regular file.")
        except Exception:
            os.close(descriptor)
            raise

        with os.fdopen(descriptor, newline="", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            reader = csv.DictReader(handle)
            has_identity_column = "identityEvidenceState" in (reader.fieldnames or ())
            for row in reader:
                # Post-arrival tail logs describe the physical handoff after
                # the Family Stop arrival event. They are intentionally not
                # eligible for Family Stop ETA training, even if someone
                # points --history or an offline analyzer at the tail file.
                if (
                    str(row.get("collectionPhase") or "").strip().casefold()
                    == "post_arrival_tail"
                ):
                    continue
                observed_at = _timestamp(row.get("observedAt"))
                journey_id = str(row.get("journeyId") or "").strip()
                identity_state = str(row.get("identityEvidenceState") or "").strip().casefold()
                prediction_state = str(row.get("predictionState") or "").strip()
                # Old rows with no identity/prediction/journey metadata remain
                # eligible as unverified legacy evidence. Modern evidence must
                # explicitly match; any lifecycle defect blocks its whole trip.
                legacy_unverified = (
                    not identity_state and not prediction_state
                    and (not has_identity_column or not journey_id)
                )
                untrusted = not legacy_unverified and identity_state != "matched"
                for flag in ("quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry"):
                    marker = str(row.get(flag) or "").strip().casefold()
                    if marker not in {"", "0", "false", "no"}:
                        untrusted = True
                session_id = None
                if observed_at is not None:
                    session_id = (
                        observed_at.astimezone(timezone).date().isoformat(),
                        str(row.get("route_label") or "").strip(),
                        _identity(row.get("tripType")),
                        str(row.get("run_label") or "").strip(),
                        _target_identity(
                            _coordinate(row.get("targetLatitude"), latitude=True),
                            _coordinate(row.get("targetLongitude"), latitude=False),
                            row.get("targetStopTime"),
                        ),
                        journey_id,
                    )
                if untrusted:
                    # Do not stitch together route segments around an invalid
                    # middle row, even when it changes target coordinates.
                    if session_id is not None:
                        blocked_sessions.add(session_id)
                    if journey_id:
                        blocked_journey_ids.add(journey_id)
                    continue
                if session_id is not None:
                    (legacy_sessions if legacy_unverified else matched_sessions).add(session_id)
                raw_fix_at = str(row.get("gpsLastUpdate") or "").strip()
                fix_at = _timestamp(raw_fix_at) if raw_fix_at else observed_at
                if observed_at is not None and adjudication_resolver is not None:
                    service_date = observed_at.astimezone(timezone).date().isoformat()
                    if adjudication_resolver.is_excluded(
                        journey_id=journey_id or None,
                        service_date=service_date,
                        direction=_adjudication_direction(row.get("tripType")),
                        observed_at=observed_at.isoformat(timespec="seconds"),
                    ):
                        # Consume adjudications before rows enter a journey;
                        # this keeps every derived consumer (training,
                        # residuals, route stops, and backtests) consistent.
                        continue
                latitude = _coordinate(row.get("busLatitude"), latitude=True)
                longitude = _coordinate(row.get("busLongitude"), latitude=False)
                if observed_at is None or fix_at is None or latitude is None or longitude is None:
                    continue
                age_value = row.get("gpsAgeSeconds")
                raw_reported_age = str(age_value).strip() if age_value is not None else ""
                reported_age = _number(raw_reported_age) if raw_reported_age else None
                if raw_reported_age and reported_age is None:
                    continue
                inferred_age = (observed_at - fix_at).total_seconds()
                if reported_age is not None and not 0 <= reported_age <= 120:
                    continue
                if raw_fix_at and not -30 <= inferred_age <= 120:
                    continue
                target_latitude = _coordinate(row.get("targetLatitude"), latitude=True)
                target_longitude = _coordinate(row.get("targetLongitude"), latitude=False)
                target_identity = _target_identity(
                    target_latitude,
                    target_longitude,
                    row.get("targetStopTime"),
                )
                if session_id is None:
                    continue
                traffic_eta = _number(row.get("trafficEtaMinutes"))
                if traffic_eta is not None and not 0 <= traffic_eta <= 180:
                    traffic_eta = None
                trend_eta = _number(row.get("trendEtaMinutes"))
                if trend_eta is not None and not 0 < trend_eta < 180:
                    trend_eta = None
                traffic_age_value = row.get("trafficAgeSeconds")
                raw_traffic_age = (
                    str(traffic_age_value).strip() if traffic_age_value is not None else ""
                )
                traffic_age = _number(raw_traffic_age) if raw_traffic_age else None
                if raw_traffic_age and traffic_age is None:
                    traffic_eta = None
                elif traffic_age is not None and not 0 <= traffic_age <= 180:
                    traffic_eta = None
                # Keep traffic provenance separate from the observation and
                # reject malformed aware values as unknown rather than
                # guessing an anchor from fetch or GPS time.
                traffic_request_departure_at = _timestamp(
                    row.get("trafficRequestDepartureAt")
                )
                traffic_fetched_at = _timestamp(row.get("trafficFetchedAt"))
                traffic_source_fix_at = _timestamp(row.get("trafficSourceFixAt"))
                traffic_source_latitude = _coordinate(
                    row.get("trafficSourceLatitude"), latitude=True
                )
                traffic_source_longitude = _coordinate(
                    row.get("trafficSourceLongitude"), latitude=False
                )
                traffic_duration_seconds = _number(row.get("trafficDurationSeconds"))
                if traffic_duration_seconds is not None and not 0 <= traffic_duration_seconds <= 10800:
                    traffic_duration_seconds = None
                traffic_road_miles = _number(row.get("trafficRoadMiles"))
                if traffic_road_miles is not None and not 0 <= traffic_road_miles <= 1000:
                    traffic_road_miles = None
                groups.setdefault(session_id, []).append(
                    {
                        "observed_at": observed_at,
                        "fix_at": fix_at,
                        "latitude": latitude,
                        "longitude": longitude,
                        "straight": _number(row.get("straightLineMiles")),
                        "target_latitude": target_latitude,
                        "target_longitude": target_longitude,
                        "target_identity": target_identity,
                        "target_stop_time": row.get("targetStopTime"),
                        "traffic_eta": traffic_eta,
                        "trend_eta": trend_eta,
                        "traffic_request_departure_at": traffic_request_departure_at,
                        "traffic_fetched_at": traffic_fetched_at,
                        "traffic_source_fix_at": traffic_source_fix_at,
                        "traffic_source_latitude": traffic_source_latitude,
                        "traffic_source_longitude": traffic_source_longitude,
                        "traffic_duration_seconds": traffic_duration_seconds,
                        "traffic_road_miles": traffic_road_miles,
                        "traffic_provider": str(row.get("trafficProvider") or "").strip() or None,
                        "traffic_method": str(row.get("trafficMethod") or "").strip() or None,
                        "traffic_destination_identity": str(
                            row.get("trafficDestinationIdentity") or ""
                        ).strip()
                        or None,
                        "origin_latitude": _coordinate(row.get("originLatitude"), latitude=True),
                        "origin_longitude": _coordinate(row.get("originLongitude"), latitude=False),
                        "arrival_confirmed": _truthy(row.get("arrivalConfirmed")),
                        "route_variant_id": (
                            str(row.get("routeVariantId") or row.get("route_variant_id") or "").strip()
                            or None
                        ),
                        "route_stage": (
                            str(
                                row.get("routeStage")
                                or row.get("routeStageState")
                                or row.get("route_stage")
                                or ""
                            ).strip().casefold()
                            or None
                        ),
                        "route_stage_evidence_kind": (
                            str(row.get("stageEvidenceKind") or row.get("routeStageEvidenceKind") or "").strip().casefold()
                            or None
                        ),
                        "movement_state": (
                            str(row.get("movementState") or row.get("movement_state") or "").strip().casefold()
                            or None
                        ),
                        "remaining_stop_signature": (
                            str(
                                row.get("remainingStopSignature")
                                or row.get("remaining_stop_signature")
                                or ""
                            ).strip()
                            or None
                        ),
                        "route_progress_miles": _number(
                            row.get("routeProgressMiles")
                            or row.get("route_progress_miles")
                            or row.get("routeProgress")
                        ),
                        "route_progress_compatible": (
                            _truthy(row.get("routeProgressCompatible"))
                            if row.get("routeProgressCompatible") not in (None, "")
                            else None
                        ),
                    }
                )

        points: List[HistoryPoint] = []
        completed_runs = 0
        for session_id, rows in groups.items():
            if (session_id in blocked_sessions or session_id[5] in blocked_journey_ids
                    or session_id in legacy_sessions and session_id in matched_sessions):
                continue
            rows.sort(key=lambda row: row["observed_at"])
            distinct_rows: Dict[dt.datetime, Dict[str, Any]] = {}
            for row in rows:
                existing = distinct_rows.get(row["fix_at"])
                if existing is None:
                    distinct_rows[row["fix_at"]] = dict(row)
                    continue
                existing["arrival_confirmed"] = bool(
                    existing["arrival_confirmed"] or row["arrival_confirmed"]
                )
                if existing["traffic_eta"] is None and row["traffic_eta"] is not None:
                    existing["traffic_eta"] = row["traffic_eta"]
                if existing["trend_eta"] is None and row["trend_eta"] is not None:
                    existing["trend_eta"] = row["trend_eta"]
                for provenance_key in (
                    "traffic_request_departure_at",
                    "traffic_fetched_at",
                    "traffic_source_fix_at",
                    "traffic_source_latitude",
                    "traffic_source_longitude",
                    "traffic_duration_seconds",
                    "traffic_road_miles",
                    "traffic_provider",
                    "traffic_method",
                    "traffic_destination_identity",
                ):
                    if existing.get(provenance_key) is None and row.get(provenance_key) is not None:
                        existing[provenance_key] = row[provenance_key]
                for evidence_key in (
                    "route_variant_id",
                    "route_stage",
                    "route_stage_evidence_kind",
                    "movement_state",
                    "remaining_stop_signature",
                    "route_progress_miles",
                    "route_progress_compatible",
                ):
                    if existing.get(evidence_key) is None and row.get(evidence_key) is not None:
                        existing[evidence_key] = row[evidence_key]
            rows = list(distinct_rows.values())
            arrival = None
            distances: List[Optional[float]] = []
            for row in rows:
                distance = row["straight"]
                if distance is None and row["target_latitude"] is not None and row["target_longitude"] is not None:
                    distance = _haversine_miles(
                        row["latitude"],
                        row["longitude"],
                        row["target_latitude"],
                        row["target_longitude"],
                    )
                distances.append(distance)
            seen_outside_approach = False
            last_near_index: Optional[int] = None
            for index, (row, distance) in enumerate(zip(rows, distances)):
                if distance is None or distance < 0:
                    last_near_index = None
                    continue
                if distance > arrival_approach_radius_miles:
                    seen_outside_approach = True
                if distance > arrival_radius_miles:
                    last_near_index = None
                    continue
                scheduled_minute = _parse_clock_minutes(row["target_stop_time"])
                if scheduled_minute is not None:
                    minutes_from_schedule = (
                        _minutes_of_day(row["observed_at"].astimezone(timezone))
                        - scheduled_minute
                        + 720.0
                    ) % 1440.0 - 720.0
                    if minutes_from_schedule < -arrival_max_early_minutes:
                        last_near_index = None
                        continue
                elif not seen_outside_approach:
                    last_near_index = None
                    continue
                if row["arrival_confirmed"]:
                    arrival = row["fix_at"]
                    break
                if last_near_index is not None:
                    previous = rows[last_near_index]
                    elapsed = (row["fix_at"] - previous["fix_at"]).total_seconds()
                    if 10 <= elapsed <= 180:
                        arrival = previous["fix_at"]
                        break
                last_near_index = index
            if arrival is None:
                continue
            completed_runs += 1
            for row in rows:
                remaining = (arrival - row["fix_at"]).total_seconds() / 60.0
                if not 0 <= remaining <= 180:
                    continue
                points.append(
                    HistoryPoint(
                        session_id=session_id,
                        observed_at=row["fix_at"],
                        fix_at=row["fix_at"],
                        route_code=session_id[1],
                        trip_type=session_id[2],
                        latitude=row["latitude"],
                        longitude=row["longitude"],
                        remaining_minutes=remaining,
                        traffic_eta_minutes=row["traffic_eta"],
                        trend_eta_minutes=row["trend_eta"],
                        origin_latitude=row["origin_latitude"],
                        origin_longitude=row["origin_longitude"],
                        target_identity=row["target_identity"],
                        traffic_request_departure_at=row["traffic_request_departure_at"],
                        traffic_fetched_at=row["traffic_fetched_at"],
                        traffic_source_fix_at=row["traffic_source_fix_at"],
                        traffic_source_latitude=row["traffic_source_latitude"],
                        traffic_source_longitude=row["traffic_source_longitude"],
                        traffic_duration_seconds=row["traffic_duration_seconds"],
                        traffic_road_miles=row["traffic_road_miles"],
                        traffic_provider=row["traffic_provider"],
                        traffic_method=row["traffic_method"],
                        traffic_destination_identity=row["traffic_destination_identity"],
                        route_variant_id=row.get("route_variant_id"),
                        route_stage=row.get("route_stage"),
                        route_stage_evidence_kind=row.get("route_stage_evidence_kind"),
                        movement_state=row.get("movement_state"),
                        remaining_stop_signature=row.get("remaining_stop_signature"),
                        route_progress_miles=row.get("route_progress_miles"),
                        route_progress_compatible=row.get("route_progress_compatible"),
                    )
                )
        return cls(
            points, completed_runs, local_timezone=timezone,
            history_horizon_days=history_horizon_days,
        )



    @property
    def training_points(self) -> int:
        return len(self._points)


    def journey_summaries(self) -> List[Dict[str, Any]]:
        """Return a coordinate-free ledger of completed observed journeys."""

        summaries: List[Dict[str, Any]] = []
        for session_id, points in sorted(self._journeys.items()):
            distinct_fixes: Dict[dt.datetime, HistoryPoint] = {}
            for point in sorted(points, key=lambda item: (item.fix_at, item.observed_at)):
                distinct_fixes.setdefault(point.fix_at, point)
            ordered = list(distinct_fixes.values())
            if not ordered:
                continue
            first_fix = ordered[0].fix_at
            arrival = max(ordered, key=lambda point: point.fix_at).fix_at
            duration = max(0.0, (arrival - first_fix).total_seconds() / 60.0)
            summaries.append(
                {
                    "serviceDate": session_id[0],
                    "route_label": session_id[1],
                    "tripType": session_id[2],
                    "run_label": session_id[3],
                    "firstTrackedFixAt": first_fix.isoformat(timespec="seconds"),
                    "actualArrivalAt": arrival.isoformat(timespec="seconds"),
                    "observedDurationMinutes": round(duration, 1),
                    "distinctGpsFixes": len(ordered),
                }
            )
        return summaries


    def route_timing_profiles(
        self, *, local_timezone: Any = None, timezone: Any = None
    ) -> List[Dict[str, Any]]:
        """Aggregate actual arrival clocks and tracked durations by route identity."""

        if local_timezone is not None and timezone is not None:
            raise ValueError("Specify only one of local_timezone or timezone.")
        clock_timezone = self.local_timezone if local_timezone is None and timezone is None else _local_timezone(
            local_timezone if local_timezone is not None else timezone
        )
        grouped: Dict[Tuple[str, ...], List[Tuple[float, float]]] = {}
        for session_id, points in self._journeys.items():
            distinct_fixes = sorted({point.fix_at for point in points})
            if not distinct_fixes:
                continue
            first_fix = distinct_fixes[0]
            arrival = distinct_fixes[-1]
            duration = max(0.0, (arrival - first_fix).total_seconds() / 60.0)
            grouped.setdefault(_route_session_identity(session_id), []).append(
                (_minutes_of_day(arrival.astimezone(clock_timezone)), duration)
            )

        profiles = []
        for baseline, values in sorted(grouped.items()):
            arrival_minutes = [value[0] for value in values]
            anchor = arrival_minutes[0]
            unwrapped_arrivals = [
                anchor + (minute - anchor + 720.0) % 1440.0 - 720.0
                for minute in arrival_minutes
            ]
            durations = [value[1] for value in values]
            journey_count = len(values)
            evidence_state = (
                "confirmed"
                if journey_count >= 5
                else "provisional" if journey_count >= 3 else "insufficient"
            )
            profiles.append(
                {
                    "route_label": baseline[0],
                    "tripType": baseline[1],
                    "run_label": baseline[2],
                    "journeys": journey_count,
                    "evidenceState": evidence_state,
                    "typicalArrivalTime": _clock_text(
                        statistics.median(unwrapped_arrivals)
                    ),
                    "arrivalWindowStart": _clock_text(
                        _quantile(unwrapped_arrivals, 0.2)
                    ),
                    "arrivalWindowEnd": _clock_text(
                        _quantile(unwrapped_arrivals, 0.8)
                    ),
                    "typicalTrackedDurationMinutes": round(
                        statistics.median(durations), 1
                    ),
                    "trackedDurationLowMinutes": round(_quantile(durations, 0.2), 1),
                    "trackedDurationHighMinutes": round(_quantile(durations, 0.8), 1),
                }
            )
        return profiles


    @staticmethod
    def _geometry_observation(value: Any) -> Optional[Dict[str, Any]]:
        """Normalize one synthetic/runtime observation for dwell hysteresis."""

        if isinstance(value, HistoryPoint):
            return {
                "latitude": value.latitude,
                "longitude": value.longitude,
                "fix_at": value.fix_at,
                "observed_at": value.observed_at,
                "gps_age": max(0.0, (value.observed_at - value.fix_at).total_seconds()),
                "progress": value.route_progress_miles,
                "progress_compatible": value.route_progress_compatible,
            }
        if not isinstance(value, Mapping):
            return None
        latitude = _coordinate(value.get("busLatitude", value.get("latitude")), latitude=True)
        longitude = _coordinate(value.get("busLongitude", value.get("longitude")), latitude=False)
        observed = _timestamp(value.get("observedAt") or value.get("observed_at"))
        fix = _timestamp(
            value.get("gpsLastUpdate")
            or value.get("fixAt")
            or value.get("fix_at")
            or value.get("observedAt")
        )
        if latitude is None or longitude is None or observed is None or fix is None:
            return None
        age = _number(value.get("gpsAgeSeconds", value.get("gps_age")))
        if age is None:
            age = (observed - fix).total_seconds()
        progress = _number(
            value.get("routeProgressMiles")
            or value.get("progressMiles")
            or value.get("routeProgress")
        )
        raw_compatible = value.get("routeProgressCompatible", value.get("route_progress_compatible"))
        progress_compatible = None if raw_compatible in (None, "") else _truthy(raw_compatible)
        return {
            "latitude": latitude,
            "longitude": longitude,
            "fix_at": fix,
            "observed_at": observed,
            "gps_age": age,
            "progress": progress,
            "progress_compatible": progress_compatible,
        }


    def dwell_geometry(
        self,
        observations: Iterable[Any],
        learned_stop: LearnedStop | Mapping[str, Any],
        *,
        previous_state: Optional[Mapping[str, Any]] = None,
        association_radius_miles: float = 0.12,
        entry_radius_miles: float = 0.04,
        exit_radius_miles: float = 0.08,
        max_interfix_seconds: float = 120.0,
        min_dwell_seconds: float = 20.0,
        min_downstream_progress_miles: float = 0.02,
        min_unresolved_displacement_miles: float = 0.02,
    ) -> DwellGeometryResult:
        """Apply the frozen learned-stop geometry and hysteresis policy.

        The 0.12-mile radius is association-only.  It never enters a dwell.
        Entry uses two distinct fresh fixes around a robust episode center;
        once inside, the episode center is retained through the 0.04--0.08
        annulus. Route departure requires advancing route miles. Without them,
        increasing displacement can release the dwell label as unresolved,
        but cannot confirm departure. Duplicate timestamps and gaps over 120
        seconds cannot manufacture either transition.
        """

        if isinstance(learned_stop, LearnedStop):
            stop_latitude, stop_longitude = learned_stop.latitude, learned_stop.longitude
        else:
            stop_latitude = _coordinate(
                learned_stop.get("latitude", learned_stop.get("latitudeDegrees")), latitude=True
            )
            stop_longitude = _coordinate(
                learned_stop.get("longitude", learned_stop.get("longitudeDegrees")), latitude=False
            )
        if stop_latitude is None or stop_longitude is None:
            return DwellGeometryResult(reason="learned_stop_coordinates_missing")

        normalized: Dict[dt.datetime, Dict[str, Any]] = {}
        for value in observations:
            item = self._geometry_observation(value)
            if item is None:
                continue
            if not math.isfinite(item["gps_age"]) or not 0 <= item["gps_age"] <= 120:
                continue
            if item["fix_at"].tzinfo is None or item["fix_at"].utcoffset() is None:
                continue
            # One fix timestamp is one telemetry fix, regardless of duplicate
            # reads or differing observedAt values.
            normalized.setdefault(item["fix_at"], item)
        points = [normalized[key] for key in sorted(normalized)]
        state = _normal_stage((previous_state or {}).get("state"))
        if state not in {"inside", "candidate", "outside"}:
            state = "inside" if (previous_state or {}).get("inside") else "outside"
        prior_center_latitude = _number(
            (previous_state or {}).get("episodeCenterLatitude")
            or (previous_state or {}).get("episode_center_latitude")
        )
        prior_center_longitude = _number(
            (previous_state or {}).get("episodeCenterLongitude")
            or (previous_state or {}).get("episode_center_longitude")
        )
        episode_center = (
            (prior_center_latitude, prior_center_longitude)
            if prior_center_latitude is not None and prior_center_longitude is not None
            else None
        )
        entry_fixes: List[Dict[str, Any]] = []
        outside_fixes: List[Dict[str, Any]] = []
        unresolved_exit_fixes: List[Dict[str, Any]] = []
        associated = False
        reason = ""
        departure_confirmed = False
        last_fix_at: Optional[dt.datetime] = None

        def reset_candidate() -> None:
            entry_fixes.clear()
            outside_fixes.clear()
            unresolved_exit_fixes.clear()

        def progress_compatible(item: Mapping[str, Any]) -> bool:
            # A missing progress value can be neutral. An explicit mismatch is
            # a route invalidation and cannot be skipped.
            return item.get("progress_compatible") is not False

        for item in points:
            last_fix_at = item["fix_at"]
            if item["fix_at"] > item["observed_at"] + dt.timedelta(seconds=30):
                continue
            if points and last_fix_at is not None:
                previous_fix = next(
                    (candidate for candidate in reversed(points) if candidate["fix_at"] < item["fix_at"]),
                    None,
                )
                if previous_fix is not None and (
                    item["fix_at"] - previous_fix["fix_at"]
                ).total_seconds() > max_interfix_seconds:
                    reset_candidate()
                    if state == "candidate":
                        state = "outside"
                    reason = "gap_reset"
                    # An established state is retained across stale gaps but
                    # cannot use fixes on both sides as one exit episode.
                    continue
            if episode_center is not None:
                episode_distance = _haversine_miles(
                    episode_center[0], episode_center[1], item["latitude"], item["longitude"]
                )
            else:
                episode_distance = None
            stop_distance = _haversine_miles(
                stop_latitude, stop_longitude, item["latitude"], item["longitude"]
            )
            if stop_distance <= association_radius_miles:
                associated = True

            if state == "inside":
                if episode_distance is not None and episode_distance <= exit_radius_miles:
                    if episode_distance > entry_radius_miles:
                        reason = "annulus_hold"
                    outside_fixes.clear()
                    unresolved_exit_fixes.clear()
                    continue
                if episode_distance is not None and episode_distance > exit_radius_miles:
                    if not progress_compatible(item):
                        outside_fixes.clear()
                        unresolved_exit_fixes.clear()
                        reason = "route_progress_incompatible"
                        continue
                    progress = item.get("progress")
                    if progress is None:
                        # Movement away from the learned stop can release the
                        # dwell label, but without route miles its direction
                        # remains unresolved and cannot confirm departure.
                        if outside_fixes and (
                            item["fix_at"] - outside_fixes[0]["fix_at"]
                        ).total_seconds() > max_interfix_seconds:
                            outside_fixes.clear()
                            reason = "gap_reset"
                        if not unresolved_exit_fixes:
                            unresolved_exit_fixes.append(item)
                            continue
                        left = unresolved_exit_fixes[-1]
                        pair_seconds = (item["fix_at"] - left["fix_at"]).total_seconds()
                        left_distance = _haversine_miles(
                            stop_latitude, stop_longitude, left["latitude"], left["longitude"]
                        )
                        if not 0 < pair_seconds <= max_interfix_seconds:
                            unresolved_exit_fixes[:] = [item]
                            reason = "gap_reset"
                        elif stop_distance >= left_distance + min_unresolved_displacement_miles:
                            state = "outside"
                            reason = "outside_direction_unresolved"
                            reset_candidate()
                        else:
                            unresolved_exit_fixes[:] = [item]
                            reason = "outside_motion_not_increasing"
                        continue
                    unresolved_exit_fixes.clear()
                    if not outside_fixes:
                        outside_fixes.append(item)
                        continue
                    left = outside_fixes[-1]
                    pair_seconds = (item["fix_at"] - left["fix_at"]).total_seconds()
                    if not 0 < pair_seconds <= max_interfix_seconds:
                        outside_fixes[:] = [item]
                        reason = "gap_reset"
                        continue
                    left_progress = left.get("progress")
                    if left_progress is None or not progress_compatible(left):
                        outside_fixes[:] = [item]
                        reason = "route_progress_incompatible"
                        continue
                    if progress < left_progress:
                        # A route reversal breaks the candidate sequence. The
                        # current compatible fix may begin a new pair.
                        outside_fixes[:] = [item]
                        reason = "route_progress_reversal"
                        continue
                    if progress >= left_progress + min_downstream_progress_miles:
                        departure_confirmed = True
                        state = "outside"
                        reason = "two_advancing_outside_fixes"
                        reset_candidate()
                    else:
                        # Keep the latest progress-bearing fix, so the next
                        # test always uses two distinct qualifying fixes.
                        outside_fixes[:] = [item]
                    continue
                outside_fixes.clear()
                unresolved_exit_fixes.clear()
                continue

            # A candidate must be within 0.04 miles of the prior candidate
            # center.  Broad association alone is never entry evidence.
            if stop_distance > association_radius_miles:
                reset_candidate()
                state = "outside"
                continue
            if entry_fixes:
                candidate_latitude = statistics.median(item["latitude"] for item in entry_fixes)
                candidate_longitude = statistics.median(item["longitude"] for item in entry_fixes)
                if _haversine_miles(
                    candidate_latitude, candidate_longitude, item["latitude"], item["longitude"]
                ) > entry_radius_miles:
                    reset_candidate()
            if not entry_fixes:
                entry_fixes.append(item)
                state = "candidate"
                reason = "awaiting_second_inside_fix"
                continue
            previous_inside = entry_fixes[-1]
            if (
                0 < (item["fix_at"] - previous_inside["fix_at"]).total_seconds() <= max_interfix_seconds
                and _haversine_miles(
                    previous_inside["latitude"],
                    previous_inside["longitude"],
                    item["latitude"],
                    item["longitude"],
                ) <= entry_radius_miles
            ):
                entry_fixes.append(item)
                candidate_latitude = statistics.median(point["latitude"] for point in entry_fixes)
                candidate_longitude = statistics.median(point["longitude"] for point in entry_fixes)
                if _haversine_miles(stop_latitude, stop_longitude, candidate_latitude, candidate_longitude) <= association_radius_miles:
                    episode_center = (candidate_latitude, candidate_longitude)
                    span = (entry_fixes[-1]["fix_at"] - entry_fixes[0]["fix_at"]).total_seconds()
                    if span >= min_dwell_seconds:
                        state = "inside"
                        reason = "two_inside_fixes"
                        outside_fixes.clear()
                        continue
            else:
                reset_candidate()
                entry_fixes.append(item)
                state = "candidate"
                reason = "inside_episode_reset"

        return DwellGeometryResult(
            state=state,
            associated=associated,
            entry_confirmed=state == "inside" or bool(previous_state and previous_state.get("inside")),
            departure_confirmed=departure_confirmed,
            reason=reason,
            episode_center_latitude=episode_center[0] if episode_center else None,
            episode_center_longitude=episode_center[1] if episode_center else None,
            inside_fix_count=len(entry_fixes),
            outside_fix_count=len(outside_fixes),
            last_distinct_fix_at=last_fix_at,
        )


    evaluate_dwell_geometry = dwell_geometry


    dwell_hysteresis = dwell_geometry
