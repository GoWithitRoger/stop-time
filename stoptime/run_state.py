"""Private collector lifecycle state (version 5).

Older v5 files may contain a sequential traffic-chain cache. The reader keeps
accepting that private field; active ordered-route traffic uses routeTrafficState
and neither cache is public outlook provenance.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from stoptime.telemetry import NORMAL_HEARTBEAT_AGE_SECONDS

VERSION = 5
PHASES = {"planning", "starting", "tracking", "completed", "timed_out", "failed"}
ACTIVE_PHASES = {"starting", "tracking"}
RETRYABLE_EXIT_REASONS = {"fatal_error", "interrupted", "credentials_unavailable"}
UNATTENDED_SUCCESS_EXIT_REASONS = {"arrival_confirmed", "school_arrival_confirmed", "school_observation_deadline", "time_limit", "no_live_gps", "arrival_unconfirmed"}
PREDICTION_STATES = {"warming", "eligible", "blocked"}
EXIT_REASONS = {
    "no_service", "schedule_skip", "arrival_confirmed", "time_limit",
    "no_live_gps", "arrival_unconfirmed", "one_shot", "startup_timeout",
    "school_arrival_confirmed", "school_observation_deadline", "credentials_unavailable",
    "interrupted", "fatal_error",
}
STATE_FIELDS = {
    "version", "serviceDate", "direction", "assignmentTargetHash", "journeyId",
    "phase", "startedAt", "updatedAt", "lastSuccessfulApiAt", "lastLiveGpsAt",
    "lastObservedGpsFixAt", "lastObservedGpsReceivedAt", "lastTelemetryState",
    "apiResponses", "noLiveResponses", "liveGpsResponses", "samplesLogged",
    "transientFailures", "notificationsAttempted", "notificationsDelivered",
    "trafficRequests", "trafficResponses", "trafficConsecutiveFailures",
    "trafficNextAllowedAt", "arrivalConfirmed", "exitReason", "predictionState",
    "outlookStatusReason", "identityAnomalies", "predictionBlockedCount",
    "thresholdState", "issuanceState", "requestBudget",
    "routeStageState", "trafficSchedulerState", "trafficChainState", "directTrafficCache",
    "routeTrafficState", "lastSuccessfulCollectionAt", "lastSuccessfulUnattendedAt",
}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _parse(value: Any) -> Optional[dt.datetime]:
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def _private_regular_file(path: Path) -> bool:
    try:
        return path.is_file() and not path.is_symlink() and path.stat().st_mode & 0o077 == 0
    except OSError:
        return False


def _valid_counter(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _new_request_budget() -> Dict[str, Any]:
    return {
        "attempts": 0,
        "maxAttempts": 20,
        "consecutiveFailures": 0,
        "lastAttemptAt": None,
        "nextAllowedAt": None,
    }


def _validate_state(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    # routeStageState was added additively in v5.  Older v5 state files remain
    # readable and acquire an empty value in-memory; no historical file is
    # rewritten until the owning collector writes its next heartbeat.
    if raw.get("version") != VERSION or not set(raw).issubset(STATE_FIELDS):
        return None
    present = set(raw)
    # These fields are additive v5 state.  Older files remain readable while
    # new collectors may persist any subset of the optional route/scheduler/
    # chain state without weakening validation of the required lifecycle
    # fields.
    optional_fields = {"routeStageState", "trafficSchedulerState", "trafficChainState", "directTrafficCache", "routeTrafficState", "lastObservedGpsFixAt", "lastObservedGpsReceivedAt", "lastTelemetryState", "lastSuccessfulCollectionAt", "lastSuccessfulUnattendedAt"}
    if not (STATE_FIELDS - optional_fields).issubset(present):
        return None
    if raw.get("phase") not in PHASES or raw.get("predictionState") not in PREDICTION_STATES:
        return None
    if raw.get("direction") not in {None, "toSchool", "fromSchool"}:
        return None
    if raw.get("lastTelemetryState") not in {None, "fresh", "stale", "invalid", "unknown", "no_current_fix"}:
        return None
    for key in ("serviceDate", "assignmentTargetHash", "journeyId", "outlookStatusReason", "exitReason"):
        if raw.get(key) is not None and (not isinstance(raw[key], str) or not raw[key]):
            return None
    if raw.get("exitReason") not in EXIT_REASONS | {None}:
        return None
    for key in ("startedAt", "updatedAt"):
        if _parse(raw.get(key)) is None:
            return None
    for key in ("lastSuccessfulApiAt", "lastSuccessfulCollectionAt", "lastSuccessfulUnattendedAt", "lastLiveGpsAt", "lastObservedGpsFixAt", "lastObservedGpsReceivedAt", "trafficNextAllowedAt"):
        if raw.get(key) is not None and _parse(raw[key]) is None:
            return None
    counters = (
        "apiResponses", "noLiveResponses", "liveGpsResponses", "samplesLogged",
        "transientFailures", "notificationsAttempted", "notificationsDelivered",
        "trafficRequests", "trafficResponses", "trafficConsecutiveFailures",
        "identityAnomalies", "predictionBlockedCount",
    )
    if any(not isinstance(raw.get(key), int) or isinstance(raw.get(key), bool) or raw[key] < 0 for key in counters):
        return None
    if raw["notificationsDelivered"] > raw["notificationsAttempted"] or raw["trafficResponses"] > raw["trafficRequests"]:
        return None
    if not isinstance(raw.get("arrivalConfirmed"), bool):
        return None
    if any(not isinstance(raw.get(key), dict) for key in ("thresholdState", "issuanceState", "requestBudget")):
        return None
    if "routeStageState" in raw and not isinstance(raw.get("routeStageState"), dict):
        return None
    if "trafficSchedulerState" in raw and not isinstance(raw.get("trafficSchedulerState"), dict):
        return None
    if "trafficChainState" in raw and not isinstance(raw.get("trafficChainState"), dict):
        return None
    if "directTrafficCache" in raw and not isinstance(raw.get("directTrafficCache"), dict):
        return None
    if "routeTrafficState" in raw and not isinstance(raw.get("routeTrafficState"), dict):
        return None
    budget = raw["requestBudget"]
    if not _valid_counter(budget.get("attempts")) or not _valid_counter(budget.get("maxAttempts")) or not _valid_counter(budget.get("consecutiveFailures")) or budget["maxAttempts"] > 1000:
        return None
    for key in ("lastAttemptAt", "nextAllowedAt"):
        if budget.get(key) is not None and _parse(budget[key]) is None:
            return None
    return raw


def read_run_state(path: Path) -> Optional[Dict[str, Any]]:
    path = Path(path).expanduser()
    if not _private_regular_file(path):
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return _validate_state(raw) if isinstance(raw, dict) else None


class CollectorLeaseUnavailable(RuntimeError):
    pass


class CollectorLease:
    def __init__(self, state_path: Path):
        state_path = Path(state_path).expanduser()
        self.path = state_path.with_name(f"{state_path.name}.lock")
        self._descriptor: Optional[int] = None

    def acquire(self) -> None:
        if self._descriptor is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.parent.chmod(0o700)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self.path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("Collector lease path is not a regular file.")
            os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            raise CollectorLeaseUnavailable("Another collector already holds this state-file lease.") from None
        except Exception:
            os.close(descriptor)
            raise
        self._descriptor = descriptor

    def release(self) -> None:
        if self._descriptor is None:
            return
        descriptor, self._descriptor = self._descriptor, None
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    def __enter__(self) -> "CollectorLease":
        self.acquire(); return self

    def __exit__(self, *args: object) -> None:
        self.release()


class CollectorRunState:
    def __init__(self, path: Path, *, now: Callable[[], str] = _now_iso, journey_id: Optional[str] = None, service_date: Optional[str] = None, direction: Optional[str] = None, assignment_target_hash: Optional[str] = None, observe_through_school: bool = False):
        self.observe_through_school = observe_through_school
        self.path = Path(path).expanduser()
        self._now = now
        self._started = False
        self._state: Dict[str, Any] = {}
        self.journey_id = journey_id
        self.service_date = service_date
        self.direction = direction
        self.assignment_target_hash = assignment_target_hash

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try: self.path.parent.chmod(0o700)
        except OSError: pass
        temporary: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, prefix=f".{self.path.name}.", delete=False) as handle:
                temporary = Path(handle.name)
                os.fchmod(handle.fileno(), 0o600)
                serialized = dict(self._state)
                # Keep untouched legacy state files byte-compatible and avoid
                # adding an empty route-stage marker until stage evidence is
                # actually available.
                if not serialized.get("routeStageState"):
                    serialized.pop("routeStageState", None)
                if not serialized.get("trafficSchedulerState"):
                    serialized.pop("trafficSchedulerState", None)
                if not serialized.get("trafficChainState"):
                    serialized.pop("trafficChainState", None)
                if not serialized.get("routeTrafficState"):
                    serialized.pop("routeTrafficState", None)
                json.dump(serialized, handle, separators=(",", ":"), sort_keys=True)
                handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
            os.replace(temporary, self.path); self.path.chmod(0o600)
        finally:
            if temporary is not None: temporary.unlink(missing_ok=True)

    def current_state(self) -> Optional[Dict[str, Any]]:
        """Return a detached, read-only snapshot for runtime consumers."""
        state = self._state if self._started else read_run_state(self.path)
        if state is None:
            return None
        return json.loads(json.dumps(state))

    def _touch(self) -> str:
        stamp = self._now()
        if _parse(stamp) is None: raise ValueError("run-state clock must return an aware timestamp")
        self._state["updatedAt"] = stamp
        return stamp

    def _new_state(self, stamp: str, journey_id: str) -> Dict[str, Any]:
        return {"version": VERSION, "serviceDate": self.service_date, "direction": self.direction, "assignmentTargetHash": self.assignment_target_hash, "journeyId": journey_id, "phase": "starting", "startedAt": stamp, "updatedAt": stamp, "lastSuccessfulApiAt": None, "lastSuccessfulCollectionAt": None, "lastSuccessfulUnattendedAt": None, "lastLiveGpsAt": None, "lastObservedGpsFixAt": None, "lastObservedGpsReceivedAt": None, "lastTelemetryState": None, "apiResponses": 0, "noLiveResponses": 0, "liveGpsResponses": 0, "samplesLogged": 0, "transientFailures": 0, "notificationsAttempted": 0, "notificationsDelivered": 0, "trafficRequests": 0, "trafficResponses": 0, "trafficConsecutiveFailures": 0, "trafficNextAllowedAt": None, "arrivalConfirmed": False, "exitReason": None, "predictionState": "warming", "outlookStatusReason": None, "identityAnomalies": 0, "predictionBlockedCount": 0, "thresholdState": {}, "issuanceState": {}, "requestBudget": _new_request_budget(), "routeStageState": {}, "trafficSchedulerState": {}, "trafficChainState": {}, "routeTrafficState": {}}

    def _resume_candidate(self) -> Optional[Dict[str, Any]]:
        prior = read_run_state(self.path)
        if prior is None: return None
        morning_tail = bool(self.observe_through_school and self.direction == "toSchool"
                            and prior.get("arrivalConfirmed"))
        if prior.get("arrivalConfirmed") and not morning_tail: return None
        planning = prior.get("phase") == "planning"
        active = prior.get("phase") in ACTIVE_PHASES or planning or morning_tail
        # A startup timeout before any response has not established a usable
        # collector run.  Keep its original window clock on the next attempt,
        # but do not revive a timed-out run after it has collected evidence.
        startup_retry = (
            prior.get("exitReason") == "startup_timeout"
            and all(prior.get(key) == 0 for key in ("apiResponses", "liveGpsResponses", "samplesLogged"))
        )
        retryable = prior.get("exitReason") in RETRYABLE_EXIT_REASONS or startup_retry
        if not active and not retryable: return None
        if prior.get("serviceDate") != self.service_date or prior.get("direction") != self.direction: return None
        # Authentication/selection may precede knowledge of the opaque target
        # hash.  Preserve a same-date, same-direction active run provisionally;
        # bind_identity performs the exact assignment/target comparison before
        # any evidence is reused.
        if self.assignment_target_hash is not None and prior.get("assignmentTargetHash") != self.assignment_target_hash: return None
        now, updated = _parse(self._now()), _parse(prior.get("updatedAt"))
        max_age = 86400 if planning or morning_tail or startup_retry else 7200 if retryable else 600
        if now is None or updated is None or not 0 <= (now - updated).total_seconds() <= max_age: return None
        return prior

    def start(self, journey_id: Optional[str] = None, *, service_date: Optional[str] = None, direction: Optional[str] = None, assignment_target_hash: Optional[str] = None, resume: bool = True) -> str:
        if service_date is not None: self.service_date = service_date
        if direction is not None: self.direction = direction
        if assignment_target_hash is not None: self.assignment_target_hash = assignment_target_hash
        if self.direction not in {None, "toSchool", "fromSchool"}: raise ValueError("direction must be toSchool or fromSchool")
        stamp = self._now()
        prior = self._resume_candidate() if resume and journey_id is None else None
        if prior is not None:
            if prior.get("phase") == "planning":
                # Traffic planning is not collector runtime. Start the bounded
                # collection clock now while preserving exact journey/budget/cache.
                prior["startedAt"] = stamp
            self._state = dict(prior); self._state["phase"] = "starting"; self._state["exitReason"] = None; self.journey_id = str(prior["journeyId"]); self._started = True; self._touch(); self._write(); return self.journey_id
        # An offline/restarted collector must not regain the same scoped-day
        # provider budget merely because its motion evidence was too old to resume.
        previous = read_run_state(self.path) if resume else None
        self.journey_id = journey_id or self.journey_id or str(uuid.uuid4())
        self._state = self._new_state(stamp, self.journey_id)
        if previous is not None and previous.get("direction") == self.direction:
            previous_success = _parse(previous.get("lastSuccessfulCollectionAt")) or _parse(previous.get("lastSuccessfulApiAt"))
            current = _parse(stamp)
            if previous_success is not None and current is not None and previous_success <= current:
                self._state["lastSuccessfulCollectionAt"] = previous_success.isoformat(timespec="seconds")
            unattended = _parse(previous.get("lastSuccessfulUnattendedAt"))
            if unattended is None:
                api_at = _parse(previous.get("lastSuccessfulApiAt"))
                previous_started = _parse(previous.get("startedAt"))
                previous_updated = _parse(previous.get("updatedAt"))
                if (previous.get("phase") in {"completed", "timed_out"}
                    and previous.get("exitReason") in UNATTENDED_SUCCESS_EXIT_REASONS
                    and _valid_counter(previous.get("apiResponses")) and previous.get("apiResponses", 0) > 0
                    and api_at is not None and previous_started is not None and previous_updated is not None
                    and previous_started <= api_at <= previous_updated):
                    unattended = api_at
            previous_updated = _parse(previous.get("updatedAt"))
            if (unattended is not None and current is not None and unattended <= current
                and previous_updated is not None and unattended <= previous_updated):
                self._state["lastSuccessfulUnattendedAt"] = unattended.isoformat(timespec="seconds")
        if (previous is not None and previous.get("assignmentTargetHash") is not None
                and (previous.get("serviceDate"), previous.get("direction")) ==
                    (self.service_date, self.direction)
                and self.assignment_target_hash in {None, previous.get("assignmentTargetHash")}):
            self._state["assignmentTargetHash"] = previous["assignmentTargetHash"]
            for key in ("requestBudget", "trafficRequests", "trafficResponses",
                        "trafficConsecutiveFailures", "trafficNextAllowedAt"):
                self._state[key] = previous[key]
        self._started = True; self._write(); return self.journey_id

    def start_planning(self, *, journey_id: str, service_date: str, direction: str,
                       assignment_target_hash: str) -> Optional[str]:
        """Own the ordinary collector state only before a collector has claimed it.

        Call under its CollectorLease. This never records successful API/GPS
        health; the collector can later resume the same exact planning journey.
        """
        prior = read_run_state(self.path)
        if prior and prior.get("serviceDate") == service_date:
            if ((prior.get("phase") != "planning" and prior.get("exitReason") != "one_shot") or prior.get("arrivalConfirmed")
                    or prior.get("direction") != direction
                    or prior.get("assignmentTargetHash") != assignment_target_hash):
                return None
        self.service_date, self.direction = service_date, direction
        self.assignment_target_hash = assignment_target_hash
        if prior and prior.get("serviceDate") == service_date:
            self._state = prior
            self.journey_id = str(prior["journeyId"])
            self._started = True
        else:
            self.start(journey_id=journey_id)
        self._state["phase"] = "planning"
        self._state["exitReason"] = None
        self._touch(); self._write()
        return self.journey_id

    def bind_identity(self, *, service_date: str, direction: str, assignment_target_hash: str) -> str:
        """Bind a pre-authentication v5 run to the selected authorized trip."""
        if not self._started:
            return self.start(service_date=service_date, direction=direction, assignment_target_hash=assignment_target_hash)
        if (
            self._state.get("serviceDate") not in {None, service_date}
            or self._state.get("direction") not in {None, direction}
            or (
                self._state.get("assignmentTargetHash") is not None
                and self._state.get("assignmentTargetHash") != assignment_target_hash
            )
        ):
            return self.start(journey_id=str(uuid.uuid4()), service_date=service_date, direction=direction, assignment_target_hash=assignment_target_hash, resume=False)
        self.service_date, self.direction, self.assignment_target_hash = service_date, direction, assignment_target_hash
        self._state["serviceDate"] = service_date; self._state["direction"] = direction; self._state["assignmentTargetHash"] = assignment_target_hash
        self._touch(); self._write()
        return str(self._state["journeyId"])

    def adopt_active(self, *, service_date: str, direction: str, assignment_target_hash: str, max_age_seconds: float = float(NORMAL_HEARTBEAT_AGE_SECONDS)) -> Optional[str]:
        prior = read_run_state(self.path); now, updated = _parse(self._now()), _parse(prior.get("updatedAt")) if prior else None
        if not prior or prior.get("phase") not in ACTIVE_PHASES or prior.get("arrivalConfirmed") or prior.get("serviceDate") != service_date or prior.get("direction") != direction or prior.get("assignmentTargetHash") != assignment_target_hash or now is None or updated is None: return None
        age = (now - updated).total_seconds()
        return str(prior["journeyId"]) if 0 <= age <= max_age_seconds else None

    def reset_prediction_state(self, reason: Optional[str] = None) -> None:
        if not self._started: return
        # Prediction eligibility is derived state.  Journey accounting and
        # issuance/crossing history are durable guards and must survive a
        # quarantine/recovery cycle within the same journey.
        self._state["predictionState"] = "blocked" if reason else "warming"
        self._state["outlookStatusReason"] = reason
        self._touch(); self._write()

    def set_prediction(self, state: str, reason: Optional[str] = None) -> None:
        if not self._started or state not in PREDICTION_STATES: return
        self._state["predictionState"] = state; self._state["outlookStatusReason"] = reason
        if state == "blocked": self._state["predictionBlockedCount"] += 1
        self._touch(); self._write()

    def record_identity_anomaly(self) -> None:
        if self._started: self._state["identityAnomalies"] += 1; self._touch(); self._write()
    def record_transient_failure(self, stage: str) -> None:
        if self._started: _ = stage; self._state["transientFailures"] += 1; self._touch(); self._write()
    def record_api_response(self, *, has_live: bool, observed_fix_at: Optional[str] = None, telemetry_state: Optional[str] = None) -> None:
        if not self._started:
            return
        stamp = self._touch()
        received_at = _parse(stamp)
        self._state["phase"] = "tracking"
        self._state["lastSuccessfulApiAt"] = stamp
        self._state["lastSuccessfulCollectionAt"] = stamp
        self._state["apiResponses"] += 1
        self._state["lastTelemetryState"] = (
            telemetry_state
            if telemetry_state in {"fresh", "stale", "invalid", "unknown", "no_current_fix"}
            else ("fresh" if has_live else "no_current_fix")
        )
        fix = _parse(observed_fix_at)
        if fix is not None and received_at is not None and fix <= received_at:
            self._state["lastObservedGpsFixAt"] = fix.isoformat(timespec="seconds")
            self._state["lastObservedGpsReceivedAt"] = stamp
        if has_live:
            self._state["liveGpsResponses"] += 1
            self._state["lastLiveGpsAt"] = stamp
        else:
            self._state["noLiveResponses"] += 1
        self._write()
    def record_sample(self, *, arrival_confirmed: bool) -> None:
        if not self._started: return
        self._state["samplesLogged"] += 1; self._state["arrivalConfirmed"] = bool(self._state["arrivalConfirmed"] or arrival_confirmed); self._touch(); self._write()
    def record_arrival_confirmation(self) -> None:
        if self._started: self._state["arrivalConfirmed"] = True; self._touch(); self._write()
    def record_notification(self, *, delivered: bool) -> None:
        if not self._started: return
        self._state["notificationsAttempted"] += 1
        if delivered: self._state["notificationsDelivered"] += 1
        self._touch(); self._write()
    def configure_direct_traffic_budget(self, *, interval_seconds: float, max_attempts: int) -> Optional[str]:
        if not self._started:
            return None
        budget = self._state["requestBudget"]
        budget["maxAttempts"] = max_attempts
        last = _parse(budget.get("lastAttemptAt"))
        if last is not None and budget.get("consecutiveFailures", 0) == 0:
            deadline = (last + dt.timedelta(seconds=interval_seconds)).isoformat(timespec="seconds")
            current = _parse(budget.get("nextAllowedAt"))
            if current is None or (current - last).total_seconds() <= 720 and _parse(deadline) < current:
                budget["nextAllowedAt"] = deadline
                self._state["trafficNextAllowedAt"] = deadline
        self._touch(); self._write()
        return budget.get("nextAllowedAt")

    def configure_route_traffic_budget(self, *, profile: str, interval_seconds: float,
                                       max_attempts: int, upstream_reserve: int,
                                       enabled: bool) -> None:
        """Reflect the route controller's actual limits without renewing its budget.

        Profiled route acquisition already enforces these limits independently.
        Reconcile only its descriptive metadata; spent attempts, failure backoff,
        provider clocks, and cached evidence must survive startup unchanged.
        """
        if not self._started:
            return
        if (profile not in {"disabled", "constrained", "leg-traffic-v1"}
                or not _valid_counter(max_attempts) or not 1 <= max_attempts <= 48
                or not _valid_counter(upstream_reserve) or upstream_reserve > 48
                or not isinstance(enabled, bool)
                or not 60 <= float(interval_seconds) < float("inf")):
            raise ValueError("route traffic budget configuration is invalid")
        metadata = {"profile": profile, "enabled": enabled,
                    "cadenceSeconds": float(interval_seconds),
                    "maxAttempts": max_attempts, "upstreamReserve": upstream_reserve}
        budget = self._state["requestBudget"]
        if all(budget.get(key) == value for key, value in metadata.items()):
            return
        budget.update(metadata)
        self._write()

    def record_traffic_phase(self, phase: str, stage: str, route_variant: str = "") -> None:
        if not self._started:
            return
        budget = self._state["requestBudget"]
        if budget.get("phase") == phase and budget.get("stage") == stage and budget.get("routeVariant") == route_variant:
            return
        budget["phase"] = phase
        budget["stage"] = stage
        budget["routeVariant"] = route_variant
        self._touch(); self._write()

    def record_direct_traffic_cache(self, snapshot: Dict[str, Any], source_progress: Optional[float], route_variant: str = "") -> None:
        if not self._started:
            return
        self._state["directTrafficCache"] = {"snapshot": dict(snapshot), "sourceProgressMiles": source_progress, "routeVariant": route_variant}
        self._touch(); self._write()

    def record_traffic_request(self, *, succeeded: bool, request_at: Optional[str] = None, interval_seconds: float = 360.0) -> None:
        if not self._started: return
        stamp = request_at or self._now()
        self._state["requestBudget"]["lastAttemptAt"] = stamp
        self._state["trafficRequests"] += 1; self._state["requestBudget"]["attempts"] += 1
        if succeeded: self._state["trafficResponses"] += 1; self._state["trafficConsecutiveFailures"] = 0; self._state["requestBudget"]["consecutiveFailures"] = 0
        else: self._state["trafficConsecutiveFailures"] += 1; self._state["requestBudget"]["consecutiveFailures"] += 1
        base = _parse(stamp)
        if base is not None:
            delay = max(interval_seconds, min(1440, interval_seconds * (2 ** min(max(0, self._state["trafficConsecutiveFailures"] - 1), 2))))
            next_allowed = (base + dt.timedelta(seconds=delay)).isoformat(timespec="seconds")
            self._state["trafficNextAllowedAt"] = next_allowed
            self._state["requestBudget"]["nextAllowedAt"] = next_allowed
        if request_at:
            self._touch()
        else:
            self._state["updatedAt"] = stamp
        self._write()
    def complete_reserved_route_request(self, *, request_at: str, succeeded: bool, interval_seconds: float) -> None:
        """Finish a pre-counted external request without consuming it twice."""
        if not self._started or self._state.get("requestBudget", {}).get("lastAttemptAt") != request_at:
            return
        if succeeded:
            self._state["trafficResponses"] += 1
            self._state["trafficConsecutiveFailures"] = 0
            self._state["requestBudget"]["consecutiveFailures"] = 0
            parsed = _parse(request_at)
            if parsed is not None:
                next_allowed = (parsed + dt.timedelta(seconds=max(60.0, interval_seconds))).isoformat(timespec="seconds")
                self._state["trafficNextAllowedAt"] = next_allowed
                self._state["requestBudget"]["nextAllowedAt"] = next_allowed
        self._touch(); self._write()
    def set_threshold_state(self, value: Dict[str, Any]) -> None:
        if self._started and isinstance(value, dict): self._state["thresholdState"] = dict(value); self._touch(); self._write()
    def set_issuance_state(self, value: Dict[str, Any]) -> None:
        if self._started and isinstance(value, dict): self._state["issuanceState"] = dict(value); self._touch(); self._write()

    def route_stage_state(self) -> Dict[str, Any]:
        """Return a detached route-stage/hysteresis snapshot."""
        value = self._state.get("routeStageState", {}) if self._started else (read_run_state(self.path) or {}).get("routeStageState", {})
        return json.loads(json.dumps(value)) if isinstance(value, dict) else {}

    def set_route_stage_state(self, value: Dict[str, Any]) -> None:
        """Persist bounded, coordinate-free online stage state.

        Coordinates are intentionally rejected here.  Episode centers are
        private runtime evidence and must stay in the in-memory geometry
        tracker; the persisted state carries only its opaque stop identity and
        transition clocks/counters.
        """
        if not self._started or not isinstance(value, dict):
            return
        allowed = {
            "identityHash", "modelVersion", "stage", "stopKey", "stopOrdinal",
            "enteredAt", "lastDistinctFixAt", "outsideFixCount",
            "departureAt", "evidenceKind", "invalidationReason", "current",
            "insideFixCount", "transitionKey", "remainingStops",
            "remainingOccurrenceSuffix",
        }
        clean = {str(key): value[key] for key in allowed if key in value}
        if any(isinstance(item, (dict, list, tuple)) and len(json.dumps(item)) > 4096 for item in clean.values()):
            return
        if "outsideFixCount" in clean and not _valid_counter(clean["outsideFixCount"]):
            return
        if "insideFixCount" in clean and not _valid_counter(clean["insideFixCount"]):
            return
        self._state["routeStageState"] = clean
        self._touch(); self._write()

    def route_traffic_state(self) -> Dict[str, Any]:
        """Return detached owner-only ordered-route restart evidence."""
        value = self._state.get("routeTrafficState", {}) if self._started else (read_run_state(self.path) or {}).get("routeTrafficState", {})
        return json.loads(json.dumps(value)) if isinstance(value, dict) else {}

    def set_route_traffic_state(self, value: Dict[str, Any]) -> None:
        if not self._started or not isinstance(value, dict):
            return
        def contains_geometry(item: Any) -> bool:
            if isinstance(item, dict):
                return any(any(term in str(key).lower() for term in
                           ("latitude", "longitude", "polyline", "coordinates"))
                           or contains_geometry(child) for key, child in item.items())
            if isinstance(item, (list, tuple)):
                return any(contains_geometry(child) for child in item)
            return False
        checked = json.loads(json.dumps(value))
        evidence = checked.get("evidence")
        if isinstance(evidence, dict) and "private_geometry" in evidence:
            # Only a fully validated provider-evidence block may retain the
            # original private source and road shape. Arbitrary geometry keys
            # anywhere else are still rejected and never reach public output.
            try:
                from stoptime.route_traffic import RouteTrafficEvidence, RouteWaypoint
                private = evidence["private_geometry"]
                coordinates = private["waypoint_coordinates"]
                identifiers = evidence["waypoint_ids"]
                if len(coordinates) != len(identifiers):
                    return
                expected = tuple(RouteWaypoint(identifier, point[0], point[1],
                                  evidence["origin_kind"] if index == 0 else "fixed_stop")
                                 for index, (identifier, point) in enumerate(zip(identifiers, coordinates)))
                RouteTrafficEvidence.from_state(evidence, expected)
                del evidence["private_geometry"]
            except (IndexError, KeyError, TypeError, ValueError):
                return
        # Match structural keys, not values: the safe scalar mapping method
        # 'polyline_circle_intersection' is not an encoded provider polyline.
        if contains_geometry(checked) or len(json.dumps(value)) > 65536:
            return
        self._state["routeTrafficState"] = json.loads(json.dumps(value))
        self._touch(); self._write()

    def finish(self, reason: str) -> None:
        if not self._started:
            return
        normalized = reason if reason in EXIT_REASONS else "fatal_error"
        self._state["phase"] = "completed" if normalized in {"arrival_confirmed", "school_arrival_confirmed", "one_shot", "no_service", "schedule_skip"} else "timed_out"
        self._state["exitReason"] = normalized
        finished_at = _parse(self._touch())
        api_at = _parse(self._state.get("lastSuccessfulApiAt"))
        started_at = _parse(self._state.get("startedAt"))
        if (normalized in UNATTENDED_SUCCESS_EXIT_REASONS and self._state.get("apiResponses", 0) > 0
            and api_at is not None and started_at is not None and finished_at is not None
            and started_at <= api_at <= finished_at):
            self._state["lastSuccessfulUnattendedAt"] = self._state["lastSuccessfulApiAt"]
        self._write(); self._archive()
    def _archive(self) -> None:
        original = self.path
        try: self.path = original.parent / "runs" / f"{original.stem}-{uuid.uuid4().hex}.json"; self._write()
        finally: self.path = original
    def fail(self, reason: str = "fatal_error") -> None:
        if self._started:
            normalized = reason if reason in {"fatal_error", "credentials_unavailable"} else "fatal_error"
            self._state["phase"] = "failed"; self._state["exitReason"] = normalized; self._touch(); self._write(); self._archive()
