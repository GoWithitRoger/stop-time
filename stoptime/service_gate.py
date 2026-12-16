"""Service-calendar gating that runs before credentials, account context, or any live call."""

from __future__ import annotations

import argparse
import datetime as dt
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, Optional

from stoptime.household import zone
from stoptime.school_calendar import calendar_decision_from_file
from stoptime.errors import StopTimeError
from stoptime.launch_agents import default_schedules
from stoptime.morning_status import MorningStatusStore
from stoptime.run_state import read_run_state
from stoptime.telemetry import parse_server_time
from stoptime.trips import canonical_direction


def service_window_already_attempted(
    previous: Optional[Dict[str, Any]],
    *,
    start: dt.datetime,
    local_now: dt.datetime,
) -> bool:
    """Return whether a terminal non-retry run already claimed this window."""
    if not previous or not previous.get("startedAt") or previous.get("phase") in {"planning", "starting", "tracking"}:
        return False
    if previous.get("exitReason") in {"fatal_error", "interrupted", "credentials_unavailable", "schedule_skip"}:
        return False
    if (previous.get("exitReason") == "startup_timeout"
            and all(previous.get(key) == 0 for key in ("apiResponses", "liveGpsResponses", "samplesLogged"))):
        return False
    started_at = previous["startedAt"]
    if started_at.endswith("Z"):
        started_at = started_at[:-1] + "+00:00"
    previous_start = dt.datetime.fromisoformat(started_at).astimezone(local_now.tzinfo)
    return start <= previous_start <= local_now and previous_start.date() == local_now.date()


@dataclass
class ServiceGate:
    """Outcome of the service-calendar check.

    ``verdict`` is "run", "skip" (outside the service window), "no_service"
    (verified no-service day), or "already_attempted" (this window already ran).
    """

    verdict: str = "run"
    decision: Optional[Dict[str, Any]] = None
    normal_service_day: bool = True
    collection_deadline: Optional[dt.datetime] = None


def _calendar_direction(args: argparse.Namespace) -> str:
    direction = {"TOSCHOOL": "morning", "FROMSCHOOL": "afternoon"}.get(
        re.sub(r"[^A-Z]", "", str(args.trip or "").upper())
    )
    if direction is None:
        raise StopTimeError("--service-calendar requires --trip to_school or from_school.")
    return direction


def _unfinished_morning_tail(
    args: argparse.Namespace, previous: Optional[Dict[str, Any]], local: dt.datetime,
) -> bool:
    """True when a restarted morning run still owes its school-arrival observation."""
    if not (args.observe_through_school and args.journal and previous
            and previous.get("direction") == "toSchool" and previous.get("arrivalConfirmed")
            and (previous.get("phase") in {"starting", "tracking"}
                 or previous.get("exitReason") in {"interrupted", "fatal_error", "credentials_unavailable"})):
        return False
    store = None
    try:
        store = MorningStatusStore(args.journal.expanduser(), read_only=True)
        return store.observation_pending(
            service_date=previous["serviceDate"], journey_id=previous["journeyId"],
            assignment_hash=previous["assignmentTargetHash"], now=local)
    except (OSError, ValueError, sqlite3.Error):
        return False
    finally:
        if store is not None:
            store.close()


def service_calendar_gate(args: argparse.Namespace) -> ServiceGate:
    """Decide from --service-calendar whether this launch should collect."""
    if not args.service_calendar:
        return ServiceGate()
    direction = _calendar_direction(args)
    try:
        decision = calendar_decision_from_file(
            args.service_calendar.expanduser(), dt.datetime.now(dt.timezone.utc), direction
        ) if args.service_calendar.expanduser().exists() else {"status": "unknown", "should_run": True, "start": None, "reason": "missing_calendar"}
    except ValueError as exc:
        raise StopTimeError(f"Invalid service calendar: {exc}") from None
    if decision["status"] == "no_service":
        # A verified no-service day is a canonical status result, but it
        # must remain before credentials, account context, and live calls.
        return ServiceGate("no_service", decision)
    gate = ServiceGate(decision=decision, normal_service_day=decision["status"] != "early_release")
    skip = not decision["should_run"]
    local = dt.datetime.now(zone())
    start_clock = dt.time.fromisoformat(decision["start"]) if decision["start"] else dt.time(*default_schedules()[direction])
    start = dt.datetime.combine(local.date(), start_clock, tzinfo=local.tzinfo)
    window_minutes = args.max_minutes if args.max_minutes is not None else 120.0
    deadline = start + dt.timedelta(minutes=window_minutes)
    skip = skip or local < start or local >= deadline
    previous = read_run_state(args.state_file) if args.state_file else None
    if (previous and previous.get("serviceDate") == local.date().isoformat()
            and previous.get("direction") == canonical_direction(args.trip)
            and (previous.get("phase") in {"starting", "tracking"}
                 or previous.get("exitReason") in {"fatal_error", "interrupted", "credentials_unavailable", "startup_timeout"})):
        original_start = parse_server_time(previous.get("startedAt"))
        if original_start is not None and original_start <= local:
            deadline = min(deadline, original_start + dt.timedelta(minutes=window_minutes))
            skip = skip or local >= deadline
    unfinished_tail = _unfinished_morning_tail(args, previous, local)
    gate.collection_deadline = deadline
    if unfinished_tail:
        skip = not decision["should_run"] or local < start
        gate.collection_deadline = None
    if service_window_already_attempted(previous, start=start, local_now=local) and not unfinished_tail:
        gate.verdict = "already_attempted"
    elif skip:
        gate.verdict = "skip"
    return gate
