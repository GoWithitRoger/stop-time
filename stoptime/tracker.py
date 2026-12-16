"""
Read-only school-bus tracker: the collector.

It reads a bus data source (see ``stoptime.data_source``) and:

  1. Signs in to the source, if the source needs an account.
  2. Reads the approved students.
  3. Reads the selected student's scheduled trips.
  4. Polls the selected vehicle's live GPS position, no faster than every
     30 seconds in normal use.

The collector never creates, approves or changes anything in the source.

Password handling: on macOS, the script can read and save the account password
in the user's Keychain. Otherwise it prompts with getpass. The password is
passed only to the data source and is never put in project configuration, logs,
or command-line arguments.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
from dataclasses import replace
import fcntl  # noqa: F401  (tests patch stoptime.tracker.fcntl)
import getpass
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from stoptime.household import zone
from stoptime.credentials import (
    keychain_available,
    keychain_delete_google_api_key,
    keychain_delete_password,
    keychain_get_google_api_key,
    keychain_get_password,
    keychain_save_google_api_key,
    keychain_save_password,
    read_password_file,
    read_google_api_key_file,
)
from stoptime.data_source import (
    configured_data_source_name,
    load_data_source,
    source_needs_login,
)
from stoptime.errors import DataSourceError, StopTimeError, is_retryable_source_error
from stoptime.availability import ServiceFailureMonitor
from stoptime.calibration_cli import _run_calibration_catch_up
from stoptime.attempts import record_prediction_attempt
from stoptime.cli import MIN_INTERVAL, MIN_SOURCE_INTERVAL, parse_args, validate_args
from stoptime.collection_lifecycle import _close_open_collection_events, post_completion_calibration_hook
from stoptime.forecasting import ForecastIssuancePolicy, OutlookResult
from stoptime.journal import Journal
from stoptime.evidence import (
    freeze_runtime_sources as freeze_prediction_runtime_sources,
)
from stoptime.anchor_events import AnchorEventStore
from stoptime.morning_status import MorningStatusStore
from stoptime.doctor import build_doctor_report
from stoptime.history import CandidateEvaluation, HistoryModel
from stoptime.history_csv import repair_history_csv_tail
from stoptime.launch_agents import (
    LaunchAgentError,
    existing_collector_context,
    existing_collector_identity,
    install_collectors,
)
from stoptime.outcomes import _attempt_config, _persist_issued_outlook  # noqa: F401
from stoptime.reports import history_analysis_summary, list_trips, outlook_envelope, print_doctor_report
from stoptime.run_state import (
    CollectorLease,
    CollectorLeaseUnavailable,
    CollectorRunState,
    read_run_state,
)
from stoptime.sample import build_sample
from stoptime.service_gate import service_calendar_gate
from stoptime.telemetry import collector_telemetry_health, parse_server_time
from stoptime.trips import canonical_direction, choose_student, choose_trip, display_name
from stoptime.watch import run_collection
from stoptime.watch_state import WatchContext, recovery_deadline
from stoptime.eta_policy import as_float
from stoptime.route_matching import RouteMonitor

# Re-exported for existing callers and tests; the watch loop also reaches
# evaluate_route_eta through this module so patches on it take effect.
from stoptime.collection_lifecycle import _catch_up_lifecycle_status  # noqa: F401
from stoptime.eta_policy import (  # noqa: F401
    evaluate_route_eta, outlook_from_evaluation, schedule_evaluation, target_identity_hash,
)
from stoptime.history_csv import append_csv, capture_route_traffic_history  # noqa: F401
from stoptime.outcomes import record_transition_outcome_once  # noqa: F401
from stoptime.route_acquisition import RouteTrafficController, RouteTrafficResult  # noqa: F401
from stoptime.sample import ArrivalDetector, GeofenceDepartureDetector, canonical_telemetry  # noqa: F401
from stoptime.service_gate import service_window_already_attempted  # noqa: F401
from stoptime.telemetry import sample_telemetry_state  # noqa: F401
from stoptime.trips import (  # noqa: F401
    _trip_origin_stop, _trip_target_stop, as_coordinate, assignment_target_hash, trip_assignment_fingerprint,
)
from stoptime.watch_cycles import collector_timeout_outcome  # noqa: F401


freeze_prediction_runtime_sources()


LAUNCH_AGENT_DIR = Path.home() / "Library" / "LaunchAgents"


class CollectorTerminationRequested(RuntimeError):
    """Raised by the stateful-watch SIGTERM handler for orderly shutdown."""


def _request_collector_termination(signum: int, frame: Any) -> None:
    _ = signum, frame
    raise CollectorTerminationRequested()


LEGACY_ROUTE_GEOMETRY_VERSION = "legacy-ordered-geometry-v1"


def local_clock_text(value: Any) -> Optional[str]:
    parsed = parse_server_time(value)
    if parsed is None:
        return None
    return parsed.astimezone().strftime("%I:%M %p").lstrip("0")


def notify_local_alerts(
    codes: str,
    sample: Optional[Dict[str, Any]] = None,
) -> bool:
    """Send one identity-free local macOS notification for new tracker events."""

    labels = {
        "arrival_later_than_schedule": "Predicted arrival is later than schedule.",
        "source_unavailable": "The bus data source is temporarily unavailable; tracking is retrying.",
        "late_departure": "Departure is later than its learned window.",
        "late_route_progress": "The bus is progressing later than its learned route timing.",
        "off_learned_route": "The bus is outside its learned route.",
        "no_live_gps_near_schedule": "No live bus GPS is available near the scheduled stop time.",
        "unusual_dwell": "The bus has an unusually long dwell.",
        "unusual_travel_time": "Travel time is unusually long.",
    }
    messages = []
    for code in codes.split(";"):
        if code == "arrival_later_than_schedule" and sample is not None:
            variance = as_float(sample.get("predictedScheduleVarianceMinutes"))
            if variance is not None and variance > 0:
                messages.append(
                    f"Predicted arrival is about {variance:.0f} minutes later than schedule."
                )
                continue
        if code == "late_route_progress" and sample is not None:
            delay = as_float(sample.get("routeProgressDelayMinutes"))
            if delay is not None and delay > 0:
                messages.append(
                    f"The bus is about {delay:.0f} minutes later than usual at this route stage."
                )
                continue
        if code in labels:
            messages.append(labels[code])
            continue
        arrival_match = re.fullmatch(r"arrival_within_([1-9][0-9]*)_minutes", code)
        if arrival_match:
            arrival = local_clock_text(sample.get("predictedArrivalAt")) if sample else None
            low = local_clock_text(sample.get("predictedArrivalLowAt")) if sample else None
            high = local_clock_text(sample.get("predictedArrivalHighAt")) if sample else None
            if arrival and low and high:
                messages.append(
                    f"Bus arrival is predicted around {arrival} "
                    f"(window {low}–{high})."
                )
            elif arrival:
                messages.append(f"Bus arrival is predicted around {arrival}.")
            else:
                messages.append(
                    f"Bus arrival is predicted within {arrival_match.group(1)} minutes."
                )
    if not messages or sys.platform != "darwin":
        return False
    script = (
        "on run argv\n"
        "display notification (item 2 of argv) with title (item 1 of argv)\n"
        "end run"
    )
    try:
        result = subprocess.run(
            ["osascript", "-e", script, "--", "Stop Time", " ".join(messages)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def deliver_local_notification(
    codes: str,
    sample: Optional[Dict[str, Any]] = None,
    *,
    run_state: Optional[CollectorRunState] = None,
) -> bool:
    """Deliver and journal one coordinate-free local notification attempt."""

    delivered = notify_local_alerts(codes, sample)
    if run_state is not None:
        run_state.record_notification(delivered=delivered)
    return delivered


def print_outlook(outlook: OutlookResult) -> None:
    """Render the canonical outlook without exposing operational samples."""
    payload = outlook.to_dict()
    pieces = [
        f"outlook {payload['outlookKind']}: "
        f"{payload.get('statusReason') or 'current'}",
        f"method={payload.get('method') or 'none'}",
    ]
    if payload.get("method") in {"route_traffic_conditional", "remaining_journey_historical"}:
        pieces.append("conditional route scenario; bus departure/position unconfirmed")
    estimate = payload.get("estimateMinutes")
    if isinstance(estimate, (int, float)):
        pieces.append(f"ETA ~{float(estimate):.0f}m")
    arrival = payload.get("predictedArrivalAt")
    if arrival:
        suffix = (" at the earliest (waiting at preceding stop)"
                  if payload.get("intervalState") == "waiting_at_preceding_stop" else "")
        pieces.append(f"arrival {local_clock_text(arrival) or arrival}{suffix}")
    low, high = payload.get("predictedArrivalLowAt"), payload.get("predictedArrivalHighAt")
    if low or high:
        pieces.append(
            f"window {local_clock_text(low) or low or '?'}–"
            f"{local_clock_text(high) or high or '?'}"
        )
    gps = payload.get("provenance", {}).get("gps", {})
    if gps.get("state") in {"stale", "invalid", "unknown"}:
        pieces.append(f"GPS {gps['state']}")
    traffic = payload.get("provenance", {}).get("traffic", {})
    if isinstance(traffic, dict):
        disposition = str(traffic.get("disposition") or "unavailable")
        if disposition != "used" and payload.get("outlookKind") in {"point_forecast", "bounds_only"}:
            pieces.append("traffic not integrated")
        reasons = [str(code) for code in traffic.get("reasonCodes", []) if str(code)]
        reason = ",".join(dict.fromkeys(reasons))
        if disposition == "used":
            detail = "selected method"
        elif reason:
            detail = reason
        else:
            detail = "no usable traffic evidence"
        state = str(traffic.get("state") or "unknown")
        label = f"traffic={disposition} ({detail}; state {state}"
        duration = traffic.get("durationSeconds")
        if isinstance(duration, (int, float)) and state == "fresh":
            label += f"; ordered-route driving time {float(duration) / 60:.0f}m"
        fetched = traffic.get("fetchedAt")
        source_fix = traffic.get("sourceFixAt")
        last_attempt = traffic.get("lastAttemptAt")
        if fetched:
            label += f"; fetched {local_clock_text(fetched) or fetched}"
        elif last_attempt:
            label += f"; last attempt {local_clock_text(last_attempt) or last_attempt}"
        if source_fix:
            label += f"; source fix {local_clock_text(source_fix) or source_fix}"
        pieces.append(label + ")")
    print(" | ".join(pieces), flush=True)


def print_eta_envelope(envelope: Dict[str, Any]) -> None:
    """Render a read envelope without hiding a valid last-known estimate."""
    health = envelope.get("collectorHealth") or {}
    if health.get("state") in {"stale_gps", "no_current_fix"}:
        age = health.get("observedFixAgeSeconds")
        age_text = f"; latest source fix {float(age) / 60:.0f} minutes old" if isinstance(age, (int, float)) else ""
        print(f"No current vehicle-based ETA is available: GPS {health['state']}{age_text}.", flush=True)
    current = envelope.get("currentOutlook")
    last = envelope.get("lastKnownGoogleEstimate")
    if last and (not current or current.get("method") not in {"google_traffic", "origin_google_traffic", "traffic_plus_stop_dwell", "traffic_adjusted_route", "route_traffic_current"}):
        age = last.get("evidenceAgeSeconds")
        age_text = f"{float(age):.0f}s old" if isinstance(age, (int, float)) else "age unknown"
        state = str(last.get("state") or last.get("reason") or "last_known")
        arrival = last.get("arrivalAt") or "arrival unknown"
        print(
            "last-known Google driving-time estimate: %s (%s; %s) | "
            "Google driving-time estimate to configured Family Stop coordinates; "
            "bus stops/waiting may add time." % (arrival, state, age_text),
            flush=True,
        )
    if current:
        print_outlook(OutlookResult.from_dict(current))


def _emit_no_service_outlook(
    args: argparse.Namespace,
    decision: Dict[str, Any],
    *,
    run_state: Optional[CollectorRunState] = None,
) -> int:
    """Present verified no-service through the canonical outlook contract.

    Calendar no-service is intentionally resolved before authentication and
    collection.  The result is therefore unmatched evidence (no journey ID),
    but it can still be issued and journaled as a status outlook.
    """


    local_now = dt.datetime.now(zone())
    service_date = local_now.date().isoformat()
    raw_direction = str(args.trip or "")
    direction = canonical_direction(raw_direction)
    if direction is None:
        direction = "toSchool" if "TO" in raw_direction.upper() else "fromSchool"
    issued_at = local_now.astimezone(dt.timezone.utc)
    sample = {
        "serviceDate": service_date,
        "telemetryState": "unknown",
        "identityEvidenceState": "missing",
        "observedAt": None,
        "gpsAgeSeconds": None,
        "trafficDisposition": {
            "state": "disabled" if not args.traffic_eta else "unavailable",
            "reasonCodes": ["traffic_disabled" if not args.traffic_eta else "no_service"],
        },
    }
    configured_target_hash = str(
        getattr(args, "target_identity_hash", None)
        or getattr(args, "targetIdentityHash", None)
        or ""
    ).strip() or None
    if configured_target_hash:
        sample["targetIdentityHash"] = configured_target_hash
    evaluation = CandidateEvaluation(
        status="no_service",
        method="none",
        reason="no_service",
        evidence_status="not_applicable",
        baseline_applicability=False,
    )
    journey_id: Optional[str] = None
    opportunity = f"demand:unmatched:no_service:{service_date}:{direction}"
    outlook = outlook_from_evaluation(
        evaluation,
        sample,
        journey_id=journey_id,
        direction=direction,
        issued_at=issued_at,
        trigger="on_demand",
        causes=("on_demand",),
        opportunity_key=opportunity,
    )
    if args.calibration_store:
        post_completion_calibration_hook(
            service_date=service_date,
            calibration_store=Path(args.calibration_store).expanduser() / str(direction),
            journal_path=args.journal,
            direction=direction,
            target_identity=configured_target_hash,
            status="no_service",
            effective_evidence=False,
        )
    policy = ForecastIssuancePolicy()
    issue = policy.decide(outlook, ("on_demand",), issued_at)
    record_prediction_attempt(
        args.journal, producer="no_service", attempted_at=issued_at,
        outlook=outlook, decision=issue, sample=sample, history_model=None,
        config=_attempt_config(args), evaluation=evaluation,
    )
    if args.journal and issue.should_issue:
        journal = Journal(args.journal.expanduser())
        try:
            canonical = replace(
                outlook,
                evidence_reused=issue.evidence_reused,
                source_outlook_id=issue.existing_outlook_id,
            )
            receipt = journal.record_outlook(canonical, issue)
            persisted_id = receipt.get("outlookId") or receipt.get("id")
            if persisted_id:
                persisted = journal.outlook_by_id(
                    str(persisted_id), now=issued_at, max_age_seconds=315360000.0
                )
                if isinstance(persisted, dict):
                    try:
                        outlook = OutlookResult.from_dict(persisted)
                    except (TypeError, ValueError):
                        outlook = replace(canonical, outlook_id=str(persisted_id))
        finally:
            journal.close()
    if args.json:
        payload = outlook.to_dict() if args.watch else outlook_envelope(outlook)
        print(json.dumps(payload, separators=(",", ":")), flush=True)
    else:
        print_outlook(outlook)
    if run_state is not None and args.watch:
        run_state.start(service_date=service_date, direction=direction)
        run_state.finish("no_service")
    return 0


def persisted_or_fresh_envelope(
    outlook: OutlookResult, args: argparse.Namespace, *, now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Use the journal's canonical read projection when one-shot data exists."""
    if args.journal and outlook.journey_id:
        journal = Journal(args.journal.expanduser(), read_only=True)
        try:
            envelope = journal.current_eta_result(
                outlook.journey_id, outlook.service_date, outlook.direction,
                outlook.target_event, now=now, max_age_seconds=180.0,
            )
        finally:
            journal.close()
        if envelope is not None:
            # The journal selector is authoritative: it may retain older
            # traffic, expose a fallback, or suppress everything after a hard
            # invalidation. Never resurrect the just-issued row here.
            return envelope
    return outlook_envelope(outlook)


def current_eta_from_paths(
    direction_value: str, state_path: Path, journal_path: Path,
) -> Dict[str, Any]:
    """Read the exact scoped collector outlook without invoking any provider."""
    direction = canonical_direction(direction_value)
    if direction is None:
        raise StopTimeError("A persisted ETA read requires to_school or from_school.")
    state = read_run_state(state_path)
    today = dt.datetime.now(zone()).date().isoformat()
    if (
        not state
        or state.get("serviceDate") != today
        or state.get("direction") != direction
        or state.get("arrivalConfirmed")
        or not state.get("assignmentTargetHash")
    ):
        raise StopTimeError("No active current ETA is available for that direction.")
    adopted = CollectorRunState(state_path).adopt_active(
        service_date=today,
        direction=direction,
        assignment_target_hash=str(state["assignmentTargetHash"]),
        max_age_seconds=90.0,
    )
    if not adopted:
        raise StopTimeError("The installed collector is not active or its heartbeat is stale.")
    journal = Journal(journal_path, read_only=True)
    try:
        outlook = journal.current_eta_result(
            adopted, today, direction, "geofence", max_age_seconds=180.0
        )
    finally:
        journal.close()
    if outlook is None:
        raise StopTimeError("The active collector has no current valid ETA yet.")
    return {
        **outlook,
        "collectorHealth": collector_telemetry_health(
            state, dt.datetime.now(dt.timezone.utc), grace_seconds=180.0,
        ),
    }


def installed_current_eta(direction_value: str) -> Dict[str, Any]:
    """Read the exact current persisted outlook for one installed collector."""
    direction = canonical_direction(direction_value)
    if direction is None:
        raise StopTimeError("--current-eta requires to_school or from_school.")
    context = existing_collector_context(LAUNCH_AGENT_DIR, direction)
    if context is None:
        raise StopTimeError("No safe installed collector context is available for that direction.")
    return current_eta_from_paths(direction, context["state"], context["journal"])


def apply_installed_collector_defaults(args: argparse.Namespace) -> bool:
    """Default a plain one-shot request to its fixed installed evidence paths."""

    if args.watch or any((args.history, args.journal, args.state_file, args.log)):
        return False
    installed = existing_collector_context(
        LAUNCH_AGENT_DIR, canonical_direction(args.trip) or ""
    )
    if installed is None:
        return False
    args.history = installed["history"]
    args.journal = installed["journal"]
    args.state_file = installed["state"]
    return True


def approved_account_context(
    email: str, password: str, student_selector: Optional[str], *, debug: bool,
    data_source: Optional[str] = None,
) -> Tuple[Any, Dict[str, Any]]:
    """Sign in and select current approved access independently of trips."""
    client = load_data_source(
        configured_data_source_name(data_source), email, password, debug=debug,
    )
    client.sign_in()
    student = choose_student(client.get_students(), student_selector)
    return client, student


def account_context(
    email: str, password: str, student_selector: Optional[str], *, debug: bool,
    allow_unavailable_trips: bool = False, data_source: Optional[str] = None,
) -> Tuple[Any, Dict[str, Any], List[Dict[str, Any]]]:
    client, student = approved_account_context(
        email, password, student_selector, debug=debug, data_source=data_source,
    )
    try:
        trips = client.get_trips(student)
    except DataSourceError as exc:
        if not allow_unavailable_trips or not is_retryable_source_error(exc):
            raise
        trips = []
    return client, student, trips


def _recovery_data_dir(args: argparse.Namespace) -> Optional[Path]:
    path = args.journal or args.state_file
    return path.expanduser().parent if path else None


def _assignment_recovery(args, client, student, direction, email, *, deadline=None) -> None:
    data_dir = _recovery_data_dir(args)
    if data_dir is None or direction not in {"toSchool", "fromSchool"}:
        return
    try:
        from stoptime.vehicle_recovery import mark_assignment_pending, observe_prior_vehicle
        mark_assignment_pending(data_dir, direction, deadline=deadline)
        observe_prior_vehicle(data_dir, client, student, direction, deadline=deadline,
                              account_email=email, student_selector=args.student)
    except (OSError, ValueError, StopTimeError):
        print("Vehicle recovery unavailable; current assignment remains unconfirmed.", file=sys.stderr)


def _retire_assignment_recovery(args, direction) -> None:
    data_dir = _recovery_data_dir(args)
    if data_dir is not None:
        from stoptime.vehicle_recovery import retire_projection
        retire_projection(data_dir, direction)


def _seed_assignment_recovery(args, client, student, trip, live, email) -> None:
    data_dir = _recovery_data_dir(args)
    identity = live.get("_vehicle_identity") if isinstance(live, dict) else None
    if data_dir is None or not isinstance(identity, dict) or identity.get("state") != "matched":
        return
    try:
        from stoptime.vehicle_recovery import seed_verified_assignment
        seed_verified_assignment(data_dir, client, student, trip, live=live,
                                 account_email=email, student_selector=args.student)
    except (OSError, ValueError, StopTimeError):
        print("Verified vehicle recovery context could not be saved.", file=sys.stderr)


def watch_deadline_reached(started_at: float, max_minutes: Optional[float]) -> bool:
    return bool(
        max_minutes is not None
        and time.monotonic() - started_at >= max_minutes * 60
    )


def bounded_watch_sleep(
    seconds: float,
    *,
    started_at: float,
    max_minutes: Optional[float],
    post_arrival_deadline: Optional[float] = None,
) -> None:
    """Sleep without stepping past the active collection deadline."""

    delay = max(0.0, float(seconds))
    if max_minutes is None and post_arrival_deadline is None:
        time.sleep(delay)
        return
    now = time.monotonic()
    deadlines: List[float] = []
    if max_minutes is not None:
        deadlines.append(started_at + max_minutes * 60.0)
    if post_arrival_deadline is not None:
        deadlines.append(post_arrival_deadline)
    remaining = min(deadlines) - now
    if remaining <= 0:
        return
    time.sleep(min(delay, remaining))


# Descriptive aliases used by local catch-up/test integrations.
run_post_completion_calibration = post_completion_calibration_hook
daily_calibration_hook = post_completion_calibration_hook


def record_anchor_sample(journal_path, sample, *, service_date, direction,
                         journey_id, assignment_hash, explicit_entries=(), current_match=None):
    """Optional alert side effect, independent of ETA and arrival outcomes."""
    store = None
    try:
        store = AnchorEventStore(journal_path, initialize=True)
        return store.record_sample(
            sample, service_date=service_date, direction=direction,
            journey_id=journey_id, assignment_hash=assignment_hash,
            explicit_entries=explicit_entries, current_match=current_match,
        )
    except (OSError, ValueError, sqlite3.Error):
        # Alert persistence must not stop the read-only collector or alter ETA.
        # The publisher treats a missing/incompatible alert store as unavailable.
        return []
    finally:
        if store is not None:
            store.close()


def prepare_error_log(path: Path) -> None:
    """Securely truncate one collector's launchd stderr log for the new run."""

    path = Path(path).expanduser()
    if path.exists() and (not path.is_file() or path.is_symlink()):
        raise StopTimeError("Collector error-log path is not a safe regular file.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise StopTimeError(f"Could not prepare collector error log: {exc}") from None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise StopTimeError("Collector error-log path is not a regular file.")
        os.fchmod(descriptor, 0o600)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def emit_transient_api_retry(
    *,
    args: argparse.Namespace,
    monitor: ServiceFailureMonitor,
    stage: str,
    run_state: Optional[CollectorRunState] = None,
) -> None:
    if run_state is not None:
        run_state.record_transient_failure(stage)
    alert = monitor.update(failed=True)
    active_code = str(alert["active"] or "")
    new_code = str(alert["new"] or "")
    message = "The bus data source is temporarily unavailable; the tracker will retry."
    if args.json:
        print(
            json.dumps(
                {
                    "observedAt": dt.datetime.now().astimezone().isoformat(
                        timespec="seconds"
                    ),
                    "event": "source_retry",
                    "stage": stage,
                    "message": message,
                    "alertCodes": active_code,
                    "newAlertCodes": new_code,
                },
                separators=(",", ":"),
            ),
            flush=True,
        )
    else:
        alert_text = " ALERT: The bus data source remains unavailable." if active_code else ""
        print(message + alert_text, flush=True)
    if args.notify and new_code:
        if not deliver_local_notification(
            new_code, run_state=run_state
        ) and args.debug:
            print("[debug] Could not deliver local macOS notification.", file=sys.stderr)


def _save_google_api_key() -> int:
    api_key = getpass.getpass("Google Routes API key: ")
    keychain_save_google_api_key(api_key)
    print("Saved the Google Routes API key in macOS Keychain.")
    return 0


def _forget_google_api_key() -> int:
    removed = keychain_delete_google_api_key()
    message = (
        "Removed the saved Google Routes API key."
        if removed
        else "No saved Google Routes API key was found."
    )
    print(message)
    return 0


def _prompt_missing(value: str, missing_message: str, prompt: str) -> str:
    if value:
        return value
    if not sys.stdin.isatty():
        raise StopTimeError(missing_message)
    return input(prompt).strip()


def _install_collectors(args: argparse.Namespace) -> int:
    if args.leg_traffic_profile != "disabled" and not args.traffic_eta:
        raise StopTimeError("--leg-traffic-profile requires --traffic-eta when installing collectors.")
    project_dir = Path(__file__).resolve().parent.parent
    data_dir = Path.home() / ".local" / "share" / "stop-time"
    launch_agent_dir = Path.home() / "Library" / "LaunchAgents"
    existing = existing_collector_identity(launch_agent_dir)
    email = (args.email or (existing[0] if existing else "")).strip()
    student = (args.student or (existing[1] if existing else "")).strip()
    email = _prompt_missing(
        email,
        "--email is required to install collectors when no existing setup can be reused.",
        "Portal email: ")
    student = _prompt_missing(
        student,
        "--student is required to install collectors when no existing setup can be reused.",
        "Approved student name or ID selector: ")
    if args.traffic_eta:
        if args.no_keychain:
            raise StopTimeError(
                "Scheduled traffic ETA requires a Google Routes API key saved in macOS Keychain."
            )
        if not keychain_get_google_api_key():
            raise StopTimeError(
                "Save a Google Routes API key with --save-google-api-key before installing traffic-enabled collectors."
            )
    try:
        install_collectors(
            project_dir=project_dir,
            data_dir=data_dir,
            launch_agent_dir=launch_agent_dir,
            uid=os.getuid(),
            email=email,
            student=student,
            traffic_eta=args.traffic_eta,
            leg_traffic_profile=args.leg_traffic_profile,
            service_calendar=data_dir / "service-calendar.json",
            route_plan=args.route_plan,
            journal=data_dir / "observations.sqlite3",
            until_departure=True,
        )
    except (ValueError, LaunchAgentError, OSError, subprocess.SubprocessError) as exc:
        raise StopTimeError(str(exc)) from None
    print(
        "Installed and loaded the weekday morning and afternoon collectors. "
        "Run --doctor to verify them."
    )
    return 0


def _current_eta(args: argparse.Namespace) -> int:
    """Print the persisted ETA of an installed (or explicitly named) collector."""
    direction = args.current_eta or args.trip
    if args.current_eta or (args.state_file is None and args.journal is None):
        outlook = installed_current_eta(direction)
    elif args.state_file is not None and args.journal is not None:
        outlook = current_eta_from_paths(direction, args.state_file, args.journal)
    else:
        raise StopTimeError("A local ETA read needs both --state-file and --journal.")
    if args.json:
        print(json.dumps(outlook, separators=(",", ":")))
    else:
        print_eta_envelope(outlook)
    return 0


def _resolve_traffic_api_key(args: argparse.Namespace) -> None:
    if args.traffic_eta and args.google_api_key_file is not None:
        args.google_api_key = read_google_api_key_file(args.google_api_key_file)
    if args.traffic_eta and not args.google_api_key and not args.no_keychain:
        args.google_api_key = keychain_get_google_api_key()
    if args.traffic_eta and not args.google_api_key:
        raise StopTimeError(
            "--traffic-eta requires a Google Routes API key in macOS Keychain, "
            "GOOGLE_MAPS_API_KEY, or --google-api-key."
        )


def _doctor(args: argparse.Namespace) -> int:
    report = build_doctor_report(
        project_dir=Path(__file__).resolve().parent.parent,
        data_dir=Path.home() / ".local" / "share" / "stop-time",
        launch_agent_dir=Path.home() / "Library" / "LaunchAgents",
        uid=os.getuid(),
        google_routes_key_checker=lambda: bool(args.google_api_key) if args.google_api_key_file else bool(keychain_get_google_api_key()),
        service_calendar=(Path.home() / ".local/share/stop-time/service-calendar.json") if (Path.home() / ".local/share/stop-time/service-calendar.json").exists() else None,
        journal=Path.home() / ".local/share/stop-time/observations.sqlite3",
        until_departure=True,
    )
    if args.json:
        print(json.dumps(report, separators=(",", ":")))
    else:
        print_doctor_report(report)
    return 0 if report["overallState"] != "attention_needed" else 1


def _print_history_analysis(history: HistoryModel, summary: Dict[str, Any]) -> None:
    print(f"Completed runs: {history.completed_runs}")
    print(f"Training points: {history.training_points}")
    for journey in summary["journeys"]:
        first_fix = local_clock_text(journey["firstTrackedFixAt"])
        arrival = local_clock_text(journey["actualArrivalAt"])
        print(
            f"Journey {journey['serviceDate']}: "
            f"first tracked {first_fix or '-'}, arrived {arrival or '-'}, "
            f"observed {journey['observedDurationMinutes']:.1f}m across "
            f"{journey['distinctGpsFixes']} distinct GPS fixes "
            f"({journey['tripType']} {journey['route_label']}/{journey['run_label']})"
        )
    for profile in summary["routeTimingProfiles"]:
        print(
            f"Route timing: {profile['evidenceState']}, "
            f"{profile['journeys']} journeys, typically arrives "
            f"{profile['typicalArrivalTime']} "
            f"({profile['arrivalWindowStart']}–{profile['arrivalWindowEnd']}), "
            f"tracked duration {profile['typicalTrackedDurationMinutes']:.1f}m "
            f"({profile['trackedDurationLowMinutes']:.1f}–"
            f"{profile['trackedDurationHighMinutes']:.1f}m) "
            f"({profile['tripType']} {profile['route_label']}/"
            f"{profile['run_label']})"
        )
    print(f"Confirmed learned stops: {summary['confirmedLearnedStops']}")
    print(f"Provisional learned stops: {summary['provisionalLearnedStops']}")
    print(f"Confirmed departure anchors: {summary['confirmedDepartureAnchors']}")
    print(f"Provisional departure anchors: {summary['provisionalDepartureAnchors']}")
    for stop in summary["learnedStops"]:
        print(
            f"Learned stop #{stop['positionBeforeTarget']} before target: "
            f"{stop['evidenceState']}, {stop['journeys']} journeys, "
            f"typically {stop['typicalMinutesBeforeTarget']:.1f}m before target, "
            f"{stop['typicalDwellSeconds']:.0f}s dwell "
            f"({stop['tripType']} {stop['route_label']}/{stop['run_label']})"
        )
    for anchor in summary["departureAnchors"]:
        print(
            f"Departure anchor: {anchor['evidenceState']}, "
            f"{anchor['journeys']} journeys, typically "
            f"{anchor['typicalDepartureTime']} "
            f"({anchor['departureWindowStart']}–{anchor['departureWindowEnd']}) "
            f"({anchor['tripType']} {anchor['route_label']}/{anchor['run_label']})"
        )


def _analyze_history(args: argparse.Namespace) -> int:
    try:
        history = HistoryModel.from_csv(args.analyze_history)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise StopTimeError(f"Could not analyze history log {args.analyze_history}: {exc}") from None
    summary = history_analysis_summary(history)
    if args.json:
        print(json.dumps(summary, separators=(",", ":")))
    else:
        _print_history_analysis(history, summary)
    return 0


def _start_run_state(
    args: argparse.Namespace, run_state: Optional[CollectorRunState],
) -> Tuple[str, Optional[dt.datetime], Optional[dt.datetime]]:
    """Start (or resume) the v5 run state; returns the journey ID it provides.

    Identity is not known until the authorized trip is selected, so the
    watch binds the exact assignment after that boundary.  Also returns the
    original morning start and observation deadline of a resumed run.
    """
    journey_id = str(uuid.uuid4())
    original_morning_start = original_morning_deadline = None
    if run_state is not None and args.watch:
        startup_direction = canonical_direction(args.trip)
        startup_service_date = dt.datetime.now(zone()).date().isoformat()
        journey_id = run_state.start(service_date=startup_service_date, direction=startup_direction)
        if args.observe_through_school:
            saved = run_state.current_state() or {}
            original_morning_start = parse_server_time(saved.get("startedAt"))
            store = None
            try:
                store = MorningStatusStore(args.journal.expanduser(), read_only=True)
                original_morning_deadline = store.observation_deadline(
                    service_date=startup_service_date, journey_id=journey_id,
                    assignment_hash=saved.get("assignmentTargetHash"))
            except (OSError, ValueError, sqlite3.Error):
                pass
            finally:
                if store is not None:
                    store.close()
    return journey_id, original_morning_start, original_morning_deadline


def _load_history(args: argparse.Namespace) -> Tuple[HistoryModel, RouteMonitor]:
    # A direct provider estimate is valid with no learned route history.
    history_model = HistoryModel([], 0)
    route_monitor = RouteMonitor(history_model.local_timezone)
    apply_installed_collector_defaults(args)
    for log_path in {path for path in (args.log, args.post_arrival_log) if path}:
        repair_history_csv_tail(log_path)
    history_path = args.history
    if history_path is None and args.log and args.log.expanduser().exists():
        history_path = args.log
    if history_path:
        try:
            history_model = HistoryModel.from_csv(history_path)
            route_monitor = RouteMonitor(history_model.local_timezone)
        except (OSError, UnicodeError, csv.Error) as exc:
            raise StopTimeError(f"Could not load history model {history_path}: {exc}") from None
    return history_model, route_monitor


def _resolve_password(args: argparse.Namespace, email: str) -> str:
    password: Optional[str] = (read_password_file(args.password_file)
                               if args.password_file is not None else None)
    if password is None and not args.no_keychain and not args.save_password:
        password = keychain_get_password(email)
        if password and not args.json:
            print("Using the portal password saved in macOS Keychain.", file=sys.stderr)

    if password is None:
        password = getpass.getpass("Portal password: ")
        if not password:
            raise StopTimeError("Password cannot be empty.")

        save_to_keychain = args.save_password
        if not args.no_keychain and not args.save_password and keychain_available() and sys.stdin.isatty():
            answer = input("Save this password in macOS Keychain for future runs? [y/N]: ").strip().casefold()
            save_to_keychain = answer in ("y", "yes")
        if save_to_keychain:
            keychain_save_password(email, password)
            if not args.json:
                print("Saved the portal password in macOS Keychain.", file=sys.stderr)
    return password


def _initial_watch_start(
    args: argparse.Namespace,
    run_state: Optional[CollectorRunState],
    calendar_collection_deadline: Optional[dt.datetime],
) -> float:
    """Monotonic start of the collection window, honoring a resumed run and the calendar."""
    watch_started_at = time.monotonic()
    if args.watch and run_state is not None and args.max_minutes is not None:
        saved = run_state.current_state() or {}
        started = parse_server_time(saved.get("startedAt"))
        if started is not None:
            elapsed = max(0.0, (dt.datetime.now(dt.timezone.utc) - started).total_seconds())
            watch_started_at -= elapsed
    if args.watch and args.max_minutes is not None and calendar_collection_deadline is not None:
        remaining = (calendar_collection_deadline - dt.datetime.now(dt.timezone.utc)).total_seconds()
        watch_started_at = min(watch_started_at, time.monotonic() + remaining - args.max_minutes * 60)
    return watch_started_at


def _open_session(
    args: argparse.Namespace,
    run_state: Optional[CollectorRunState],
    email: str,
    password: str,
    watch_started_at: float,
    api_failure_monitor: ServiceFailureMonitor,
) -> Optional[Tuple[Any, Dict[str, Any], List[Dict[str, Any]]]]:
    """Sign in and read trips, retrying transient failures in watch mode.

    Returns None when the watch ran out of time before the account was readable.
    """
    client = student = None
    while True:
        if args.watch and watch_deadline_reached(
            watch_started_at,
            args.max_minutes,
        ):
            if run_state is not None:
                run_state.finish("startup_timeout")
            return None
        try:
            if client is None:
                context_options: Dict[str, Any] = {"allow_unavailable_trips": True} if args.watch else {}
                if getattr(args, "data_source", None):
                    context_options["data_source"] = args.data_source
                client, student, trips = account_context(
                    email, password, args.student, debug=args.debug, **context_options,
                )
            else:
                try:
                    trips = client.get_trips(student)
                except DataSourceError as exc:
                    if not args.watch or not is_retryable_source_error(exc):
                        raise
                    trips = []
            if args.watch and not trips:
                emit_transient_api_retry(
                    args=args, monitor=api_failure_monitor,
                    stage="startup_trips", run_state=run_state,
                )
                _assignment_recovery(args, client, student, canonical_direction(args.trip), email,
                                     deadline=recovery_deadline(args, watch_started_at))
                bounded_watch_sleep(max(30.0, args.interval), started_at=watch_started_at,
                                    max_minutes=args.max_minutes)
                continue
            api_failure_monitor.update(failed=False)
            return client, student, trips
        except DataSourceError as exc:
            if not args.watch or not is_retryable_source_error(exc):
                raise
            emit_transient_api_retry(
                args=args,
                monitor=api_failure_monitor,
                stage="startup",
                run_state=run_state,
            )
            if watch_deadline_reached(watch_started_at, args.max_minutes):
                if run_state is not None:
                    run_state.finish("startup_timeout")
                return None
            bounded_watch_sleep(
                min(30.0, max(MIN_INTERVAL, args.interval)),
                started_at=watch_started_at,
                max_minutes=args.max_minutes,
            )


def _preflight(
    args: argparse.Namespace, client: Any, student: Dict[str, Any], trips: List[Dict[str, Any]],
) -> int:
    if not trips:
        raise StopTimeError(
            "Preflight authenticated successfully, but no transportation trips were available."
        )
    result = {"status": "ok", "tripCount": len(trips)}
    if args.trip:
        selected_trip = choose_trip(trips, args.trip)
        live = client.get_live_bus(student, selected_trip)
        result["liveEndpointChecked"] = True
        result["liveTelemetryState"] = (
            build_sample(selected_trip, live)["telemetryState"]
            if live is not None
            else "no_current_fix"
        )
    if args.json:
        print(json.dumps(result, separators=(",", ":")))
    else:
        message = (
            "Preflight passed: authentication, authorized-student access, "
            f"and {len(trips)} available trip(s) verified."
        )
        if args.trip:
            message += (
                " The selected trip's live endpoint responded; telemetry state is "
                f"{result['liveTelemetryState']}."
            )
        print(message)
    return 0


def _run(args: argparse.Namespace, run_state: Optional[CollectorRunState]) -> int:
    validate_args(args)
    source_name = configured_data_source_name(getattr(args, "data_source", None))
    if source_name not in ("", "demo") and args.interval < MIN_SOURCE_INTERVAL:
        raise StopTimeError(
            f"Refusing --interval below {MIN_SOURCE_INTERVAL:g} seconds for a real data source. "
            "Faster polling is allowed only with the simulated demo source."
        )
    if args.error_log:
        prepare_error_log(args.error_log)
    if args.save_google_api_key:
        return _save_google_api_key()
    if args.forget_google_api_key:
        return _forget_google_api_key()
    if args.install_collectors:
        return _install_collectors(args)
    if args.current_eta or (args.trip and not args.watch and not args.refresh_eta
                            and not args.list_trips and not args.preflight):
        return _current_eta(args)
    _resolve_traffic_api_key(args)
    if args.doctor:
        return _doctor(args)
    if args.analyze_history:
        return _analyze_history(args)

    gate = service_calendar_gate(args)
    if gate.verdict == "no_service":
        return _emit_no_service_outlook(args, gate.decision, run_state=run_state)
    if gate.verdict == "already_attempted":
        print(json.dumps({"event": "collection_skipped", "reason": "service_window_already_attempted"}))
        return 0
    if gate.verdict == "skip":
        print(json.dumps({"event": "collection_skipped", "serviceCalendar": gate.decision}))
        return 0

    journey_id, original_morning_start, original_morning_deadline = _start_run_state(args, run_state)
    history_model, route_monitor = _load_history(args)
    needs_login = source_needs_login(configured_data_source_name(getattr(args, "data_source", None)))
    email = (args.email or "").strip()
    if not email and needs_login:
        if not sys.stdin.isatty():
            raise StopTimeError("--email is required when stdin is not interactive.")
        email = input("Portal email: ").strip()
    if args.forget_password:
        removed = keychain_delete_password(email)
        message = "Removed the saved portal password." if removed else "No saved portal password was found."
        print(message)
        return 0
    password = _resolve_password(args, email) if needs_login else ""
    watch_started_at = _initial_watch_start(args, run_state, gate.collection_deadline)
    api_failure_monitor = ServiceFailureMonitor()
    session = _open_session(args, run_state, email, password, watch_started_at, api_failure_monitor)
    if session is None:
        return 2
    client, student, trips = session
    if args.preflight:
        return _preflight(args, client, student, trips)
    if not args.json:
        print(f"Authorized student: {display_name(student)}", file=sys.stderr)
    if args.list_trips:
        list_trips(trips, json_output=args.json)
        return 0
    ctx = WatchContext(
        tk=sys.modules[__name__], args=args, run_state=run_state, client=client, student=student,
        email=email, history_model=history_model, api_failure_monitor=api_failure_monitor,
        watch_started_at=watch_started_at, normal_service_day=gate.normal_service_day,
    )
    return run_collection(
        ctx, trips, journey_id=journey_id, route_monitor=route_monitor,
        original_morning_start=original_morning_start,
        original_morning_deadline=original_morning_deadline,
    )


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.calibration_catch_up:
        # This branch must precede leases, run-state loading, credential
        # discovery, provider setup, and all collector lifecycle handling.
        return _run_calibration_catch_up(args)
    lease = (
        CollectorLease(args.state_file)
        if args.state_file and args.watch and not args.list_trips
        else None
    )
    if lease is not None:
        try:
            lease.acquire()
        except CollectorLeaseUnavailable:
            raise StopTimeError(
                "Another collector is already using this state file; refusing an overlapping run."
            ) from None
        except OSError:
            raise StopTimeError("Could not acquire the private collector lease.") from None
    run_state = CollectorRunState(args.state_file, observe_through_school=args.observe_through_school) if args.state_file else None
    previous_sigterm: Any = None
    sigterm_handler_installed = False
    if run_state is not None and args.watch:
        try:
            previous_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _request_collector_termination)
            sigterm_handler_installed = True
        except (AttributeError, OSError, ValueError):
            pass
    try:
        return _run(args, run_state)
    except CollectorTerminationRequested:
        saved = read_run_state(args.state_file) if args.state_file else None
        _close_open_collection_events(
            args.journal,
            reason="interrupted",
            journey_id=saved.get("journeyId") if saved else None,
        )
        if run_state is not None:
            try:
                run_state.finish("interrupted")
            except OSError:
                pass
        return 128 + signal.SIGTERM
    except KeyboardInterrupt:
        saved = read_run_state(args.state_file) if args.state_file else None
        _close_open_collection_events(
            args.journal,
            reason="interrupted",
            journey_id=saved.get("journeyId") if saved else None,
        )
        if run_state is not None:
            try:
                run_state.finish("interrupted")
            except OSError:
                pass
        raise
    except Exception:
        saved = read_run_state(args.state_file) if args.state_file else None
        _close_open_collection_events(
            args.journal,
            reason="fatal_error",
            journey_id=saved.get("journeyId") if saved else None,
        )
        if run_state is not None:
            try:
                run_state.fail()
            except OSError:
                pass
        raise
    finally:
        if sigterm_handler_installed:
            try:
                signal.signal(signal.SIGTERM, previous_sigterm)
            except (AttributeError, OSError, ValueError):
                pass
        if lease is not None:
            lease.release()


CRASH_RESTART_LIMIT = 5
CRASH_RESTART_DELAY_SECONDS = 30.0


def main_with_crash_restarts(argv: Optional[List[str]] = None) -> int:
    """Run ``main``, restarting a scheduled watch collector after a crash.

    Only an unexpected error restarts the collector; every ordinary outcome,
    including the non-zero ones, returns as before. A restarted run resumes
    the same journey and its original deadline from the state file. The
    limit stops an error that repeats on every start from looping.
    """
    restarts = 0
    while True:
        try:
            return main(argv)
        except StopTimeError:
            raise
        except Exception:
            args = parse_args(argv)
            if not (args.watch and args.state_file) or restarts >= CRASH_RESTART_LIMIT:
                raise
            restarts += 1
            traceback.print_exc()
            print(
                f"Collector restarting after an unexpected error "
                f"(restart {restarts} of {CRASH_RESTART_LIMIT}).",
                file=sys.stderr, flush=True,
            )
            time.sleep(CRASH_RESTART_DELAY_SECONDS)


def cli() -> None:
    """Run ``main`` as the command line and exit with its status."""
    try:
        raise SystemExit(main_with_crash_restarts())
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        raise SystemExit(130)
    except StopTimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    cli()
