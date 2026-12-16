#!/usr/bin/env python3
"""Bounded read-only observation of a previously verified vehicle.

This projection is deliberately separate from trip assignment, ETA, arrival,
journal, run-state, and event collection.  It can report current distance to a
previously verified target while explicitly leaving assignment unconfirmed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from stoptime.household import zone
import stoptime.tracker as tracker
from stoptime.credentials import keychain_get_password, read_password_file
from stoptime.data_source import configured_data_source_name, load_data_source
from stoptime.errors import DataSourceError, is_retryable_source_error
from stoptime.telemetry import MAX_FRESH_FIX_AGE_SECONDS, parse_server_time

MAX_WATCH_SECONDS = 24 * 60 * 60
MAX_VERIFICATION_AGE_SECONDS = 7 * 24 * 60 * 60
CONFIG_FIELDS = {
    "schemaVersion", "serviceDate", "direction", "expiresAt", "email",
    "student", "passwordFile", "bus_id", "verifiedAt", "scopeHash", "target",
}
PROJECTION_FIELDS = {
    "schemaVersion", "serviceDate", "direction", "mode", "assignmentConfirmed",
    "assignmentVerifiedAt", "updatedAt", "sourceFixAt", "expiresAt",
    "gpsAgeSeconds", "straightLineMiles", "state", "reason",
}
PROVENANCE_FIELDS = {
    "schemaVersion", "direction", "verifiedAt", "expiresAt", "accountEmail",
    "studentSelector", "student_id", "scopeHash",
    "bus_id", "target", "targetTime", "origin", "tripType", "route_label",
    "run_label", "trip_id", "busLabel", "assignmentTargetHash",
}
POLICY_FIELDS = {"schemaVersion", "mode", "directions"}
MARKER_REASONS = {
    "assignment_unconfirmed", "provenance_unavailable", "assignment_changed",
    "vehicle_identity_unconfirmed", "gps_not_fresh", "no_live_vehicle",
    "authenticated_observation_failed", "expired_config", "invalid_live_coordinates",
    "normal_assignment_restored", "no_service",
}


class RecoveryError(ValueError):
    """Sanitized recovery configuration or observation failure."""


def _aware(value: Any, field: str) -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise RecoveryError(f"invalid_{field}")
    parsed = parse_server_time(value)
    # parse_server_time interprets naive provider timestamps as UTC; config
    # timestamps must explicitly carry an offset.
    try:
        raw = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise RecoveryError(f"invalid_{field}") from None
    if raw.tzinfo is None or raw.utcoffset() is None or parsed is None:
        raise RecoveryError(f"invalid_{field}")
    return parsed.astimezone(dt.timezone.utc)


def _safe_regular_private(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError:
        raise RecoveryError("unavailable_config") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}):
        raise RecoveryError("unsafe_config")
    return info


def _coordinate(value: Any, limit: float, field: str) -> float:
    if isinstance(value, bool):
        raise RecoveryError(f"invalid_{field}")
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise RecoveryError(f"invalid_{field}") from None
    if not math.isfinite(result) or not -limit <= result <= limit:
        raise RecoveryError(f"invalid_{field}")
    return result


def validate_config(data: Any, *, now: Optional[dt.datetime] = None) -> dict[str, Any]:
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    if not isinstance(data, dict) or set(data) != CONFIG_FIELDS or data.get("schemaVersion") != 1:
        raise RecoveryError("invalid_config_schema")
    service_date = data.get("serviceDate")
    if not isinstance(service_date, str):
        raise RecoveryError("invalid_service_date")
    try:
        parsed_date = dt.date.fromisoformat(service_date)
    except ValueError:
        raise RecoveryError("invalid_service_date") from None
    if parsed_date.isoformat() != service_date or parsed_date != now.astimezone(zone()).date():
        raise RecoveryError("wrong_service_date")
    if data.get("direction") not in {"toSchool", "fromSchool"}:
        raise RecoveryError("invalid_direction")
    for field in ("email", "student", "passwordFile", "bus_id", "scopeHash"):
        if not isinstance(data.get(field), str) or not data[field].strip():
            raise RecoveryError(f"invalid_{field}")
    password_path = Path(data["passwordFile"])
    if not password_path.is_absolute():
        raise RecoveryError("invalid_password_file")
    verified = _aware(data.get("verifiedAt"), "verified_at")
    if verified > now or (now - verified).total_seconds() > MAX_VERIFICATION_AGE_SECONDS:
        raise RecoveryError("stale_verification")
    expires = _aware(data.get("expiresAt"), "expires_at")
    if expires <= now or expires.astimezone(zone()).date() != parsed_date:
        raise RecoveryError("expired_config")
    target = data.get("target")
    if not isinstance(target, dict) or set(target) != {"latitude", "longitude"}:
        raise RecoveryError("invalid_target")
    normalized = dict(data)
    normalized["verifiedAtUtc"] = verified
    normalized["expiresAtUtc"] = expires
    normalized["target"] = {
        "latitude": _coordinate(target.get("latitude"), 90, "target"),
        "longitude": _coordinate(target.get("longitude"), 180, "target"),
    }
    return normalized


def read_config(path: str | Path, *, now: Optional[dt.datetime] = None) -> dict[str, Any]:
    candidate = Path(path)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(candidate, flags)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
                or info.st_size > 64 * 1024):
            os.close(fd)
            raise RecoveryError("unsafe_config")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except RecoveryError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise RecoveryError("invalid_config") from None
    return validate_config(raw, now=now)


def _unavailable(config: Mapping[str, Any], now: dt.datetime, reason: str) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "serviceDate": config.get("serviceDate"),
        "direction": config.get("direction"),
        "mode": "verified_vehicle_recovery",
        "assignmentConfirmed": False,
        "assignmentVerifiedAt": config.get("verifiedAt"),
        "updatedAt": now.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
        "sourceFixAt": None,
        "expiresAt": min(config.get("expiresAtUtc", now), now).isoformat(timespec="seconds"),
        "gpsAgeSeconds": None,
        "straightLineMiles": None,
        "state": "unavailable",
        "reason": reason,
    }


def _make_trip(config: Mapping[str, Any]) -> dict[str, Any]:
    target = config["target"]
    stop = {"latitude": target["latitude"], "longitude": target["longitude"]}
    return {
        "direction": "to_school" if config["direction"] == "toSchool" else "from_school",
        "bus": {"bus_id": config["bus_id"]},
        "family_stop": stop,
        "school_stop": {},
    }


def _recovery_account_context(email: str, password: str, student_selector: str,
                              *, debug: bool = False) -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
    """Authenticate and select a current approved student; tolerate transient trips outages."""
    client = load_data_source(configured_data_source_name(), email, password, debug=debug)
    client.sign_in()
    student = tracker.choose_student(client.get_students(), student_selector)
    try:
        trips = client.get_trips(student)
    except DataSourceError as exc:
        if not is_retryable_source_error(exc):
            raise
        trips = []
    return client, student, trips


def _current_assignment_conflicts(config: Mapping[str, Any], trips: Any) -> bool:
    """Return true only when today's matching direction contradicts prior scope."""
    if not isinstance(trips, list) or not trips:
        return False
    expected_direction = "toschool" if config["direction"] == "toSchool" else "fromschool"
    expected_vehicle = str(config["bus_id"]).strip().casefold()
    expected_target = config["target"]
    for trip in trips:
        if not isinstance(trip, dict):
            continue
        trip_type = "".join(character for character in str(trip.get("direction") or "").casefold()
                             if character.isalnum())
        if trip_type != expected_direction:
            continue
        vehicle = trip.get("bus") if isinstance(trip.get("bus"), dict) else {}
        current_vehicle = str(vehicle.get("bus_id") or "").strip()
        if current_vehicle and current_vehicle.casefold() != expected_vehicle:
            return True
        target = tracker._trip_target_stop(trip)
        lat = tracker.as_coordinate(target.get("latitude"), latitude=True)
        lon = tracker.as_coordinate(target.get("longitude"), latitude=False)
        if lat is not None and lon is not None and (lat != expected_target["latitude"] or lon != expected_target["longitude"]):
            return True
    return False


def _live_observation(config: Mapping[str, Any], now: dt.datetime,
                      context_loader: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    initial_now = now or dt.datetime.now(dt.timezone.utc)
    loader = context_loader or _recovery_account_context
    password = read_password_file(Path(config["passwordFile"]))
    client, student, current_trips = loader(
        config["email"], password, config["student"], debug=False,
    )
    # account_context selects only a currently approved student. It also
    # authenticates afresh even when today's trip list is empty.
    if _current_assignment_conflicts(config, current_trips):
        return _unavailable(config, initial_now, "assignment_changed")
    live = client.get_live_bus(student, _make_trip(config))
    # With a real clock, freshness is measured when the provider call returns,
    # not before account discovery, authentication, and the network request.
    received_at = dt.datetime.now(dt.timezone.utc) if now is None else now.astimezone(dt.timezone.utc)
    if config["expiresAtUtc"] <= received_at:
        return _unavailable(config, received_at, "expired_config")
    if not isinstance(live, dict):
        return _unavailable(config, received_at, "no_live_vehicle")
    identity = live.get("_vehicle_identity")
    if not isinstance(identity, dict) or identity.get("state") != "matched":
        return _unavailable(config, received_at, "vehicle_identity_unconfirmed")
    sample = tracker.build_sample(_make_trip(config), live)
    if sample.get("telemetryState") != "fresh":
        return _unavailable(config, received_at, "gps_not_fresh")
    fix_at = parse_server_time(sample.get("gpsLastUpdate"))
    if fix_at is None or fix_at > received_at or (received_at - fix_at).total_seconds() > MAX_FRESH_FIX_AGE_SECONDS:
        return _unavailable(config, received_at, "gps_not_fresh")
    distance = sample.get("straightLineMiles")
    age = (received_at - fix_at).total_seconds()
    if isinstance(distance, bool) or not isinstance(distance, (int, float)) or not math.isfinite(float(distance)) or distance < 0:
        return _unavailable(config, received_at, "invalid_live_coordinates")
    if not math.isfinite(age) or age < 0:
        return _unavailable(config, received_at, "gps_not_fresh")
    expires = min(config["expiresAtUtc"], fix_at + dt.timedelta(seconds=MAX_FRESH_FIX_AGE_SECONDS))
    return {
        "schemaVersion": 1,
        "serviceDate": config["serviceDate"],
        "direction": config["direction"],
        "mode": "verified_vehicle_recovery",
        "assignmentConfirmed": False,
        "assignmentVerifiedAt": config["verifiedAt"],
        "updatedAt": received_at.isoformat(timespec="seconds"),
        "sourceFixAt": fix_at.isoformat(timespec="seconds"),
        "expiresAt": expires.isoformat(timespec="seconds"),
        "gpsAgeSeconds": round(age, 1),
        "straightLineMiles": round(float(distance), 3),
        "state": "fresh",
        "reason": "assignment_unconfirmed",
    }


def observe(config: Mapping[str, Any], *, now: Optional[dt.datetime] = None,
            context_loader: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    try:
        checked = validate_config({k: config[k] for k in CONFIG_FIELDS}, now=current)
        return _live_observation(checked, current if now is not None else None, context_loader)
    except RecoveryError as exc:
        # Known validation reasons are safe to expose as machine-readable text.
        return _unavailable(config, current, str(exc))
    except Exception:
        # Network/API/client exceptions can contain identifiers or server data.
        return _unavailable(config, current, "authenticated_observation_failed")


def _atomic_private_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        _safe_regular_private(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _read_private_json(path: Path, *, limit: int = 64 * 1024) -> Any:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
                or info.st_size > limit):
            os.close(fd)
            raise RecoveryError("unsafe_private_file")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except RecoveryError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise RecoveryError("unavailable_private_file") from None


def _direction(value: Any) -> Optional[str]:
    canonical = tracker.canonical_direction(value)
    return canonical


def _record_path(data_dir: str | Path, direction: str) -> Path:
    return Path(data_dir) / f"verified-vehicle-{direction}.json"


def _projection_path(data_dir: str | Path, direction: str) -> Path:
    label = "morning" if direction == "toSchool" else "afternoon"
    return Path(data_dir) / f"{label}-vehicle-recovery.json"


def _day_expiry(now: dt.datetime, deadline: Optional[dt.datetime] = None) -> dt.datetime:
    local = now.astimezone(zone())
    end = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(), tzinfo=zone())
    expiry = end.astimezone(dt.timezone.utc)
    if deadline is not None:
        deadline_utc = _aware(deadline.isoformat(), "deadline") if isinstance(deadline, dt.datetime) else _aware(deadline, "deadline")
        expiry = min(expiry, deadline_utc)
    return expiry


def _selector_for(student: Mapping[str, Any], selector: Optional[str]) -> str:
    selected = str(selector or student.get("student_id") or "").strip()
    if not selected:
        raise RecoveryError("invalid_student_scope")
    return selected


def _student_scope(student: Mapping[str, Any], account_email: str,
                   student_selector: Optional[str]) -> dict[str, str]:
    if str(student.get("access") or "").casefold() != "granted":
        raise RecoveryError("student_not_approved")
    student_id = str(student.get("student_id") or "").strip()
    if not student_id or not account_email.strip():
        raise RecoveryError("invalid_student_scope")
    selector = _selector_for(student, student_selector)
    payload = json.dumps({
        "email": account_email.strip().casefold(), "selector": selector.casefold(),
        "student_id": student_id,
    }, sort_keys=True, separators=(",", ":"))
    import hashlib
    return {
        "accountEmail": account_email.strip(), "studentSelector": selector,
        "student_id": student_id,
        "scopeHash": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
    }


def _trip_provenance(trip: Mapping[str, Any]) -> dict[str, Any]:
    direction = _direction(trip.get("direction"))
    vehicle = trip.get("bus") if isinstance(trip.get("bus"), dict) else {}
    vehicle_id = str(vehicle.get("bus_id") or "").strip()
    target = tracker._trip_target_stop(dict(trip))
    origin = tracker._trip_origin_stop(dict(trip))
    if direction is None or not vehicle_id:
        raise RecoveryError("invalid_assignment")
    target_lat = tracker.as_coordinate(target.get("latitude"), latitude=True)
    target_lon = tracker.as_coordinate(target.get("longitude"), latitude=False)
    if target_lat is None or target_lon is None:
        raise RecoveryError("invalid_assignment_target")
    origin_lat = tracker.as_coordinate(origin.get("latitude"), latitude=True)
    origin_lon = tracker.as_coordinate(origin.get("longitude"), latitude=False)
    return {
        "direction": direction, "bus_id": vehicle_id,
        "target": {"latitude": target_lat, "longitude": target_lon},
        "targetTime": target.get("scheduled_time"),
        "origin": {"latitude": origin_lat, "longitude": origin_lon, "scheduled_time": origin.get("scheduled_time")},
        "tripType": str(trip.get("direction") or ""),
        "route_label": str(trip.get("route_label") or ""),
        "run_label": str(trip.get("run_label") or ""),
        "trip_id": str(trip.get("trip_id") or ""),
        "busLabel": str(vehicle.get("bus_label") or ""),
        "assignmentTargetHash": tracker.assignment_target_hash(dict(trip)),
    }


def _verified_sample_matches(sample: Mapping[str, Any], trip: Mapping[str, Any]) -> bool:
    try:
        provenance = _trip_provenance(trip)
        assigned = str(sample.get("assignedVehicleId") or "").strip()
        observed = str(sample.get("observedVehicleId") or sample.get("bus_id") or "").strip()
        if (str(sample.get("identityEvidenceState") or "").casefold() != "matched"
                or not assigned or not observed
                or assigned.casefold() != provenance["bus_id"].casefold()
                or observed.casefold() != provenance["bus_id"].casefold()):
            return False
        if (_direction(sample.get("tripType")) != provenance["direction"]
                or str(sample.get("route_label") or "") != provenance["route_label"]
                or str(sample.get("run_label") or "") != provenance["run_label"]):
            return False
        lat = tracker.as_coordinate(sample.get("targetLatitude"), latitude=True)
        lon = tracker.as_coordinate(sample.get("targetLongitude"), latitude=False)
        if lat != provenance["target"]["latitude"] or lon != provenance["target"]["longitude"]:
            return False
        if sample.get("targetStopTime") not in (None, "", provenance["targetTime"]):
            return False
        evidence_hash = sample.get("assignmentTargetHash")
        if evidence_hash not in (None, "", provenance["assignmentTargetHash"]):
            return False
        if str(sample.get("telemetryState") or "").casefold() != "fresh":
            return False
        observed_at = parse_server_time(sample.get("observedAt"))
        fix_at = parse_server_time(sample.get("gpsLastUpdate"))
        if observed_at is None or fix_at is None:
            return False
        sample_age = (observed_at - fix_at).total_seconds()
        return -30 <= sample_age <= MAX_FRESH_FIX_AGE_SECONDS
    except (RecoveryError, TypeError, ValueError):
        return False


def save_verified_provenance(data_dir: str | Path, student: Mapping[str, Any],
                             trip: Mapping[str, Any], sample: Mapping[str, Any],
                             verified_at: Any, *, account_email: str,
                             student_selector: Optional[str]) -> bool:
    """Persist verified assignment scope from a normal matched historical sample."""
    now = dt.datetime.now(dt.timezone.utc)
    try:
        verified = _aware(verified_at.isoformat() if isinstance(verified_at, dt.datetime) else verified_at,
                          "verified_at")
        if verified > now or (now - verified).total_seconds() > MAX_VERIFICATION_AGE_SECONDS:
            return False
        if not _verified_sample_matches(sample, trip):
            return False
        identity = _trip_provenance(trip)
        scope = _student_scope(student, account_email, student_selector)
        record = {"schemaVersion": 1, **identity, **scope,
                  "verifiedAt": verified.isoformat(timespec="seconds"),
                  "expiresAt": (verified + dt.timedelta(seconds=MAX_VERIFICATION_AGE_SECONDS)).isoformat(timespec="seconds")}
        _atomic_private_json(_record_path(data_dir, identity["direction"]), record)
        return True
    except (RecoveryError, OSError, TypeError, ValueError):
        return False


def seed_verified_assignment(data_dir: str | Path, client: Any, student: Mapping[str, Any],
                             trip: Mapping[str, Any], now: Optional[dt.datetime] = None, *,
                             live: Optional[Mapping[str, Any]] = None,
                             account_email: Optional[str] = None,
                             student_selector: Optional[str] = None) -> bool:
    """Save provenance after an ordinary matched, fresh live observation."""
    if not isinstance(live, Mapping) or not isinstance(live.get("_vehicle_identity"), dict):
        return False
    try:
        if live["_vehicle_identity"].get("state") != "matched":
            return False
        sample = tracker.build_sample(dict(trip), dict(live))
        if sample.get("telemetryState") != "fresh":
            return False
        observed = parse_server_time(sample.get("observedAt"))
        verified = (now or observed or dt.datetime.now(dt.timezone.utc))
        return save_verified_provenance(
            data_dir, student, trip, sample, verified,
            account_email=account_email or str(getattr(client, "email", "")),
            student_selector=student_selector,
        )
    except Exception:
        return False


def load_verified_provenance(data_dir: str | Path, direction: str,
                             student: Mapping[str, Any], *, account_email: str,
                             student_selector: Optional[str] = None,
                             now: Optional[dt.datetime] = None) -> Optional[dict[str, Any]]:
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    canonical = _direction(direction)
    if canonical is None:
        return None
    try:
        record = _read_private_json(_record_path(data_dir, canonical))
        if not isinstance(record, dict) or set(record) != PROVENANCE_FIELDS or record.get("schemaVersion") != 1:
            return None
        verified = _aware(record.get("verifiedAt"), "verified_at")
        expires = _aware(record.get("expiresAt"), "expires_at")
        if (not isinstance(record.get("target"), dict)
                or set(record["target"]) != {"latitude", "longitude"}
                or not isinstance(record.get("origin"), dict)
                or set(record["origin"]) != {"latitude", "longitude", "scheduled_time"}):
            return None
        scope = _student_scope(student, account_email, student_selector)
        identity = {key: record.get(key) for key in scope}
        if (record.get("direction") != canonical or verified > current
                or (current - verified).total_seconds() > MAX_VERIFICATION_AGE_SECONDS
                or expires <= current or expires > verified + dt.timedelta(seconds=MAX_VERIFICATION_AGE_SECONDS)
                or identity != scope):
            return None
        expected = _trip_provenance({
            "direction": record.get("tripType"), "route_label": record.get("route_label"),
            "run_label": record.get("run_label"), "trip_id": record.get("trip_id"),
            "bus": {"bus_id": record.get("bus_id"),
                    "bus_label": record.get("busLabel")},
            "family_stop": {**record["target"], "scheduled_time": record["targetTime"]},
            "school_stop": record["origin"],
        })
        if (record.get("assignmentTargetHash") != expected.get("assignmentTargetHash")
                or record.get("target") != expected.get("target")):
            return None
        return record
    except (RecoveryError, KeyError, TypeError, ValueError):
        return None


def _marker_value(direction: str, now: dt.datetime, expires: dt.datetime,
                  *, state: str, reason: str, verified_at: Optional[str] = None,
                  fix_at: Optional[dt.datetime] = None, age: Optional[float] = None,
                  distance: Optional[float] = None) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "serviceDate": now.astimezone(zone()).date().isoformat(),
        "direction": direction,
        "mode": "verified_vehicle_recovery",
        "assignmentConfirmed": False,
        "assignmentVerifiedAt": verified_at,
        "updatedAt": now.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
        "sourceFixAt": fix_at.isoformat(timespec="seconds") if fix_at else None,
        "expiresAt": expires.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
        "gpsAgeSeconds": round(age, 1) if age is not None else None,
        "straightLineMiles": round(distance, 3) if distance is not None else None,
        "state": state,
        "reason": reason,
    }


def mark_assignment_pending(data_dir: str | Path, direction: str,
                            deadline: Optional[dt.datetime] = None,
                            *, now: Optional[dt.datetime] = None) -> None:
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    canonical = _direction(direction)
    if canonical is None:
        raise RecoveryError("invalid_direction")
    expiry = _day_expiry(current, deadline)
    if expiry <= current:
        raise RecoveryError("expired_deadline")
    marker = _marker_value(canonical, current, expiry, state="unavailable",
                           reason="assignment_unconfirmed")
    _atomic_private_json(_projection_path(data_dir, canonical), marker)


def retire_projection(data_dir: str | Path, direction: str) -> None:
    canonical = _direction(direction)
    if canonical is None:
        raise RecoveryError("invalid_direction")
    path = _projection_path(data_dir, canonical)
    if path.exists() or path.is_symlink():
        _safe_regular_private(path)
        path.unlink()


def read_recovery_marker(path: str | Path, *, now: Optional[dt.datetime] = None) -> dict[str, Any]:
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    candidate = Path(path)
    value = _read_private_json(candidate)
    if (not isinstance(value, dict) or set(value) != PROJECTION_FIELDS
            or value.get("schemaVersion") != 1 or value.get("assignmentConfirmed") is not False
            or value.get("mode") != "verified_vehicle_recovery"):
        raise RecoveryError("invalid_projection")
    if value.get("serviceDate") != current.astimezone(zone()).date().isoformat():
        raise RecoveryError("wrong_service_date")
    if value.get("direction") not in {"toSchool", "fromSchool"}:
        raise RecoveryError("invalid_projection")
    expiry = _aware(value.get("expiresAt"), "expires_at")
    if expiry <= current or value.get("reason") not in MARKER_REASONS:
        raise RecoveryError("projection_unavailable")
    if expiry > _day_expiry(current):
        raise RecoveryError("invalid_projection")
    if value.get("state") == "fresh":
        return read_projection(candidate, now=current)
    if (value.get("state") != "unavailable" or value.get("sourceFixAt") is not None
            or value.get("gpsAgeSeconds") is not None or value.get("straightLineMiles") is not None):
        raise RecoveryError("invalid_projection")
    updated_at = _aware(value.get("updatedAt"), "updated_at")
    if updated_at > current or (current - updated_at).total_seconds() > 24 * 60 * 60:
        raise RecoveryError("projection_unavailable")
    verified_at = value.get("assignmentVerifiedAt")
    if verified_at is not None:
        verified = _aware(verified_at, "assignment_verified_at")
        if verified > updated_at or (updated_at - verified).total_seconds() > MAX_VERIFICATION_AGE_SECONDS:
            raise RecoveryError("projection_unavailable")
    return value


def _probe_prior_vehicle(data_dir: str | Path, client: Any, student: Mapping[str, Any],
                         direction: str, *, account_email: str,
                         student_selector: str, current_trips: Any) -> dict[str, Any]:
    """Read-only health observation: freshness and authenticated vehicle identity are distinct."""
    before = dt.datetime.now(dt.timezone.utc)
    record = load_verified_provenance(
        data_dir, direction, student, account_email=account_email,
        student_selector=student_selector, now=before,
    )
    if record is None:
        return {"state": "unavailable", "reason": "provenance_unavailable"}
    config = {"direction": direction, "bus_id": record["bus_id"], "target": record["target"]}
    if _current_assignment_conflicts(config, current_trips):
        return {"state": "unavailable", "reason": "assignment_changed"}
    try:
        live = client.get_live_bus(student, _make_trip(config))
    except Exception:
        return {"state": "unavailable", "reason": "authenticated_observation_failed"}
    received_at = dt.datetime.now(dt.timezone.utc)
    if _aware(record["expiresAt"], "expires_at") <= received_at:
        return {"state": "unavailable", "reason": "provenance_unavailable"}
    if not isinstance(live, dict):
        return {"state": "unavailable", "reason": "no_live_vehicle"}
    identity = live.get("_vehicle_identity")
    if not isinstance(identity, dict) or identity.get("state") != "matched":
        return {"state": "unavailable", "reason": "vehicle_identity_unconfirmed"}
    latitude = tracker.as_coordinate(live.get("latitude"), latitude=True)
    longitude = tracker.as_coordinate(live.get("longitude"), latitude=False)
    fix_at = parse_server_time(live.get("reported_at"))
    if latitude is None or longitude is None or fix_at is None:
        return {"state": "unavailable", "reason": "gps_not_fresh"}
    age = (received_at - fix_at).total_seconds()
    if not math.isfinite(age) or age < 0:
        return {"state": "unavailable", "reason": "gps_not_fresh"}
    if age > MAX_FRESH_FIX_AGE_SECONDS:
        return {"state": "stale", "reason": "gps_not_fresh"}
    return {"state": "fresh", "reason": "assignment_unconfirmed"}


def probe_policy(policy_path: str | Path, data_dir: str | Path,
                 health_config_path: str | Path) -> dict[str, Any]:
    """Authenticate from the protected health config and probe allowed provenance."""
    now = dt.datetime.now(dt.timezone.utc)
    result: dict[str, Any] = {
        "source": "degraded_verified_vehicle", "gps": "unavailable", "healthy": False,
        "usableVehicleObservation": False, "assignmentConfirmed": False,
        "reason": "provenance_unavailable", "direction": None,
        "authenticatedVehicleVerified": False,
    }
    try:
        policy = _read_private_json(Path(policy_path), limit=16 * 1024)
        if (not isinstance(policy, dict) or set(policy) != POLICY_FIELDS
                or policy.get("schemaVersion") != 1
                or policy.get("mode") != "automatic_vehicle_observation"):
            raise RecoveryError("invalid_policy")
        directions = policy.get("directions")
        if (not isinstance(directions, list) or not directions
                or any(_direction(value) != value for value in directions)
                or len(set(directions)) != len(directions)):
            raise RecoveryError("invalid_policy")
        config = _read_private_json(Path(health_config_path), limit=64 * 1024)
        if not isinstance(config, dict):
            raise RecoveryError("invalid_health_config")
        email = str(config.get("email") or "").strip()
        selector = str(config.get("student") or "").strip()
        if not email or not selector:
            raise RecoveryError("invalid_health_config")
        if config.get("passwordFile"):
            password = read_password_file(Path(str(config["passwordFile"])))
        else:
            password = keychain_get_password(email)
            if not password:
                raise RecoveryError("credentials_unavailable")
        client, student, trips = _recovery_account_context(email, password, selector, debug=False)
        last_reason = "provenance_unavailable"
        for direction in directions:
            record = load_verified_provenance(data_dir, direction, student,
                                              account_email=email,
                                              student_selector=selector, now=now)
            if record is None:
                # A deployment health probe is read-only; the active collector
                # owns projection and marker writes.
                continue
            observation = _probe_prior_vehicle(
                data_dir, client, student, direction, account_email=email,
                student_selector=selector, current_trips=trips,
            )
            if observation["state"] in {"fresh", "stale"}:
                result.update({
                    "gps": observation["state"],
                    "usableVehicleObservation": observation["state"] == "fresh",
                    "authenticatedVehicleVerified": True,
                    "reason": observation["reason"], "direction": direction,
                })
                return result
            last_reason = observation["reason"]
        result["reason"] = last_reason
        return result
    except Exception:
        # Never expose private account, student, credential, vehicle, or server data.
        result["reason"] = "authenticated_observation_failed"
        return result


def observe_prior_vehicle(data_dir: str | Path, client: Any, student: Mapping[str, Any],
                          direction: str, now: Optional[dt.datetime] = None, *,
                          account_email: Optional[str] = None,
                          student_selector: Optional[str] = None,
                          current_trips: Any = None,
                          deadline: Optional[dt.datetime] = None,
                          write_projection: bool = True,
                          current_context_fresh: bool = False) -> Optional[dict[str, Any]]:
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    canonical = _direction(direction)
    if canonical is None:
        return None
    email = account_email or str(getattr(client, "email", ""))
    try:
        selector = _selector_for(student, student_selector)
        if current_context_fresh:
            current_student = student
            if str(current_student.get("access") or "").casefold() != "granted":
                raise RecoveryError("student_not_approved")
        else:
            # A watch may have been running for hours. Recheck approval with
            # the current authenticated client before asking for any vehicle GPS.
            current_student = tracker.choose_student(client.get_students(), selector)
        original_scope = _student_scope(student, email, selector)
        fresh_scope = _student_scope(current_student, email, selector)
        if fresh_scope != original_scope:
            raise RecoveryError("scope_changed")
    except Exception:
        expiry = _day_expiry(current, deadline)
        if expiry > current and write_projection:
            marker = _marker_value(canonical, current, expiry, state="unavailable",
                                   reason="authenticated_observation_failed")
            _atomic_private_json(_projection_path(data_dir, canonical), marker)
        return None
    record = load_verified_provenance(data_dir, canonical, current_student,
                                      account_email=email,
                                      student_selector=selector, now=current)
    expiry = _day_expiry(current, deadline)
    if expiry <= current:
        if write_projection:
            retire_projection(data_dir, canonical)
        return None
    if record is None:
        marker = _marker_value(canonical, current, expiry, state="unavailable",
                               reason="provenance_unavailable")
        if write_projection:
            _atomic_private_json(_projection_path(data_dir, canonical), marker)
        return None
    config = {"direction": canonical, "bus_id": record["bus_id"], "target": record["target"]}
    verified_at = record["verifiedAt"]
    if _current_assignment_conflicts(config, current_trips):
        marker = _marker_value(canonical, current, expiry, state="unavailable",
                               reason="assignment_changed", verified_at=verified_at)
        if write_projection:
            _atomic_private_json(_projection_path(data_dir, canonical), marker)
        return None
    trip = _make_trip(config)
    # Carry context required by target selection and API request; _make_trip
    # keeps only verified vehicle and target and does not claim a live trip.
    try:
        live = client.get_live_bus(current_student, trip)
    except Exception:
        live = None
    received_at = dt.datetime.now(dt.timezone.utc) if now is None else now.astimezone(dt.timezone.utc)
    expiry = _day_expiry(received_at, deadline)
    expiry = min(expiry, _aware(record["expiresAt"], "expires_at"))
    if expiry <= received_at:
        if write_projection:
            retire_projection(data_dir, canonical)
        return None
    elif not isinstance(live, dict):
        reason = "no_live_vehicle"
    elif not isinstance(live.get("_vehicle_identity"), dict) or live["_vehicle_identity"].get("state") != "matched":
        reason = "vehicle_identity_unconfirmed"
    else:
        sample = tracker.build_sample(trip, live)
        fix_at = parse_server_time(sample.get("gpsLastUpdate"))
        distance = sample.get("straightLineMiles")
        age = ((received_at - fix_at).total_seconds() if fix_at else None)
        if (sample.get("telemetryState") != "fresh" or fix_at is None or fix_at > received_at
                or age is None or age > MAX_FRESH_FIX_AGE_SECONDS):
            reason = "gps_not_fresh"
        elif isinstance(distance, bool) or not isinstance(distance, (int, float)) or not math.isfinite(float(distance)):
            reason = "invalid_live_coordinates"
        else:
            expiry = min(expiry, fix_at + dt.timedelta(seconds=MAX_FRESH_FIX_AGE_SECONDS))
            projection = _marker_value(canonical, received_at, expiry, state="fresh",
                                       reason="assignment_unconfirmed", verified_at=verified_at,
                                       fix_at=fix_at, age=age, distance=float(distance))
            if write_projection:
                _atomic_private_json(_projection_path(data_dir, canonical), projection)
            return projection
    marker = _marker_value(canonical, received_at, expiry, state="unavailable",
                           reason=reason, verified_at=verified_at)
    if write_projection:
        _atomic_private_json(_projection_path(data_dir, canonical), marker)
    return None


def read_projection(path: str | Path, *, now: Optional[dt.datetime] = None) -> dict[str, Any]:
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    candidate = Path(path)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(candidate, flags)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
                or info.st_size > 64 * 1024):
            os.close(fd)
            raise RecoveryError("unsafe_projection")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            value = json.load(handle)
    except RecoveryError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise RecoveryError("invalid_projection") from None
    if (not isinstance(value, dict) or set(value) != PROJECTION_FIELDS
            or value.get("schemaVersion") != 1 or value.get("assignmentConfirmed") is not False
            or value.get("mode") != "verified_vehicle_recovery"):
        raise RecoveryError("invalid_projection")
    if value.get("serviceDate") != current.astimezone(zone()).date().isoformat():
        raise RecoveryError("wrong_service_date")
    if value.get("direction") not in {"toSchool", "fromSchool"}:
        raise RecoveryError("invalid_projection")
    expiry = _aware(value.get("expiresAt"), "expires_at")
    if value.get("state") != "fresh" or expiry <= current:
        raise RecoveryError("projection_unavailable")
    fix_at = _aware(value.get("sourceFixAt"), "source_fix_at")
    age = (current - fix_at).total_seconds()
    updated_at = _aware(value.get("updatedAt"), "updated_at")
    verified_at = _aware(value.get("assignmentVerifiedAt"), "assignment_verified_at")
    try:
        raw_recorded_age = value.get("gpsAgeSeconds")
        raw_distance = value.get("straightLineMiles")
        if isinstance(raw_recorded_age, bool) or isinstance(raw_distance, bool):
            raise ValueError
        recorded_age = float(raw_recorded_age)
        distance = float(raw_distance)
    except (TypeError, ValueError):
        raise RecoveryError("invalid_projection") from None
    if (not math.isfinite(age) or not 0 <= age <= MAX_FRESH_FIX_AGE_SECONDS
            or not math.isfinite(recorded_age) or recorded_age < 0
            or not math.isfinite(distance) or distance < 0
            or updated_at < fix_at
            or updated_at > current
            or verified_at > updated_at
            or (updated_at - verified_at).total_seconds() > MAX_VERIFICATION_AGE_SECONDS
            or expiry > fix_at + dt.timedelta(seconds=MAX_FRESH_FIX_AGE_SECONDS)
            or value.get("reason") != "assignment_unconfirmed"):
        raise RecoveryError("projection_unavailable")
    return value


def probe(config_path: str | Path, *, now: Optional[dt.datetime] = None,
          context_loader: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    try:
        config = read_config(config_path, now=current)
        projection = observe(config, now=now, context_loader=context_loader)
    except RecoveryError as exc:
        projection = _unavailable({}, current, str(exc))
    fresh = projection.get("state") == "fresh"
    return {
        "source": "degraded_verified_vehicle",
        "gps": "fresh" if fresh else "unavailable",
        "healthy": False,
        "usableVehicleObservation": bool(fresh),
        "assignmentConfirmed": False,
        "reason": projection.get("reason"),
    }


def _main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--probe", action="store_true", help="perform one live health-gate observation")
    parser.add_argument("--once", action="store_true", help="perform one observation and exit")
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--duration", type=float, default=300.0)
    args = parser.parse_args(argv)
    if args.interval < 30 or not math.isfinite(args.interval):
        parser.error("--interval must be at least 30 seconds")
    if args.duration <= 0 or args.duration > MAX_WATCH_SECONDS or not math.isfinite(args.duration):
        parser.error("--duration must be between 0 and 86400 seconds")
    if not args.probe and args.output is None:
        parser.error("--output is required unless --probe is used")
    started = time.monotonic()
    first = True
    while first or (not args.once and time.monotonic() - started < args.duration):
        first = False
        now = dt.datetime.now(dt.timezone.utc)
        try:
            config = read_config(args.config, now=now)
            # Re-read the clock inside observe and again after the provider
            # response; authentication/network latency must not age-freeze GPS.
            result = observe(config)
        except RecoveryError as exc:
            result = _unavailable({}, now, str(exc))
        if args.probe:
            status = {
                "source": "degraded_verified_vehicle",
                "gps": "fresh" if result["state"] == "fresh" else "unavailable",
                "healthy": False,
                "usableVehicleObservation": result["state"] == "fresh",
                "assignmentConfirmed": False,
                "reason": result["reason"],
            }
            print(json.dumps(status, sort_keys=True))
            return 0 if result["state"] == "fresh" else 1
        try:
            _atomic_private_json(args.output, result)
        except (OSError, RecoveryError):
            print('{"state":"unavailable","reason":"projection_write_failed"}')
            return 2
        print(json.dumps({"state": result["state"], "reason": result["reason"]}, sort_keys=True))
        if args.once or time.monotonic() - started >= args.duration:
            break
        time.sleep(min(args.interval, max(0.0, args.duration - (time.monotonic() - started))))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
