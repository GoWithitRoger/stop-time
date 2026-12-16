"""Privacy-safe local health checks for unattended collection."""

from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import plistlib
import re
import subprocess
import stat
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from stoptime.errors import StopTimeError
from stoptime.household import household, zone
from stoptime.history import HistoryModel
from stoptime.run_state import read_run_state, UNATTENDED_SUCCESS_EXIT_REASONS
from stoptime.telemetry import collector_telemetry_health, NORMAL_HEARTBEAT_AGE_SECONDS
from stoptime.school_calendar import load_calendar_file
from stoptime.launch_agents import _calendar_triggers, collector_labels, default_schedules




def collector_specs():
    schedules = default_schedules()
    return {
        "morning": {"trip": "toSchool", "hour": schedules["morning"][0], "minute": schedules["morning"][1]},
        "afternoon": {"trip": "fromSchool", "hour": schedules["afternoon"][0], "minute": schedules["afternoon"][1]},
    }


REQUIRED_CONFIG_KEYS = ("dataSource",)
SCHEDULE_GRACE_MINUTES = 15
STARTUP_API_GRACE_SECONDS = 5 * 60
LAUNCHD_WEEKDAYS = tuple(range(1, 6))  # Monday-Friday; 0 and 7 are Sunday.

def _owner_only(path: Path) -> bool:
    try:
        return path.stat().st_mode & 0o077 == 0
    except OSError:
        return False


def _read_json_file(path: Path) -> Any:
    """Read a private regular JSON file without blocking on a FIFO."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            return json.load(handle)
    finally:
        if fd >= 0:
            os.close(fd)


def _config_status(path: Path) -> Dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {"state": "missing", "ownerOnly": False, "requiredFieldsPresent": False}
    try:
        raw = _read_json_file(path)
    except (OSError, json.JSONDecodeError, UnicodeError):
        return {"state": "invalid", "ownerOnly": _owner_only(path), "requiredFieldsPresent": False}
    complete = isinstance(raw, dict) and all(
        isinstance(raw.get(key), str) and bool(raw[key].strip())
        for key in REQUIRED_CONFIG_KEYS
    )
    return {
        "state": "ready" if complete else "incomplete",
        "ownerOnly": _owner_only(path),
        "requiredFieldsPresent": complete,
    }


def parse_launchctl_status(result: subprocess.CompletedProcess[str]) -> Dict[str, Any]:
    if result.returncode != 0:
        return {
            "loaded": False,
            "state": "not_loaded",
            "runs": 0,
            "lastExitCode": None,
        }
    output = result.stdout or ""
    state_match = re.search(r"^\s*state = ([^\n]+)$", output, re.MULTILINE)
    runs_match = re.search(r"^\s*runs = ([0-9]+)$", output, re.MULTILINE)
    exit_match = re.search(r"^\s*last exit code = (-?[0-9]+)$", output, re.MULTILINE)
    return {
        "loaded": True,
        "state": state_match.group(1).strip() if state_match else "unknown",
        "runs": int(runs_match.group(1)) if runs_match else 0,
        "lastExitCode": int(exit_match.group(1)) if exit_match else None,
    }


def _option_number(arguments: list[str], option: str) -> Optional[float]:
    try:
        index = arguments.index(option)
        number = float(arguments[index + 1])
    except (ValueError, IndexError):
        return None
    return number if math.isfinite(number) else None


def _has_option_value(arguments: list[str], option: str) -> bool:
    return _option_value_text(arguments, option) is not None


def _option_value_text(arguments: list[str], option: str) -> Optional[str]:
    try:
        value = arguments[arguments.index(option) + 1]
    except (ValueError, IndexError):
        return None
    return value if value.strip() and not value.startswith("--") else None


TRACKER_MODULE = "stoptime.tracker"


def _is_python_interpreter(value: str) -> bool:
    interpreter = Path(value)
    return interpreter.is_absolute() and bool(
        re.fullmatch(r"python3(?:\.\d+)*", interpreter.name)
    )


def _runs_tracker(command: list[str], expected_script: Path) -> bool:
    """Recognize a tracker command in the script form or the module form.

    Script: ``[python3] <project>/stoptime_tracker.py ...``.
    Module: ``<absolute python3> -m stoptime.tracker ...``.
    """
    expected = str(expected_script)
    if command and command[0] == expected:
        return True
    if len(command) >= 2 and command[1] == expected:
        return _is_python_interpreter(command[0])
    return len(command) >= 3 and command[1:3] == ["-m", TRACKER_MODULE] and _is_python_interpreter(command[0])


def _sleep_protection_wraps_script(arguments: list[str], expected_script: Path) -> bool:
    """Recognize caffeinate around the tracker (script or module form)."""
    if arguments[:2] != ["/usr/bin/caffeinate", "-i"]:
        return False
    return _runs_tracker(arguments[2:], expected_script)


def _collector_configuration(
    path: Path,
    *,
    expected_script: Path,
    expected_log: Path,
    expected_post_arrival_log: Optional[Path] = None,
    expected_state: Path,
    expected_error: Path,
    expected_trip: str,
    expected_hour: int,
    expected_minute: int,
    expected_service_calendar: Optional[Path] = None,
    expected_journal: Optional[Path] = None,
    expected_until_departure: bool = False,
) -> Dict[str, Any]:
    expected_trip = {"to_school": "toSchool", "from_school": "fromSchool"}.get(
        expected_trip, expected_trip
    )
    result: Dict[str, Any] = {
        "plistPresent": False,
        "ownerOnly": False,
        "configured": False,
        "trafficOptIn": False,
        "googleKeyFileConfigured": False,
        "googleKeyFileAvailable": None,
        "scheduleVerified": False,
        "destinationsVerified": False,
        "postArrivalDestinationVerified": expected_post_arrival_log is None,
        "errorDestinationVerified": False,
        "scriptVerified": False,
        "sleepProtectionVerified": False,
        "directionVerified": False,
        "stdoutPrivacyVerified": False,
        "workingDirectoryVerified": False,
        "credentialIsolationVerified": False,
        "backgroundPolicyVerified": False,
        "notificationsDisabledVerified": False,
        "legacyNotificationsDetected": False,
        "intervalSeconds": None,
        "maxMinutes": None,
        "postArrivalMinutes": None,
        "serviceCalendarVerified": expected_service_calendar is None,
        "journalVerified": expected_journal is None,
        "untilDepartureVerified": not expected_until_departure,
    }
    if not path.is_file() or path.is_symlink():
        return result
    result["plistPresent"] = True
    result["ownerOnly"] = _owner_only(path)
    try:
        raw = plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException):
        return result
    arguments = raw.get("ProgramArguments") if isinstance(raw, dict) else None
    if not isinstance(arguments, list) or not all(
        isinstance(value, str) for value in arguments
    ):
        return result
    interval = _option_number(arguments, "--interval")
    max_minutes = _option_number(arguments, "--max-minutes")
    post_arrival_minutes = _option_number(arguments, "--post-arrival-minutes")
    post_arrival_log = _option_value_text(arguments, "--post-arrival-log")
    result["intervalSeconds"] = interval if interval is not None else 30.0
    result["maxMinutes"] = max_minutes
    result["postArrivalMinutes"] = post_arrival_minutes
    if expected_post_arrival_log is not None:
        result["postArrivalDestinationVerified"] = bool(
            post_arrival_log == str(expected_post_arrival_log)
            and post_arrival_minutes is not None
            and 0 <= post_arrival_minutes <= 30
        )
    uses_safe_interval = interval is None or interval >= 10
    calendar = raw.get("StartCalendarInterval")
    calendar_entries = calendar if isinstance(calendar, list) else [calendar]
    expected_calendar = {
        (weekday, expected_hour, expected_minute)
        for weekday in LAUNCHD_WEEKDAYS
    }
    if expected_service_calendar is not None:
        expected_calendar.update(
            (entry.get("Month"), entry.get("Day"), entry.get("Hour"), entry.get("Minute"))
            for entry in _calendar_triggers(expected_service_calendar, "morning" if expected_trip == "toSchool" else "afternoon")
        )
    actual_calendar = {
        (entry.get("Weekday"), entry.get("Hour"), entry.get("Minute"))
        for entry in calendar_entries
        if isinstance(entry, dict) and "Weekday" in entry
    }
    actual_exact = {
        (entry.get("Month"), entry.get("Day"), entry.get("Hour"), entry.get("Minute"))
        for entry in calendar_entries if isinstance(entry, dict) and "Month" in entry
    }
    result["scheduleVerified"] = actual_calendar == {
        item for item in expected_calendar if len(item) == 3
    } and actual_exact == {
        item for item in expected_calendar if len(item) == 4
    }
    result["destinationsVerified"] = bool(
        _option_value_text(arguments, "--log") == str(expected_log)
        and _option_value_text(arguments, "--state-file") == str(expected_state)
    )
    result["errorDestinationVerified"] = bool(
        _option_value_text(arguments, "--error-log") == str(expected_error)
        and raw.get("StandardErrorPath") == str(expected_error)
    )
    result["scriptVerified"] = str(expected_script) in arguments or any(
        arguments[index:index + 2] == ["-m", TRACKER_MODULE] and index > 0
        and _is_python_interpreter(arguments[index - 1])
        for index in range(len(arguments) - 1)
    )
    result["sleepProtectionVerified"] = _sleep_protection_wraps_script(
        arguments, expected_script
    )
    configured_trip = _option_value_text(arguments, "--trip")
    configured_trip = {"to_school": "toSchool", "from_school": "fromSchool"}.get(
        configured_trip, configured_trip
    )
    result["directionVerified"] = configured_trip == expected_trip
    result["stdoutPrivacyVerified"] = raw.get("StandardOutPath") == "/dev/null"
    result["workingDirectoryVerified"] = (
        raw.get("WorkingDirectory") == str(expected_script.parent)
    )
    environment = raw.get("EnvironmentVariables")
    sensitive_environment = False
    if environment is not None and not isinstance(environment, dict):
        sensitive_environment = True
    elif isinstance(environment, dict):
        for key in environment:
            normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
            if any(
                marker in normalized
                for marker in ("password", "token", "secret", "apikey", "credential")
            ):
                sensitive_environment = True
                break
    password_file = _option_value_text(arguments, "--password-file")
    password_file_private = False
    if password_file is not None:
        try:
            source = Path(password_file)
            info = source.lstat()
            password_file_private = (
                source.is_absolute() and stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) in {0o400, 0o600}
                and 0 < info.st_size <= 4096
                and expected_script.parent.resolve() not in source.resolve().parents
            )
        except OSError:
            pass
    result["credentialIsolationVerified"] = bool(
        "--google-api-key" not in arguments
        and ("--no-keychain" not in arguments or password_file_private)
        and (password_file is None or password_file_private)
        and not sensitive_environment
    )
    result["backgroundPolicyVerified"] = bool(
        raw.get("ProcessType") == "Background"
        and raw.get("LowPriorityIO") is True
    )
    result["trafficOptIn"] = "--traffic-eta" in arguments
    result["googleKeyFileConfigured"] = "--google-api-key-file" in arguments
    if result["trafficOptIn"] and result["googleKeyFileConfigured"]:
        from stoptime.credentials import read_google_api_key_file
        try:
            key_file = _option_value_text(arguments, "--google-api-key-file")
            result["googleKeyFileAvailable"] = bool(key_file and read_google_api_key_file(Path(key_file)))
        except (OSError, ValueError, RuntimeError):
            result["googleKeyFileAvailable"] = False
    result["legacyNotificationsDetected"] = any(
        argument == "--notify" or argument == "--notify-before"
        for argument in arguments
    )
    result["notificationsDisabledVerified"] = not result["legacyNotificationsDetected"]
    if expected_service_calendar is not None:
        result["serviceCalendarVerified"] = _option_value_text(arguments, "--service-calendar") == str(expected_service_calendar)
    if expected_journal is not None:
        result["journalVerified"] = _option_value_text(arguments, "--journal") == str(expected_journal)
    if expected_until_departure:
        result["untilDepartureVerified"] = "--until-departure" in arguments
    result["configured"] = bool(
        result["ownerOnly"]
        and result["scheduleVerified"]
        and result["destinationsVerified"]
        and result["postArrivalDestinationVerified"]
        and result["errorDestinationVerified"]
        and result["scriptVerified"]
        and result["sleepProtectionVerified"]
        and result["directionVerified"]
        and result["stdoutPrivacyVerified"]
        and result["workingDirectoryVerified"]
        and result["credentialIsolationVerified"]
        and result["backgroundPolicyVerified"]
        and result["notificationsDisabledVerified"]
        and result["serviceCalendarVerified"]
        and result["journalVerified"]
        and result["untilDepartureVerified"]
        and "--watch" in arguments
        and "--until-arrival" in arguments
        and "--json" in arguments
        and _has_option_value(arguments, "--email")
        and _has_option_value(arguments, "--student")
        and _has_option_value(arguments, "--log")
        and _has_option_value(arguments, "--state-file")
        and _has_option_value(arguments, "--error-log")
        and _has_option_value(arguments, "--trip")
        and max_minutes is not None
        and max_minutes > 0
        and uses_safe_interval
    )
    return result


def _run_state_status(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"state": "not_created", "ownerOnly": None}
    owner_only = _owner_only(path)
    state = read_run_state(path)
    if state is None:
        return {"state": "invalid", "ownerOnly": owner_only}
    # The private state may contain a traffic-chain cache with exact source
    # coordinates. Doctor needs lifecycle counters and clocks, never that cache.
    public_fields = (
        "phase", "serviceDate", "direction", "startedAt", "updatedAt", "lastSuccessfulApiAt",
        "lastSuccessfulCollectionAt",
        "lastLiveGpsAt", "lastObservedGpsFixAt", "lastObservedGpsReceivedAt",
        "lastTelemetryState", "apiResponses", "noLiveResponses",
        "liveGpsResponses", "samplesLogged", "transientFailures",
        "notificationsAttempted", "notificationsDelivered", "trafficRequests",
        "trafficResponses", "arrivalConfirmed", "exitReason",
        "predictionState", "outlookStatusReason",
    )
    return {
        "state": state["phase"], "ownerOnly": owner_only,
        **{key: state.get(key) for key in public_fields},
    }


def _history_status(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {
            "state": "awaiting_first_run",
            "ownerOnly": None,
            "completedRuns": 0,
            "trainingPoints": 0,
            "routeTimingProfiles": 0,
            "provisionalRouteTimingProfiles": 0,
            "confirmedRouteTimingProfiles": 0,
            "confirmedLearnedStops": 0,
            "confirmedDepartureAnchors": 0,
            "backtest": None,
            "arrivalNoticeQualityReady": False,
            "arrivalNoticeReadyThresholds": [],
        }
    if not path.is_file() or path.is_symlink():
        return {
            "state": "invalid",
            "ownerOnly": False,
            "completedRuns": 0,
            "trainingPoints": 0,
            "routeTimingProfiles": 0,
            "provisionalRouteTimingProfiles": 0,
            "confirmedRouteTimingProfiles": 0,
            "confirmedLearnedStops": 0,
            "confirmedDepartureAnchors": 0,
            "backtest": None,
            "arrivalNoticeQualityReady": False,
            "arrivalNoticeReadyThresholds": [],
        }
    required_traffic_fields = {
        "trafficRequestDepartureAt", "trafficFetchedAt", "trafficSourceFixAt",
        "trafficSourceLatitude", "trafficSourceLongitude", "trafficDurationSeconds",
        "trafficRoadMiles", "trafficProvider", "trafficMethod",
        "trafficDestinationIdentity",
    }
    provenance_upgrade_required = False
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            headers = set(next(csv.reader(handle), []))
        provenance_upgrade_required = not required_traffic_fields.issubset(headers)
        history = HistoryModel.from_csv(path)
        stops = history.learning.learned_stops()
        departures = history.learning.departure_profiles()
        timing_profiles = history.route_timing_profiles()
    except (OSError, ValueError, csv.Error, UnicodeError):
        return {
            "state": "invalid",
            "ownerOnly": _owner_only(path),
            "completedRuns": 0,
            "trainingPoints": 0,
            "routeTimingProfiles": 0,
            "provisionalRouteTimingProfiles": 0,
            "confirmedRouteTimingProfiles": 0,
            "confirmedLearnedStops": 0,
            "confirmedDepartureAnchors": 0,
            "backtest": None,
            "arrivalNoticeQualityReady": False,
            "arrivalNoticeReadyThresholds": [],
        }
    state = "history_available" if history.completed_runs else "collecting"
    return {
        "state": state,
        "provenanceUpgradeRequired": provenance_upgrade_required,
        "issues": ["history_traffic_provenance_upgrade_required"] if provenance_upgrade_required else [],
        "ownerOnly": _owner_only(path),
        "completedRuns": history.completed_runs,
        "trainingPoints": history.training_points,
        "routeTimingProfiles": len(timing_profiles),
        "provisionalRouteTimingProfiles": sum(
            profile.get("evidenceState") == "provisional"
            for profile in timing_profiles
        ),
        "confirmedRouteTimingProfiles": sum(
            profile.get("evidenceState") == "confirmed"
            for profile in timing_profiles
        ),
        "confirmedLearnedStops": sum(
            stop.evidence_state == "confirmed" for stop in stops
        ),
        "confirmedDepartureAnchors": sum(
            profile.evidence_state == "confirmed" for profile in departures
        ),
        "backtest": None,
        "arrivalNoticeQualityReady": False,
        "arrivalNoticeReadyThresholds": [],
    }


def _error_log_status(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"state": "not_created", "ownerOnly": None, "hasErrors": False}
    if not path.is_file() or path.is_symlink():
        return {"state": "invalid", "ownerOnly": False, "hasErrors": True}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            has_errors = bool(handle.read(1024 * 1024).strip())
    except OSError:
        return {"state": "unreadable", "ownerOnly": _owner_only(path), "hasErrors": True}
    return {
        "state": "has_output" if has_errors else "empty",
        "ownerOnly": _owner_only(path),
        "hasErrors": has_errors,
    }


def _parse_local_datetime(value: Any, timezone: dt.tzinfo) -> Optional[dt.datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone)
    return parsed.astimezone(timezone)


def _scheduled_instant(day: dt.date, clock: dt.time) -> dt.datetime:
    """Resolve a launchd wall-clock time on ``day`` with the zone's DST rules.

    ``now`` usually carries a fixed UTC offset, so reusing it for an earlier
    day would shift any schedule on the other side of a DST change by an hour.
    """

    return dt.datetime.combine(day, clock, tzinfo=zone())


def _latest_weekday_schedule(
    now: dt.datetime, *, hour: int, minute: int
) -> dt.datetime:
    """Return the latest Monday-Friday schedule at or before ``now``."""

    for days_back in range(8):
        day = (now - dt.timedelta(days=days_back)).date()
        if day.weekday() >= 5:
            continue
        candidate = _scheduled_instant(day, dt.time(hour=hour, minute=minute))
        if candidate <= now:
            return candidate
    raise AssertionError("A weekday schedule must exist within eight days.")


def _scheduled_run_status(
    *,
    now: dt.datetime,
    plist_path: Path,
    hour: int,
    minute: int,
    run_state: Dict[str, Any],
    override_start: Optional[dt.time] = None,
    expected_direction: Optional[str] = None,
) -> Dict[str, Any]:
    due_at = _latest_weekday_schedule(now, hour=hour, minute=minute)
    if override_start is not None:
        due_at = _scheduled_instant(now.date(), override_start)
    timezone = now.tzinfo or dt.timezone.utc
    result = {
        "state": "awaiting_due_run",
        "lastDueAt": due_at.isoformat(timespec="seconds"),
        "graceMinutes": SCHEDULE_GRACE_MINUTES,
    }
    try:
        installed_at = dt.datetime.fromtimestamp(
            plist_path.stat().st_mtime, tz=timezone
        )
    except OSError:
        result["state"] = "unavailable"
        return result
    if installed_at > due_at:
        result["state"] = "installed_after_due"
        return result
    started_at = _parse_local_datetime(run_state.get("startedAt"), timezone)
    if started_at is not None and started_at >= due_at - dt.timedelta(minutes=5):
        if started_at > now:
            result["state"] = "invalid_run_evidence"
            return result
        if expected_direction is not None and (
            run_state.get("direction") != expected_direction
            or run_state.get("serviceDate") != started_at.date().isoformat()
        ):
            result["state"] = "invalid_run_evidence"
            return result
        terminal = run_state.get("state") in {"completed", "timed_out"}
        if terminal and run_state.get("exitReason") not in UNATTENDED_SUCCESS_EXIT_REASONS:
            result["state"] = "unattended_run_missing"
            return result
        delay_minutes = (started_at - due_at).total_seconds() / 60.0
        result["startDelayMinutes"] = round(delay_minutes, 1)
        api_at = _parse_local_datetime(run_state.get("lastSuccessfulApiAt"), timezone)
        if api_at is not None and not started_at <= api_at <= now:
            result["state"] = "invalid_run_evidence"
            return result
        api_succeeded = (
            isinstance(run_state.get("apiResponses"), int)
            and not isinstance(run_state.get("apiResponses"), bool)
            and run_state.get("apiResponses", 0) > 0
            and api_at is not None
        )
        if (not api_succeeded
                and (now - started_at).total_seconds() > STARTUP_API_GRACE_SECONDS):
            result["state"] = "started_without_success"
            return result
        result["state"] = (
            "observed_late"
            if delay_minutes > SCHEDULE_GRACE_MINUTES
            else "observed_on_time"
        )
        return result
    if now < due_at + dt.timedelta(minutes=SCHEDULE_GRACE_MINUTES):
        result["state"] = "within_grace"
        return result
    result["state"] = "overdue"
    return result


def _collector_liveness_status(
    *,
    now: dt.datetime,
    runtime_state: str,
    run_state: Dict[str, Any],
    interval_seconds: Optional[float],
    max_minutes: Optional[float],
) -> Dict[str, Any]:
    if runtime_state != "running":
        return {"state": "not_running"}
    if run_state.get("state") not in {"starting", "tracking"}:
        return {"state": "running_without_active_journal"}
    timezone = now.tzinfo or dt.timezone.utc
    started_at = _parse_local_datetime(run_state.get("startedAt"), timezone)
    updated_at = _parse_local_datetime(run_state.get("updatedAt"), timezone)
    if (
        started_at is None
        or updated_at is None
        or updated_at < started_at
        or started_at > now + dt.timedelta(minutes=1)
        or updated_at > now + dt.timedelta(minutes=1)
    ):
        return {"state": "invalid_journal_time"}
    running_seconds = max(0.0, (now - started_at).total_seconds())
    heartbeat_age = max(0.0, (now - updated_at).total_seconds())
    result = {
        "state": "healthy",
        "runningMinutes": round(running_seconds / 60.0, 1),
        "heartbeatAgeSeconds": round(heartbeat_age, 1),
    }
    if run_state.get("state") == "starting":
        api_succeeded = (
            isinstance(run_state.get("apiResponses"), int)
            and run_state.get("apiResponses", 0) > 0
            and _parse_local_datetime(run_state.get("lastSuccessfulApiAt"), timezone) is not None
        )
        if not api_succeeded:
            result["state"] = (
                "starting_without_api"
                if running_seconds > STARTUP_API_GRACE_SECONDS
                else "starting"
            )
            return result
    maximum = max_minutes if max_minutes is not None and max_minutes > 0 else 120.0
    if running_seconds > maximum * 60.0 + 5 * 60.0:
        result["state"] = "overrun"
        return result
    interval = (
        interval_seconds
        if interval_seconds is not None and interval_seconds >= 10
        else 30.0
    )
    if heartbeat_age > max(float(NORMAL_HEARTBEAT_AGE_SECONDS), interval * 4.0):
        result["state"] = "stalled"
    return result


def _publisher_status(data_dir: Path, launch_agent_dir: Path, now: dt.datetime) -> Dict[str, Any]:
    """Read durable upload evidence independently of discarded launchd output."""
    from stoptime.parent import read_publisher_state
    configured = (launch_agent_dir / f"{household().agent_label('parent-publisher')}.plist").exists()
    if not configured and not (data_dir / "parent-publisher-state.json").exists():
        return {"state": "disabled", "lastSuccessfulUploadAt": None}
    receipt = read_publisher_state(data_dir)
    if receipt is None:
        return {"state": "unverified", "lastSuccessfulUploadAt": None}
    updated = _parse_local_datetime(receipt["updatedAt"], now.tzinfo or dt.timezone.utc)
    if updated is None or updated > now + dt.timedelta(seconds=30):
        return {"state": "unverified", "lastSuccessfulUploadAt": None}
    age = max(0.0, (now - updated).total_seconds())
    state = (
        "failed" if receipt["outcome"] == "failed"
        else "stalled" if age > NORMAL_HEARTBEAT_AGE_SECONDS
        else "uploading" if receipt["outcome"] == "attempting"
        else "healthy"
    )
    return {"state": state, "lastSuccessfulUploadAt": receipt["lastSuccessfulUploadAt"],
            "lastAcceptedSnapshotGeneratedAt": receipt["lastAcceptedSnapshotGeneratedAt"],
            "receiptAgeSeconds": round(age, 1), "errorCode": receipt["errorCode"]}


def build_doctor_report(
    *,
    project_dir: Path,
    data_dir: Path,
    launch_agent_dir: Path,
    uid: int,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    google_routes_key_checker: Optional[Callable[[], bool]] = None,
    now: Optional[dt.datetime] = None,
    service_calendar: Optional[Path] = None,
    journal: Optional[Path] = None,
    until_departure: bool = False,
) -> Dict[str, Any]:
    """Inspect local runtime health without returning sensitive configuration values."""

    project_dir = Path(project_dir)
    data_dir = Path(data_dir)
    launch_agent_dir = Path(launch_agent_dir)
    observed_at = now or dt.datetime.now().astimezone()
    if observed_at.tzinfo is None:
        observed_at = observed_at.astimezone()
    try:
        household()
    except StopTimeError as exc:
        return {"overallState": "attention_needed", "issues": ["household_config_not_ready"],
                "householdConfig": {"state": "invalid", "detail": str(exc)}}
    issues = []
    calendar = None
    if service_calendar is not None:
        try:
            calendar = load_calendar_file(service_calendar)
            calendar_status = {"state": "ready", "pathVerified": True}
        except ValueError:
            calendar_status = {"state": "invalid", "pathVerified": False}
            issues.append("service_calendar_invalid")
    else:
        calendar_status = {"state": "disabled", "pathVerified": None}
    config = _config_status(project_dir / "config.local.json")
    if config["state"] != "ready":
        issues.append("project_config_not_ready")
    if not config["ownerOnly"]:
        issues.append("project_config_permissions")

    data_directory = {
        "state": "ready" if data_dir.is_dir() else "missing",
        "ownerOnly": _owner_only(data_dir) if data_dir.exists() else None,
    }
    if data_directory["state"] != "ready":
        issues.append("data_directory_missing")
    elif not data_directory["ownerOnly"]:
        issues.append("data_directory_permissions")

    collectors: Dict[str, Any] = {}
    histories: Dict[str, Any] = {}
    collector_error_logs: Dict[str, Any] = {}
    specs = collector_specs()
    for name, label in collector_labels().items():
        spec = specs[name]
        plist_path = launch_agent_dir / f"{label}.plist"
        configuration = _collector_configuration(
            plist_path,
            expected_script=project_dir / "stoptime_tracker.py",
            expected_log=data_dir / f"{name}.csv",
            expected_post_arrival_log=data_dir / f"{name}-post-arrival.csv",
            expected_state=data_dir / f"{name}-state.json",
            expected_error=data_dir / f"{name}-errors.log",
            expected_trip=spec["trip"],
            expected_hour=spec["hour"],
            expected_minute=spec["minute"],
            expected_service_calendar=service_calendar,
            expected_journal=journal,
            expected_until_departure=until_departure,
        )
        try:
            runtime_result = runner(
                ["launchctl", "print", f"gui/{uid}/{label}"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            runtime = parse_launchctl_status(runtime_result)
        except (OSError, subprocess.SubprocessError):
            runtime = {
                "loaded": False,
                "state": "unavailable",
                "runs": 0,
                "lastExitCode": None,
            }
        collector = {**configuration, **runtime}
        run_state = _run_state_status(data_dir / f"{name}-state.json")
        collector["runState"] = run_state
        run_service_no_service = False
        if calendar is not None and run_state.get("startedAt"):
            started_at = _parse_local_datetime(run_state["startedAt"], calendar.timezone)
            if started_at is not None:
                prior = calendar.decision(started_at, name)
                run_service_no_service = prior.status == "no_service"
                collector["runServiceDay"] = prior.as_dict()
                collector["runServiceExpected"] = not run_service_no_service
        schedule_run = _scheduled_run_status(
            now=observed_at,
            plist_path=plist_path,
            hour=spec["hour"],
            minute=spec["minute"],
            run_state=run_state,
            expected_direction=spec["trip"],
            override_start=(
                calendar.dates.get(observed_at.date()).starts.get(name)
                if calendar is not None and calendar.dates.get(observed_at.date()) is not None
                else None
            ),
        )
        collector["scheduleRun"] = schedule_run
        service_decision = None
        if calendar is not None:
            service_decision = calendar.decision(observed_at, name).as_dict()
            collector["serviceDay"] = service_decision
            collector["serviceExpected"] = service_decision["status"] != "no_service"
            if service_decision["status"] == "no_service":
                schedule_run["state"] = "not_expected_no_service"
            elif service_decision["status"] == "early_release" and service_decision["start"] is None:
                issues.append(f"{name}_needs_schedule_override")
        liveness = _collector_liveness_status(
            now=observed_at,
            runtime_state=str(runtime["state"]),
            run_state=run_state,
            interval_seconds=configuration["intervalSeconds"],
            max_minutes=configuration["maxMinutes"],
        )
        collector["liveness"] = liveness
        telemetry_health = collector_telemetry_health(
            run_state,
            observed_at,
            grace_seconds=max(180.0, (configuration["intervalSeconds"] or 30.0) * 4.0),
        )
        collector["telemetryHealth"] = telemetry_health
        collectors[name] = collector
        if not collector["configured"]:
            issues.append(f"{name}_collector_configuration")
        if collector["legacyNotificationsDetected"]:
            issues.append(f"{name}_collector_notifications_legacy")
        if not collector["loaded"]:
            issues.append(f"{name}_collector_not_loaded")
        if (
            collector["configured"]
            and collector["loaded"]
            and schedule_run["state"] == "overdue"
            and not run_service_no_service
        ):
            issues.append(f"{name}_scheduled_run_overdue")
        if (
            collector["configured"]
            and collector["loaded"]
            and schedule_run["state"] == "observed_late"
        ):
            issues.append(f"{name}_scheduled_run_started_late")
        if (collector["configured"] and collector["loaded"]
                and schedule_run["state"] == "started_without_success"):
            issues.append(f"{name}_scheduled_run_no_successful_api")
        if (collector["configured"] and collector["loaded"]
                and schedule_run["state"] in {"unattended_run_missing", "invalid_run_evidence"}):
            issues.append(f"{name}_scheduled_run_" + schedule_run["state"])
        liveness_issue = {
            "running_without_active_journal": "running_without_active_journal",
            "starting_without_api": "run_no_successful_api",
            "invalid_journal_time": "run_journal_time_invalid",
            "stalled": "run_stalled",
            "overrun": "run_over_duration",
        }.get(liveness["state"])
        if collector["configured"] and collector["loaded"] and liveness_issue:
            issues.append(f"{name}_{liveness_issue}")
        if (
            collector["configured"] and collector["loaded"]
            and runtime["state"] == "running" and not run_service_no_service
            and telemetry_health["attentionRequired"]
            and telemetry_health["state"] in {"stale_gps", "no_current_fix"}
        ):
            issues.append(f"{name}_{telemetry_health['state']}")
        tolerated_no_service_exit = (
            run_service_no_service
            and run_state["state"] == "timed_out"
            and run_state.get("exitReason") in {"no_live_gps", "arrival_unconfirmed"}
            and collector["lastExitCode"] in {3, 4}
        )
        if collector["lastExitCode"] not in (None, 0) and not tolerated_no_service_exit:
            issues.append(f"{name}_collector_last_exit_nonzero")
        if run_state["state"] == "invalid":
            issues.append(f"{name}_run_state_invalid")
        elif run_state.get("exitReason") == "credentials_unavailable":
            issues.append(f"{name}_credentials_unavailable")
        elif run_state["state"] == "failed":
            issues.append(f"{name}_last_run_failed")
        elif run_state["state"] in {"starting", "tracking"} and runtime["state"] != "running":
            issues.append(f"{name}_last_run_incomplete")
        elif (
            run_state["state"] == "timed_out"
            and (
                run_state.get("exitReason") == "no_live_gps"
                or (
                    run_state.get("apiResponses", 0) > 0
                    and run_state.get("liveGpsResponses", 0) == 0
                )
            )
            and not run_service_no_service
        ):
            issues.append(f"{name}_last_run_no_live_gps")
        elif (
            run_state["state"] == "timed_out"
            and (
                run_state.get("exitReason") == "arrival_unconfirmed"
                or (
                    run_state.get("exitReason") == "time_limit"
                    and run_state.get("liveGpsResponses", 0) > 0
                    and not run_state.get("arrivalConfirmed", False)
                )
            )
            and not run_service_no_service
        ):
            issues.append(f"{name}_last_run_arrival_unconfirmed")
        if (
            not collector["notificationsDisabledVerified"]
            and
            run_state["state"] not in {"not_created", "invalid"}
            and run_state.get("notificationsAttempted", 0)
            > run_state.get("notificationsDelivered", 0)
        ):
            issues.append(f"{name}_notification_delivery_failed")
        if (
            collector["trafficOptIn"]
            and run_state["state"] not in {"not_created", "invalid"}
            and run_state.get("trafficRequests", 0) > 0
            and run_state.get("trafficResponses", 0) == 0
        ):
            issues.append(f"{name}_traffic_eta_unavailable")

        history = _history_status(data_dir / f"{name}.csv")
        histories[name] = history
        if history["state"] == "invalid":
            issues.append(f"{name}_history_invalid")
        if history.get("provenanceUpgradeRequired"):
            issues.append("history_traffic_provenance_upgrade_required")
        if history["ownerOnly"] is False:
            issues.append(f"{name}_history_permissions")

        post_arrival_history = _history_status(
            data_dir / f"{name}-post-arrival.csv"
        )
        collector["postArrivalHistory"] = post_arrival_history
        if post_arrival_history["state"] == "invalid":
            issues.append(f"{name}_post_arrival_history_invalid")
        if post_arrival_history["ownerOnly"] is False:
            issues.append(f"{name}_post_arrival_history_permissions")

        error_log = _error_log_status(data_dir / f"{name}-errors.log")
        collector_error_logs[name] = error_log
        if error_log["hasErrors"]:
            issues.append(f"{name}_collector_error_log_has_output")
        if error_log["ownerOnly"] is False:
            issues.append(f"{name}_collector_error_log_permissions")

    error_log = {
        "state": (
            "has_output"
            if any(item["hasErrors"] for item in collector_error_logs.values())
            else "empty"
        ),
        "ownerOnly": all(
            item["ownerOnly"] is not False for item in collector_error_logs.values()
        ),
        "hasErrors": any(
            item["hasErrors"] for item in collector_error_logs.values()
        ),
    }

    scheduled_traffic = any(
        collector["trafficOptIn"] for collector in collectors.values()
    )
    traffic_unavailable_collectors = [
        name
        for name, collector in collectors.items()
        if collector["trafficOptIn"]
        and collector["runState"]["state"] not in {"not_created", "invalid"}
        and collector["runState"].get("trafficRequests", 0) > 0
        and collector["runState"].get("trafficResponses", 0) == 0
    ]
    traffic_collectors = [collector for collector in collectors.values() if collector["trafficOptIn"]]
    file_keys_available = all(
        collector["googleKeyFileAvailable"] is True
        for collector in traffic_collectors if collector["googleKeyFileConfigured"]
    )
    keychain_required = any(not collector["googleKeyFileConfigured"] for collector in traffic_collectors)
    if not scheduled_traffic:
        traffic = {
            "state": "disabled",
            "scheduledOptIn": False,
            "keyAvailable": None,
            "unavailableCollectors": [],
        }
    elif google_routes_key_checker is None and keychain_required:
        traffic = {
            "state": "unknown",
            "scheduledOptIn": True,
            "keyAvailable": None,
            "unavailableCollectors": traffic_unavailable_collectors,
        }
    else:
        try:
            key_available = file_keys_available and (
                bool(google_routes_key_checker()) if keychain_required else True
            )
        except Exception:
            traffic = {
                "state": "unavailable",
                "scheduledOptIn": True,
                "keyAvailable": None,
                "unavailableCollectors": traffic_unavailable_collectors,
            }
            issues.append("scheduled_traffic_key_check_unavailable")
        else:
            traffic = {
                "state": (
                    "degraded"
                    if key_available and traffic_unavailable_collectors
                    else "ready" if key_available else "missing_key"
                ),
                "scheduledOptIn": True,
                "keyAvailable": key_available,
                "unavailableCollectors": traffic_unavailable_collectors,
            }
            if not key_available:
                issues.append("scheduled_traffic_key_missing")

    publisher = _publisher_status(data_dir, launch_agent_dir, observed_at)
    if publisher["state"] in {"unverified", "failed", "stalled"}:
        issues.append("parent_publisher_" + publisher["state"])
    has_history = any(
        history["state"] != "awaiting_first_run" for history in histories.values()
    )
    if issues:
        overall = "attention_needed"
    elif has_history:
        overall = "ready"
    else:
        overall = "ready_waiting_for_first_run"
    return {
        "overallState": overall,
        "issues": issues,
        "householdConfig": {"state": "ready"},
        "projectConfig": config,
        "dataDirectory": data_directory,
        "collectors": collectors,
        "histories": histories,
        "collectorErrorLogs": collector_error_logs,
        "collectorErrorLog": error_log,
        "traffic": traffic,
        "serviceCalendar": calendar_status,
        "parentPublisher": publisher,
    }
