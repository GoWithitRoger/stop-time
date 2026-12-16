"""Anonymous parent snapshot and optional emitted-event HTTPS relay.

This module never signs in to the data source, reads trajectories, detects bus
transitions, or estimates arrival. Only the journal's exact-scope emitted
outlook can supply an ETA. Local writes are limited to event acknowledgment
metadata and a bounded owner-only publisher health receipt.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import plistlib
import sqlite3
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from stoptime.household import household
from stoptime.household import zone
from stoptime.school_calendar import calendar_decision_from_file
from stoptime.journal import Journal
from stoptime.morning_status import MorningStatusStore
from stoptime.anchor_events import AnchorEventStore, KINDS, REMINDER_KINDS, capability_assignment_hashes
from stoptime.run_state import read_run_state
from stoptime.forecasting import PARENT_DELIVERY_ALLOWANCE_SECONDS, future_traffic_max_age_seconds
from stoptime.traffic_summary import traffic_summary
from stoptime.telemetry import MAX_FRESH_FIX_AGE_SECONDS, NORMAL_HEARTBEAT_AGE_SECONDS

DIRECTIONS = {"toSchool": "morning", "fromSchool": "afternoon"}
UTC = dt.timezone.utc
MAX_PUBLISH_EVENTS = len(KINDS) + len(REMINDER_KINDS)
PUBLISHER_STATE_FILE = "parent-publisher-state.json"
PUBLISHER_ERROR_CODES = frozenset({"upload_failed", "source_unavailable", "event_ack_persist_failed", "publisher_failed",
    "upload_timeout", "upload_dns_failed", "upload_connect_failed", "upload_tls_failed",
    "upload_http_auth_failed", "upload_http_rate_limited", "upload_http_snapshot_conflict",
    "upload_http_snapshot_rejected", "upload_http_server_error", "upload_http_error", "upload_redirect_rejected", "upload_ack_invalid", "publisher_receipt_persist_failed"})
PUBLISHER_OUTCOMES = frozenset({"attempting", "succeeded", "failed"})


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(UTC) if result.utcoffset() is not None else None
    except ValueError:
        return None


def iso(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z") if value else None


def empty_trip(state="waiting", notice="not_started", updated=None):
    return {"state": state, "updatedAt": iso(updated), "expiresAt": None,
            "arrival": None, "assumedDepartureAt": None, "basis": "none", "notice": notice}


def project_outlook(run, outlook, now):
    """Literal allowlist. Arbitrary provider strings and identities never escape."""
    updated = timestamp(run.get("lastSuccessfulApiAt"))
    trip = empty_trip("unavailable", "collecting", updated)
    if not isinstance(outlook, dict):
        return trip
    kind, method = outlook.get("outlookKind"), outlook.get("method")
    day = now.astimezone(zone()).date().isoformat()
    if (outlook.get("serviceDate") not in {None, day}
            or run.get("journeyId") and outlook.get("journeyId") not in {None, run["journeyId"]}
            or run.get("direction") and outlook.get("direction") not in {None, run["direction"]}
            or outlook.get("targetEvent") not in {None, "geofence"}):
        return trip
    if kind == "observed_arrival":
        # The canonical read may expire a terminal row after post-arrival tail
        # observations. Only the dedicated validated outcome branch below is
        # allowed to assert arrival.
        return trip
    # An original forecast remains useful after its freshness boundary. Safety
    # invalidation is authoritative; ordinary age only changes its label.
    if outlook.get("currentState") not in {"current", "expired"}:
        return trip
    if outlook.get("statusReason") in {"identity_invalidated", "lifecycle_invalidated",
            "terminal_lifecycle", "provider_invalidated", "prediction_quarantined",
            "assignment_target_invalidated", "invalid_telemetry"}:
        return trip
    if kind == "overdue_arrival_unknown":
        return empty_trip("delayed", "arrival_unknown", updated)
    if kind not in {"point_forecast", "bounds_only"}:
        # In particular, a declared schedule is never relabeled as an ETA.
        return trip
    bases = {"route_traffic_current": "movement_traffic", "google_traffic": "movement_traffic",
             "traffic_adjusted_route": "movement_traffic", "traffic_plus_stop_dwell": "movement_traffic",
             "route_history_current": "movement_history", "historical_route": "movement_history",
             "movement_adjusted_route": "movement_history", "cold_start_movement": "movement",
             "route_traffic_conditional": "traffic_scenario", "origin_google_traffic": "traffic_scenario",
             "remaining_journey_historical": "history_scenario", "historical_arrival_baseline": "past_trips"}
    basis = bases.get(method)
    if basis is None:
        return trip
    provenance = outlook.get("provenance") or {}
    identity, lifecycle, route = (provenance.get(key) or {} for key in ("identity", "lifecycle", "route"))
    if (identity.get("state") in {"invalid", "mismatch", "mismatched", "quarantined"}
            or any(lifecycle.get(key) for key in ("quarantined", "assignmentChanged", "targetChanged", "arrivalConfirmed"))
            or route.get("incompatible") or route.get("state") in {"incompatible", "ambiguous"}):
        return trip
    if method == "route_traffic_conditional" and ((provenance.get("history") or {}).get("residualJourneys", 0) >= 1
            or (provenance.get("remainingJourney") or {}).get("compositionVersion") == "predeparture-arrival-traffic-v5"):
        basis = "history_traffic_scenario"
    conditional = basis in {"traffic_scenario", "history_scenario", "history_traffic_scenario"}
    preliminary = basis == "past_trips"
    clocks = [timestamp(outlook.get("issuedAt"))]
    if clocks[0] is None or clocks[0] > now or clocks[0].astimezone(zone()).date().isoformat() != day:
        return trip
    traffic = provenance.get("traffic") or {}
    forecast_age = future_traffic_max_age_seconds(traffic, now) if method == "route_traffic_conditional" else None
    # expiry is the evidence-age limit; boundary is a clock the estimate can
    # never outlive (validity window, provider departure, arrival edge).
    expiry = clocks[0] + dt.timedelta(seconds=600 if preliminary or forecast_age is not None else 180)
    boundary = None
    if preliminary:
        boundary = timestamp((provenance.get("remainingJourney") or {}).get("validUntil"))
    if basis.startswith("movement"):
        fix = timestamp((provenance.get("gps") or {}).get("fixAt")) or timestamp(traffic.get("sourceFixAt"))
        if fix is None or fix > now:
            return trip
        # Same limit the collector uses to call a fix fresh, so a slow provider
        # feed it still accepts cannot make the page show 'Last estimate'.
        expiry = min(expiry, fix + dt.timedelta(seconds=MAX_FRESH_FIX_AGE_SECONDS))
    traffic_checked = None
    if "traffic" in basis:
        traffic = provenance.get("traffic") or {}
        # Availability alone must not produce a 'using traffic' label.
        fetched = timestamp(traffic.get("fetchedAt"))
        if traffic.get("disposition") != "used" or fetched is None or fetched > now:
            return trip
        traffic_checked = fetched
        expiry = min(expiry, fetched + dt.timedelta(seconds=forecast_age or 180))
        departure = timestamp(traffic.get("providerDepartureAt"))
        if forecast_age is not None and departure is not None:
            boundary = min(boundary or departure, departure)
    point = timestamp(outlook.get("predictedArrivalAt"))
    low = timestamp(outlook.get("predictedArrivalLowAt"))
    high = timestamp(outlook.get("predictedArrivalHighAt"))
    if ((low and high and low > high)
            or (point and (low and point < low or high and point > high))
            or any(value and value.astimezone(zone()).date().isoformat() != day for value in (point, low, high))):
        return trip
    if not point and not (low and high):
        return trip
    edge = high or point
    if edge:
        boundary = min(boundary or edge, edge)
    # This projection labels evidence by its own age limit. The published
    # expiry adds the time a replacement needs to reach the page (one publish
    # plus one page refresh), so a refresh that was on time is not shown as
    # "Last estimate" while it is in transit. Boundaries are never extended,
    # and the 600-second issue horizon the Worker and reminders enforce holds.
    published = min(expiry + dt.timedelta(seconds=PARENT_DELIVERY_ALLOWANCE_SECONDS),
                    clocks[0] + dt.timedelta(seconds=600))
    if boundary is not None:
        expiry, published = min(expiry, boundary), min(published, boundary)
    assumed = None
    if conditional or preliminary:
        remaining = provenance.get("remainingJourney") or {}
        assumed = timestamp(remaining.get("departureAssumedAt"))
        if assumed is None and conditional:
            assumed = timestamp((provenance.get("traffic") or {}).get("requestDepartureAt"))
        if assumed is None and conditional:
            return trip
    # updatedAt is the forecast's immutable issue clock, never the publisher
    # heartbeat or a newer successful API response.
    trip["updatedAt"] = iso(clocks[0])
    passed = (point is not None and point <= now) or (high is not None and high <= now)
    limited = outlook.get("currentState") != "current" or outlook.get("statusReason") == "last_useful_estimate" or expiry <= now or passed
    trip.update(state="stale" if limited else "preliminary" if preliminary else "conditional" if conditional else "live", expiresAt=iso(published),
                arrival={"pointAt": iso(point), "lowAt": iso(low), "highAt": iso(high),
                         "target": "near_stop", "provisional": outlook.get("intervalState") != "calibrated"},
                assumedDepartureAt=iso(assumed), basis=basis, notice="arrival_unknown" if passed else "no_live_update" if limited else None)
    if traffic_checked is not None:
        trip["trafficCheckedAt"] = iso(traffic_checked)
        summary = traffic_summary(provenance, now=now)
        if summary is not None:
            trip["trafficSummary"] = summary
    return trip


def morning_status(data_dir, journal, run, day, now, pickup_at):
    """Project only ordered, validated morning events; omit private scope."""
    if pickup_at is None or pickup_at > now or pickup_at.astimezone(zone()).date().isoformat() != day:
        return None
    result = {"state": "pickup_arrived", "updatedAt": iso(pickup_at)}
    outcome = journal.confirmed_transition_outcome(run["journeyId"], day, "toSchool", "departure")
    departure = timestamp((outcome or {}).get("actual_at"))
    if departure is None or not pickup_at < departure <= now:
        return result
    result = {"state": "pickup_departed", "updatedAt": iso(departure)}
    store = None
    try:
        store = MorningStatusStore(data_dir / "observations.sqlite3", read_only=True)
        school = store.school_arrival(service_date=day, journey_id=run["journeyId"],
                                      assignment_hash=run["assignmentTargetHash"],
                                      pickup_at=pickup_at, departure_at=departure, now=now)
        if school:
            result = {"state": "school_arrived", "updatedAt": iso(school)}
    except (OSError, ValueError, sqlite3.Error):
        pass
    finally:
        if store is not None:
            store.close()
    return result


def alert_availability(data_dir, now):
    """Read capability independently of whether a current ETA journal exists."""
    result = dict.fromkeys(KINDS, False)
    store = None
    try:
        store = AnchorEventStore(data_dir / "observations.sqlite3", read_only=True)
        configured = capability_assignment_hashes(data_dir, store, now)
        result.update(store.availability(assignment_hashes=configured))
        result.update(store.reminder_availability(now))
    except (OSError, ValueError, sqlite3.Error):
        pass
    finally:
        if store is not None:
            store.close()
    return result


def collector_health(data_dir: Path, direction: str, run, now) -> dict:
    """Return a bounded collection health state from private run-state clocks only."""
    now = (now or dt.datetime.now(UTC)).astimezone(UTC)
    day = now.astimezone(zone()).date().isoformat()
    checked = timestamp(run.get("updatedAt")) if isinstance(run, dict) else None
    if checked is not None and checked > now:
        checked = None
    successes = []
    if isinstance(run, dict):
        for key in ("lastSuccessfulCollectionAt", "lastSuccessfulApiAt"):
            value = timestamp(run.get(key))
            if value is not None and value <= now and (checked is None or value <= checked):
                successes.append(value)
    last_success = max(successes) if successes else None
    base = {"checkedAt": iso(checked), "lastSuccessAt": iso(last_success)}

    calendar_expected = True
    due_at = None
    local = now.astimezone(zone())
    calendar_path = Path(data_dir) / "service-calendar.json"
    if calendar_path.exists():
        try:
            decision = calendar_decision_from_file(calendar_path, local, DIRECTIONS[direction])
        except (OSError, ValueError):
            return {"state": "collector_failed", **base}
        if decision.get("known") and decision.get("status") == "no_service":
            calendar_expected = False
        scheduled_time = household().collection_start_time(direction)
        if decision.get("start"):
            try:
                scheduled_time = dt.time.fromisoformat(decision["start"])
            except (TypeError, ValueError):
                return {"state": "collector_failed", **base}
    else:
        scheduled_time = household().collection_start_time(direction)
    if calendar_expected and local.weekday() < 5:
        due_at = dt.datetime.combine(local.date(), scheduled_time, tzinfo=zone())
    due_passed = due_at is not None and local >= due_at + dt.timedelta(minutes=5)

    current = (
        isinstance(run, dict) and run.get("serviceDate") == day
        and run.get("direction") == direction
    )
    if isinstance(run, dict) and run.get("direction") not in {None, direction}:
        return {"state": "collector_failed", "checkedAt": None, "lastSuccessAt": None}
    if current and checked is None:
        return {"state": "collector_stalled", **base}
    reason = run.get("exitReason") if isinstance(run, dict) else None
    phase = run.get("phase") if isinstance(run, dict) else None
    if not calendar_expected:
        return {"state": "not_started", **base}
    if current and reason == "credentials_unavailable":
        return {"state": "credentials_unavailable", **base}
    if current and (phase == "failed" or reason in {"fatal_error", "startup_timeout", "interrupted"}):
        return {"state": "collector_failed", **base}

    started = timestamp(run.get("startedAt")) if current else None
    api_at = timestamp(run.get("lastSuccessfulApiAt")) if current else None
    api_in_current_run = (
        isinstance(run.get("apiResponses"), int) and not isinstance(run.get("apiResponses"), bool)
        and run.get("apiResponses", 0) > 0 and started is not None
        and api_at is not None and started <= api_at <= now
    ) if current else False
    if current and phase in {"starting", "tracking"}:
        if started is None or started > now:
            return {"state": "collector_stalled", **base}
        if not api_in_current_run:
            state = "awaiting_response" if now - started <= dt.timedelta(minutes=5) else "collector_stalled"
            return {"state": state, **base}
        heartbeat_age = now - checked if checked is not None else dt.timedelta.max
        if heartbeat_age > dt.timedelta(seconds=NORMAL_HEARTBEAT_AGE_SECONDS) or now - api_at > dt.timedelta(minutes=5):
            return {"state": "collector_stalled", **base}
        return {"state": "healthy", **base}
    unattended_outcomes = {"arrival_confirmed", "time_limit", "no_live_gps", "arrival_unconfirmed",
                           "school_arrival_confirmed", "school_observation_deadline"}
    if current and api_in_current_run and phase in {"completed", "timed_out"} and reason in unattended_outcomes:
        return {"state": "healthy", **base}
    if current and phase in {"completed", "timed_out"} and reason in {"one_shot", "no_service", "schedule_skip"}:
        return {"state": "collector_stalled" if due_passed else "not_started", **base}
    if current and (phase in {"completed", "timed_out"}) and reason not in {"no_service", "schedule_skip"}:
        if due_passed or started is not None and now - started > dt.timedelta(minutes=5):
            return {"state": "collector_failed", **base}
        return {"state": "awaiting_response", **base}
    if due_passed:
        return {"state": "collector_stalled", **base}
    return {"state": "not_started", **base}


def verified_source_time(journal, direction, day, now):
    """Read successful source evidence independently of the scheduled run receipt."""
    if journal is None:
        return None
    observation = journal.latest_received_observation(direction, service_date=day)
    if not isinstance(observation, dict):
        return None
    observed = timestamp(observation.get("issued_at"))
    if (observed is None or observed > now
            or observed.astimezone(zone()).date().isoformat() != day
            or observation.get("telemetry_state") != "fresh"
            or observation.get("identity_evidence_state") != "matched"):
        return None
    lifecycle = (observation.get("provenance") or {}).get("lifecycle") or {}
    if any(lifecycle.get(key) for key in ("quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry")):
        return None
    return iso(observed)


def next_trip_schedule(data_dir, now, *, agents_dir=None):
    """Project a verified assignment clock; never calculate or imply an ETA."""
    from stoptime.predeparture_service import read_private, read_approved_context
    from stoptime.clock import parse_clock_time
    local = now.astimezone(zone())
    agents_dir = agents_dir or Path.home() / "Library/LaunchAgents"
    calendar_path = Path(data_dir) / "service-calendar.json"
    try:
        if local.hour < 12:
            candidates = [(local.date(), "toSchool")]
        else:
            decision = calendar_decision_from_file(calendar_path, local, "afternoon")
            if not decision.get("known"):
                return None
            plist = plistlib.loads((agents_dir / f"{household().agent_label('afternoon')}.plist").read_bytes())
            intervals = plist.get("StartCalendarInterval")
            intervals = intervals if isinstance(intervals, list) else [intervals]
            constraints = {"Weekday": int(local.strftime("%w")), "Month": local.month, "Day": local.day}
            starts = [dt.time(item["Hour"], item.get("Minute", 0)) for item in intervals
                      if isinstance(item, dict)
                      and all(item.get(key, value) == value for key, value in constraints.items())]
            if not starts:
                return None
            arguments = plist["ProgramArguments"]
            minutes = float(arguments[arguments.index("--max-minutes") + 1])
            if not 0 < minutes <= 1440:
                return None
            start = parse_clock_time(decision.get("start")) or max(starts)
            end = dt.datetime.combine(local.date(), start, zone()) + dt.timedelta(minutes=minutes)
            candidates = ([(local.date(), "fromSchool")] if local < end and decision.get("status") != "no_service"
                          else [(local.date() + dt.timedelta(days=offset), "toSchool") for offset in range(1, 8)])
        for day, direction in candidates:
            name = DIRECTIONS[direction]
            candidate_day = dt.datetime.combine(day, dt.time(12), zone())
            decision = calendar_decision_from_file(calendar_path, candidate_day, name)
            if not decision.get("known") or decision.get("status") != "normal":
                continue
            context = read_private(Path(data_dir) / (name + "-prediction-context.json"))
            context = read_approved_context(data_dir, direction, context.get("assignmentTargetHash"), now=now)
            if context is None:
                continue
            verified = timestamp(context.get("verifiedAt"))
            if (context.get("direction") != direction or not context.get("assignmentTargetHash")
                    or verified is None or not 0 <= (now - verified).total_seconds() <= 7 * 86400
                    or not isinstance(context.get("sample"), dict)):
                continue
            run_paths = [Path(data_dir) / (name + "-state.json"), Path(data_dir) / (direction + "-state.json")]
            present_runs = [path for path in run_paths if path.exists() or path.is_symlink()]
            if present_runs:
                run = read_run_state(present_runs[0])
                if run is None:
                    continue
                updated = timestamp(run.get("updatedAt"))
                stage = run.get("routeStageState") or {}
                if (run.get("direction") != direction or updated is None or updated > now
                        or run.get("assignmentTargetHash") not in {None, context["assignmentTargetHash"]}
                        or run.get("lastTelemetryState") in {"invalid", "quarantined"}
                        or stage.get("invalidationReason")
                        or run.get("outlookStatusReason") in {
                            "identity_mismatch", "assignment_changed", "target_changed", "invalid_telemetry",
                            "lifecycle_quarantined", "route_stage_invalidated", "assignment_target_mismatch"}):
                    continue
            journal_path = Path(data_dir) / "observations.sqlite3"
            if journal_path.exists():
                journal = Journal(journal_path, read_only=True)
                try:
                    observation = journal.latest_received_observation(direction)
                finally:
                    journal.close()
                if observation:
                    received = timestamp(observation.get("issued_at"))
                    lifecycle = (observation.get("provenance") or {}).get("lifecycle") or {}
                    if received is None or received > now:
                        continue
                    if received >= verified and (
                            observation.get("identity_evidence_state") in {"mismatch", "mismatched", "invalid", "quarantined"}
                            or observation.get("telemetry_state") in {"invalid", "quarantined"}
                            or any(lifecycle.get(key) for key in (
                                "quarantined", "assignmentChanged", "targetChanged", "invalidTelemetry"))):
                        continue
            sample = context["sample"]
            if "".join(c for c in str(sample.get("tripType", "")).lower() if c.isalnum()) != direction.lower():
                continue
            clock_text = sample.get("targetStopTime")
            if (not isinstance(clock_text, str) or len(clock_text) not in {5, 8}
                    or clock_text[2] != ":" or len(clock_text) == 8 and clock_text[5] != ":"):
                continue
            clock = dt.time.fromisoformat(clock_text)
            scheduled = dt.datetime.combine(day, clock, zone())
            if not now < scheduled <= verified + dt.timedelta(days=7):
                continue
            return {"direction": direction, "serviceDate": day.isoformat(),
                    "scheduledAt": iso(scheduled), "verifiedAt": iso(verified),
                    "timezoneOffsetMinutes": int(scheduled.utcoffset().total_seconds() / 60)}
    except (OSError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error):
        return None
    return None


def snapshot(data_dir: Path, now=None):
    fixed_clock = now is not None
    # Read each atomic collector receipt once, before capturing the real clock.
    # A later collector write must not splice a new heartbeat into this snapshot.
    runs = {}
    for direction, filename in DIRECTIONS.items():
        runs[direction] = (read_run_state(data_dir / f"{filename}-state.json")
                           or read_run_state(data_dir / f"{direction}-state.json"))
    now = (now or dt.datetime.now(UTC)).astimezone(UTC)
    local = now.astimezone(zone())
    day = local.date().isoformat()
    result = {"schemaVersion": 1, "generatedAt": iso(now), "serviceDate": day,
              "timezoneOffsetMinutes": int(local.utcoffset().total_seconds() / 60),
              "selectedDirection": "toSchool" if local.hour < 12 else "fromSchool", "trips": {},
              "alertAvailability": alert_availability(data_dir, now),
              "contact": dict(household().contact), "timezone": household().timezone}
    upcoming = next_trip_schedule(data_dir, now)
    if upcoming is not None:
        result["nextTrip"] = upcoming
    journal = None
    try:
        if (data_dir / "observations.sqlite3").exists():
            journal = Journal(data_dir / "observations.sqlite3", read_only=True)
        for direction, filename in DIRECTIONS.items():
            trip = empty_trip()
            result["trips"][direction] = trip
            calendar_path = data_dir / "service-calendar.json"
            if calendar_path.exists():
                calendar = calendar_decision_from_file(calendar_path, local, filename)
                if calendar.get("status") == "no_service" and calendar.get("known"):
                    result["trips"][direction] = empty_trip("no_service", None)
                    continue
            run = runs[direction]
            if not run or run.get("serviceDate") != day or run.get("direction") != direction:
                continue
            updated = timestamp(run.get("lastSuccessfulApiAt"))
            trip["updatedAt"] = iso(updated)
            if run.get("exitReason") in {"no_service", "schedule_skip", "cancelled", "canceled"}:
                result["trips"][direction] = empty_trip("no_service", None, updated)
                continue
            if not run.get("journeyId") or not run.get("assignmentTargetHash") or journal is None:
                result["trips"][direction] = empty_trip("unavailable", "source_unavailable", updated)
                continue
            if run.get("arrivalConfirmed"):
                outcome = journal.confirmed_arrival_outcome(run["journeyId"], day, direction)
                if outcome:
                    pickup_at = timestamp(outcome.get("actual_at"))
                    result["trips"][direction] = empty_trip("arrived", None, pickup_at)
                    if direction == "toSchool":
                        status = morning_status(data_dir, journal, run, day, now, pickup_at)
                        if status:
                            result["trips"][direction]["morningStatus"] = status
                    elif pickup_at is not None:
                        departed = journal.confirmed_transition_outcome(run["journeyId"], day, direction, "departure")
                        departure_at = timestamp((departed or {}).get("actual_at"))
                        if (departure_at and pickup_at < departure_at <= now
                                and departure_at.astimezone(zone()).date().isoformat() == day):
                            result["trips"][direction]["afternoonStatus"] = {
                                "state": "dropoff_departed", "updatedAt": iso(departure_at)}
                else:
                    result["trips"][direction] = empty_trip("unavailable", "source_unavailable", updated)
                continue
            if run.get("lastTelemetryState") == "quarantined":
                result["trips"][direction] = empty_trip("unavailable", "source_unavailable", updated)
                continue
            envelope = journal.current_eta_result(run["journeyId"], day, direction, "geofence", now=now)
            projected = project_outlook(run, (envelope or {}).get("currentOutlook"), now)
            if projected["arrival"] is None:
                prior = journal.last_useful_eta(run["journeyId"], day, direction, "geofence",
                                                now=now)
                retained = project_outlook(run, prior, now)
                if retained["arrival"] is not None:
                    projected = retained
            heartbeat = timestamp(run.get("updatedAt"))
            paused = run.get("phase") not in {"starting", "tracking", "planning"} or heartbeat is None or not 0 <= (now - heartbeat).total_seconds() <= NORMAL_HEARTBEAT_AGE_SECONDS
            if paused:
                if projected["arrival"] is not None:
                    projected["state"] = "stale"
                    if projected["notice"] != "arrival_unknown":
                        projected["notice"] = "updates_paused"
                elif projected["state"] != "delayed":
                    projected = empty_trip("stale", "updates_paused", updated)
            result["trips"][direction] = projected
        from stoptime.predeparture_service import read_emitted
        for direction, filename in DIRECTIONS.items():
            current = result["trips"][direction]
            if current["arrival"] is not None or current["state"] in {"arrived", "no_service", "delayed"}:
                continue
            run = runs[direction] or {}
            current_hash = run.get("assignmentTargetHash") if run.get("serviceDate") == day else None
            prior = read_emitted(data_dir, direction, now=now, assignment_hash=current_hash, retain_aged=True)
            if prior is not None:
                projected = project_outlook({}, prior, now)
                if projected["arrival"] is not None:
                    result["trips"][direction] = projected
        # A narrowly approved target clock can remain useful when authentication
        # prevents obtaining today's assignment hash. It is a schedule label only,
        # never an ETA or replacement for a failed/stale collector status.
        for direction, filename in DIRECTIONS.items():
            current = result["trips"][direction]
            run = runs[direction]
            if (current["arrival"] is None
                    and current["state"] not in {"arrived", "no_service", "delayed"}
                    and isinstance(run, dict) and run.get("serviceDate") == day
                    and run.get("direction") == direction):
                try:
                    from stoptime.predeparture_service import preauth_schedule_fallback
                    fallback = preauth_schedule_fallback(
                        data_dir, direction, run.get("assignmentTargetHash"), now=now)
                except (ImportError, OSError, ValueError, TypeError, sqlite3.Error):
                    fallback = None
                if isinstance(fallback, dict):
                    scheduled_at = timestamp(fallback.get("scheduledAt"))
                    if (fallback.get("direction") == direction
                            and fallback.get("serviceDate") == day
                            and scheduled_at is not None
                            and scheduled_at.astimezone(zone()).date().isoformat() == day
                            and isinstance(fallback.get("targetStopTime"), str)
                            and len(fallback["targetStopTime"]) == 5
                            and fallback["targetStopTime"][2] == ":"):
                        try:
                            dt.time.fromisoformat(fallback["targetStopTime"])
                        except ValueError:
                            continue
                        result["trips"][direction] = {
                            "state": "scheduled", "updatedAt": None, "expiresAt": None,
                            "arrival": None, "assumedDepartureAt": None, "basis": "none",
                            "notice": None, "scheduledAt": iso(scheduled_at),
                        }
        # This is deliberately last: a later predeparture projection cannot
        # erase an authentication, failed-run, or stalled heartbeat diagnosis.
        for direction, filename in DIRECTIONS.items():
            run = runs[direction]
            result["trips"][direction]["collectorHealth"] = collector_health(
                data_dir, direction, run, now)
            verified = verified_source_time(journal, direction, day, now)
            if verified is not None:
                result["trips"][direction]["collectorHealth"]["sourceVerifiedAt"] = verified
        # Weather is an optional read-only context projection. It never changes
        # the canonical ETA or makes a provider request from the publisher.
        status_store = None
        try:
            afternoon = result["trips"]["fromSchool"]
            run = runs["fromSchool"] or {}
            if (afternoon["state"] not in {"no_service", "error"}
                    and run.get("serviceDate") == day and run.get("direction") == "fromSchool"
                    and run.get("journeyId") and run.get("assignmentTargetHash")):
                status_store = AnchorEventStore(data_dir / "observations.sqlite3", read_only=True)
                school_departed = status_store.school_departed_at(service_date=day, journey_id=run["journeyId"],
                    assignment_hash=run["assignmentTargetHash"], now=now)
                arrival_at = timestamp(afternoon.get("updatedAt")) if afternoon["state"] == "arrived" else None
                if school_departed and (afternoon["state"] != "arrived"
                                        or arrival_at is not None and timestamp(school_departed) < arrival_at):
                    afternoon["schoolDepartedAt"] = school_departed
                if afternoon["state"] != "arrived" and run.get("lastTelemetryState") not in {"invalid", "quarantined"}:
                    observed = status_store.afternoon_status(service_date=day, journey_id=run["journeyId"],
                        assignment_hash=run["assignmentTargetHash"], now=now)
                    if observed:
                        afternoon["afternoonStatus"] = observed
                    progress = status_store.route_progress(service_date=day, journey_id=run["journeyId"],
                        assignment_hash=run["assignmentTargetHash"], now=now)
                    if progress:
                        afternoon["routeProgress"] = progress
            morning = result["trips"]["toSchool"]
            run = runs["toSchool"] or {}
            if (morning["state"] not in {"arrived", "no_service", "error"}
                    and run.get("serviceDate") == day and run.get("direction") == "toSchool"
                    and run.get("journeyId") and run.get("assignmentTargetHash")):
                if status_store is None:
                    status_store = AnchorEventStore(data_dir / "observations.sqlite3", read_only=True)
                observed = status_store.previous_stop_status(service_date=day, journey_id=run["journeyId"],
                    assignment_hash=run["assignmentTargetHash"], now=now)
                if observed:
                    morning["morningStatus"] = observed
        except (OSError, ValueError, sqlite3.Error):
            pass
        finally:
            if status_store is not None:
                status_store.close()
        try:
            from stoptime.weather import public_weather
            targets = {direction: timestamp((trip.get("arrival") or {}).get("pointAt"))
                       for direction, trip in result["trips"].items()}
            weather = public_weather(data_dir, now=now, targets=targets)
            if isinstance(weather, dict) and any(weather.values()):
                result["weather"] = weather
        except (ImportError, OSError, ValueError, TypeError):
            pass
        return _finish_snapshot(result, data_dir, now, fixed_clock)
    except (OSError, ValueError, sqlite3.Error):
        result["trips"] = {direction: empty_trip("error", "source_unavailable") for direction in DIRECTIONS}
        for direction, filename in DIRECTIONS.items():
            run = runs[direction]
            result["trips"][direction]["collectorHealth"] = collector_health(
                data_dir, direction, run, now)
        return _finish_snapshot(result, data_dir, now, fixed_clock)
    finally:
        if journal:
            journal.close()


def _finish_snapshot(result, data_dir, started_at, fixed_clock, *, completed_at=None):
    """Finalize the publish clock and recovery fields from one coherent read time."""
    projection_now = started_at
    if not fixed_clock:
        completed_at = (completed_at or dt.datetime.now(UTC)).astimezone(UTC)
        current_local = completed_at.astimezone(zone())
        current_direction = "toSchool" if current_local.hour < 12 else "fromSchool"
        # A snapshot is scoped to its build-start service day and direction.
        # At a boundary, keep that stable scope and its original clock.
        if (current_local.date().isoformat() == result.get("serviceDate")
                and current_direction == result.get("selectedDirection")):
            result["generatedAt"] = iso(completed_at)
            projection_now = completed_at
    _apply_recovery_marker(result, data_dir, projection_now)
    _attach_vehicle_observation(result, data_dir, projection_now)
    return result


def _vehicle_projection(data_dir, direction, now):
    """Read the separately validated, identity-free recovery projection."""
    if direction not in {"toSchool", "fromSchool"}:
        return None
    try:
        from stoptime.vehicle_recovery import read_projection
        filename = "morning" if direction == "toSchool" else "afternoon"
        value = read_projection(Path(data_dir) / f"{filename}-vehicle-recovery.json", now=now)
        day = now.astimezone(zone()).date().isoformat()
        if (not isinstance(value, dict) or value.get("serviceDate") != day
                or value.get("direction") != direction or value.get("state") != "fresh"
                or value.get("assignmentConfirmed") is not False
                or value.get("mode") != "verified_vehicle_recovery"):
            return None
        return value
    except (ImportError, OSError, ValueError, TypeError):
        return None


def _apply_recovery_marker(result, data_dir, now):
    """Withhold retained forecasts while today's assignment is unconfirmed."""
    direction = result.get("selectedDirection")
    if direction not in {"toSchool", "fromSchool"}:
        return
    try:
        from stoptime.vehicle_recovery import read_recovery_marker
        filename = "morning" if direction == "toSchool" else "afternoon"
        marker = read_recovery_marker(
            Path(data_dir) / f"{filename}-vehicle-recovery.json", now=now)
        updated = timestamp(marker.get("updatedAt"))
        verified = timestamp(marker.get("assignmentVerifiedAt"))
        expires = timestamp(marker.get("expiresAt"))
        day_end = dt.datetime.combine(now.astimezone(zone()).date() + dt.timedelta(days=1),
                                      dt.time.min, zone()).astimezone(UTC)
        if (marker.get("serviceDate") != now.astimezone(zone()).date().isoformat()
                or marker.get("direction") != direction
                or marker.get("assignmentConfirmed") is not False
                or marker.get("state") not in {"fresh", "unavailable"}
                or updated is None or updated > now or now - updated > dt.timedelta(hours=24)
                or verified is None or verified > now or now - verified > dt.timedelta(days=7)
                or expires is None or expires > day_end):
            return
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        return
    trips = result.get("trips") or {}
    trip = trips.get(direction)
    if not isinstance(trip, dict) or trip.get("state") in {"arrived", "no_service"}:
        return
    # Keep actual status evidence and collector diagnostics, while replacing
    # any point, interval, or stale retained forecast with an explicit unknown.
    # Keep to the Worker notice allowlist. The recovery reason and distance
    # live only in the separately validated vehicleObservation object.
    withheld = empty_trip("unavailable", "source_unavailable",
                          timestamp(trip.get("updatedAt")))
    for key in ("collectorHealth", "morningStatus", "afternoonStatus",
                "schoolDepartedAt", "routeProgress"):
        if key in trip:
            withheld[key] = trip[key]
    trips[direction] = withheld


def _attach_vehicle_observation(result, data_dir, now):
    direction = result.get("selectedDirection")
    trip = (result.get("trips") or {}).get(direction, {})
    # A confirmed arrival or a calendar/collector conclusion invalidates this
    # supplementary observation for the selected trip.
    if trip.get("state") in {"arrived", "no_service"}:
        return
    observation = _vehicle_projection(data_dir, direction, now)
    if observation is not None:
        result["vehicleObservation"] = observation


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_publish_config(path: Path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError("Publisher configuration must be an owner-only regular file")
        raw = json.loads(handle.read(4097))
    if set(raw) != {"endpoint", "publisherSecret"}:
        raise ValueError("Unexpected publisher configuration")
    endpoint = raw["endpoint"]
    if not isinstance(endpoint, str) or any(character.isspace() or ord(character) < 32 for character in endpoint):
        raise ValueError("Use the exact trusted HTTPS publishing endpoint")
    parsed = urlsplit(endpoint)
    # Only a literal, reviewed origin in the household file is trusted; the
    # owner-only credential file cannot grant trust to an arbitrary host.
    trusted_origin = f"https://{parsed.netloc}" in household().publish_origins
    if (parsed.scheme != "https" or not trusted_origin
            or parsed.username or parsed.password or parsed.port not in {None, 443}
            or parsed.path != "/api/publish" or parsed.query or parsed.fragment):
        raise ValueError("Use the exact trusted HTTPS publishing endpoint")
    if not isinstance(raw["publisherSecret"], str) or len(raw["publisherSecret"]) < 32:
        raise ValueError("Invalid publisher credential")
    return raw


class PublishAcknowledgmentError(OSError):
    """A bounded protocol failure, distinct from transport or raw provider errors."""


def publish(config, data):
    request = urllib.request.Request(config["endpoint"], json.dumps(data, separators=(",", ":")).encode(),
                                    {"Content-Type": "application/json", "User-Agent": "ArrivalPublisher/1.0",
                                     "Authorization": "Bearer " + config["publisherSecret"]}, method="POST")
    with urllib.request.build_opener(NoRedirect).open(request, timeout=12) as response:
        if not isinstance(data.get("events"), list):
            if response.status != 204:
                raise PublishAcknowledgmentError("Publish not acknowledged")
            return []
        if response.status != 200:
            raise PublishAcknowledgmentError("Event batch not acknowledged")
        body = response.read(4097)
        if len(body) > 4096:
            raise PublishAcknowledgmentError("Invalid publish acknowledgment")
        try:
            acknowledgment = json.loads(body)
        except (TypeError, ValueError):
            raise PublishAcknowledgmentError("Invalid publish acknowledgment") from None
        identifiers = acknowledgment.get("acceptedEventIds") if isinstance(acknowledgment, dict) else None
        sent = {event["id"] for event in data["events"]}
        if (not isinstance(identifiers, list) or len(identifiers) > MAX_PUBLISH_EVENTS
                or any(not isinstance(identifier, str) or identifier not in sent for identifier in identifiers)
                or len(set(identifiers)) != len(identifiers)):
            raise PublishAcknowledgmentError("Invalid publish acknowledgment")
        return identifiers


def _empty_publisher_state(now):
    return {
        "schemaVersion": 1, "outcome": "attempting", "updatedAt": iso(now),
        "attemptedAt": iso(now), "lastSuccessfulUploadAt": None, "errorCode": None,
        "lastAcceptedSnapshotGeneratedAt": None, "lastAcceptedSnapshotSha256": None,
        "lastAcceptedEventCount": 0, "lastAcceptedEventAckCount": 0,
    }


def _publisher_state_directory(data_dir):
    directory = Path(data_dir)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Publisher state directory is unavailable")
    info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Publisher state directory must be owner-only")
    return directory


def _write_publisher_state(data_dir, value):
    directory = _publisher_state_directory(data_dir)
    path = directory / PUBLISHER_STATE_FILE
    if path.is_symlink() or path.exists() and not path.is_file():
        raise ValueError("Publisher state path is unsafe")
    if path.exists():
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Publisher state file must be owner-only")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                         prefix=".parent-publisher-state.", delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            json.dump(value, handle, sort_keys=True, separators=(",", ":"), allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        path.chmod(0o600)
        try:
            directory_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError:
            return
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_publisher_state(data_dir: Path):
    """Return a validated, redacted publisher receipt, or None when unsafe/missing."""
    try:
        directory = _publisher_state_directory(data_dir)
        path = directory / PUBLISHER_STATE_FILE
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > 8192):
                return None
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = -1
                value = json.load(handle)
        finally:
            if fd >= 0:
                os.close(fd)
        fields = {
            "schemaVersion", "outcome", "updatedAt", "attemptedAt",
            "lastSuccessfulUploadAt", "errorCode", "lastAcceptedSnapshotGeneratedAt",
            "lastAcceptedSnapshotSha256", "lastAcceptedEventCount", "lastAcceptedEventAckCount",
        }
        if (not isinstance(value, dict) or set(value) != fields
                or not isinstance(value.get("schemaVersion"), int)
                or isinstance(value.get("schemaVersion"), bool) or value.get("schemaVersion") != 1):
            return None
        if value.get("outcome") not in PUBLISHER_OUTCOMES:
            return None
        if value.get("errorCode") is not None and value.get("errorCode") not in PUBLISHER_ERROR_CODES:
            return None
        updated, attempted = timestamp(value.get("updatedAt")), timestamp(value.get("attemptedAt"))
        last_success = timestamp(value.get("lastSuccessfulUploadAt")) if value.get("lastSuccessfulUploadAt") else None
        generated = timestamp(value.get("lastAcceptedSnapshotGeneratedAt")) if value.get("lastAcceptedSnapshotGeneratedAt") else None
        now = dt.datetime.now(UTC)
        if (updated is None or attempted is None or attempted > updated or updated > now + dt.timedelta(minutes=2)
                or attempted > now + dt.timedelta(minutes=2)
                or last_success is not None and (last_success > now + dt.timedelta(minutes=2) or last_success > updated)
                or generated is not None and (generated > now + dt.timedelta(minutes=2) or last_success is None or generated > last_success)):
            return None
        for key in ("lastAcceptedEventCount", "lastAcceptedEventAckCount"):
            if (not isinstance(value.get(key), int) or isinstance(value.get(key), bool)
                    or not 0 <= value[key] <= MAX_PUBLISH_EVENTS):
                return None
        if value["lastAcceptedEventAckCount"] > value["lastAcceptedEventCount"]:
            return None
        digest = value.get("lastAcceptedSnapshotSha256")
        if ((digest is None) != (generated is None)
                or digest is not None and (not isinstance(digest, str) or len(digest) != 64
                                           or any(c not in "0123456789abcdef" for c in digest))):
            return None
        if value["outcome"] == "succeeded":
            if (value.get("errorCode") is not None or last_success is None
                    or last_success < attempted or generated is None or digest is None):
                return None
        elif value["outcome"] == "failed":
            if value.get("errorCode") is None:
                return None
        elif value.get("errorCode") is not None:
            return None
        return {key: value[key] for key in fields}
    except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        return None


def _publisher_error_code(exc, *, ack_persist_failed=False, remote_acknowledged=False):
    if ack_persist_failed:
        return "event_ack_persist_failed"
    if remote_acknowledged:
        return "publisher_receipt_persist_failed"
    if isinstance(exc, PublishAcknowledgmentError):
        return "upload_ack_invalid"
    # Typed allowlist only; never retain raw strings, URLs, headers or bodies.
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        if code in {401, 403}: return "upload_http_auth_failed"
        if code == 429: return "upload_http_rate_limited"
        if code == 409: return "upload_http_snapshot_conflict"
        if code in {400, 413, 422}: return "upload_http_snapshot_rejected"
        if isinstance(code, int) and not isinstance(code, bool):
            if 500 <= code <= 599: return "upload_http_server_error"
            if 300 <= code <= 399: return "upload_redirect_rejected"
        return "upload_http_error"
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, TimeoutError): return "upload_timeout"
    if isinstance(reason, ssl.SSLError): return "upload_tls_failed"
    if isinstance(reason, socket.gaierror): return "upload_dns_failed"
    if isinstance(reason, ConnectionError): return "upload_connect_failed"
    if isinstance(exc, (OSError, urllib.error.URLError)):
        return "upload_failed"
    if isinstance(exc, sqlite3.Error):
        return "source_unavailable"
    return "publisher_failed"


def publish_snapshot(config, data_dir: Path, now=None):
    """Publish a redacted snapshot, emit a bounded receipt, and ack only accepted events."""
    fixed_clock = now is not None
    now = (now or dt.datetime.now(UTC)).astimezone(UTC)
    prior = read_publisher_state(data_dir) or _empty_publisher_state(now)
    attempt = {**prior, "updatedAt": iso(now), "attemptedAt": iso(now),
               "outcome": "attempting", "errorCode": None}
    _write_publisher_state(data_dir, attempt)
    events, store = [], None
    ack_persist_failed = False
    remote_acknowledged = False
    accepted_receipt = None
    try:
        try:
            store = AnchorEventStore(data_dir / "observations.sqlite3", read_only=True)
            events = store.pending_events(now)
        except (OSError, ValueError, sqlite3.Error):
            # Keep the historical best-effort event read behavior, but the
            # resulting snapshot will report source unavailability itself.
            events = []
        finally:
            if store is not None:
                store.close()
                store = None
        snapshot_data = snapshot(data_dir, now if fixed_clock else None)
        # A transient local read failure is not a new trip fact. Leave the
        # last accepted server snapshot intact rather than publishing empty
        # trips with a fresh timestamp. A prolonged outage ages normally there.
        if (isinstance(snapshot_data, dict)
                and (snapshot_data.get("trips") or {}).get(snapshot_data.get("selectedDirection"), {}).get("state") == "error"):
            # A separately re-read and validated recovery projection may keep
            # the anonymous status snapshot current during a source outage.
            # Never trust an injected vehicleObservation by itself.
            selected = snapshot_data.get("selectedDirection")
            trip = (snapshot_data.get("trips") or {}).get(selected, {})
            verified_observation = _vehicle_projection(data_dir, selected, now)
            if (trip.get("state") in {"arrived", "no_service"}
                    or verified_observation is None
                    or snapshot_data.get("vehicleObservation") != verified_observation):
                raise sqlite3.OperationalError("Source snapshot unavailable")
        if isinstance(snapshot_data, dict) and "generatedAt" not in snapshot_data:
            # A snapshot always carries this clock; supplying it here also
            # keeps transports that substitute a synthetic payload contractful.
            snapshot_data = {**snapshot_data, "generatedAt": iso(now)}
        if not isinstance(snapshot_data, dict) or timestamp(snapshot_data.get("generatedAt")) is None:
            raise ValueError("Snapshot clock is invalid")
        validation_now = now if fixed_clock else dt.datetime.now(UTC)
        if timestamp(snapshot_data["generatedAt"]) > validation_now:
            raise ValueError("Snapshot clock is in the future")
        digest = hashlib.sha256(json.dumps(snapshot_data, sort_keys=True, separators=(",", ":"),
                                           ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()
        accepted = publish(config, {"snapshot": snapshot_data, "events": events})
        remote_acknowledged = True
        completed_at = now if fixed_clock else dt.datetime.now(UTC)
        accepted_receipt = {
            **attempt, "updatedAt": iso(completed_at),
            "lastSuccessfulUploadAt": iso(completed_at),
            "lastAcceptedSnapshotGeneratedAt": snapshot_data.get("generatedAt"),
            "lastAcceptedSnapshotSha256": digest,
            "lastAcceptedEventCount": len(events),
            "lastAcceptedEventAckCount": len(accepted),
        }
        # Preserve the verified remote acknowledgment even if the following
        # local outbox acknowledgment cannot be committed.
        _write_publisher_state(data_dir, accepted_receipt)
        if accepted:
            store = None
            try:
                store = AnchorEventStore(data_dir / "observations.sqlite3")
                store.acknowledge(accepted, now)
            except Exception:
                ack_persist_failed = True
                raise
            finally:
                if store is not None:
                    store.close()
        completed_at = now if fixed_clock else dt.datetime.now(UTC)
        success = {
            **accepted_receipt, "updatedAt": iso(completed_at),
            "outcome": "succeeded", "errorCode": None,
        }
        _write_publisher_state(data_dir, success)
        return accepted
    except Exception as exc:
        completed_at = now if fixed_clock else dt.datetime.now(UTC)
        failure = {
            **(accepted_receipt if remote_acknowledged and accepted_receipt is not None else attempt),
            "updatedAt": iso(completed_at), "outcome": "failed",
            "errorCode": _publisher_error_code(exc, ack_persist_failed=ack_persist_failed,
                                                remote_acknowledged=remote_acknowledged),
        }
        try:
            _write_publisher_state(data_dir, failure)
        except Exception:
            # Never mask the original bounded failure with a path or OS detail.
            raise OSError("Parent publisher failed") from None
        raise


def install(config_path, data_dir):
    # Separate projector/outbox relay; existing collector/dashboards are untouched.
    label = household().agent_label("parent-publisher")
    destination = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    payload = {"Label": label, "ProgramArguments": [sys.executable, "-m", "stoptime.parent",
               "--data-dir", str(data_dir.resolve()), "--publish-config", str(config_path.resolve()), "--watch"],
               "WorkingDirectory": str(Path(__file__).resolve().parent.parent), "RunAtLoad": True, "KeepAlive": True,
               "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}
    if destination.is_symlink():
        raise ValueError("Unsafe launch-agent path")
    # Publisher failures are bounded messages; keep them in an owner-only log.
    error_path = data_dir.resolve() / "parent-publisher-errors.log"
    error_fd = os.open(error_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.fchmod(error_fd, 0o600)
    os.close(error_fd)
    payload["StandardErrorPath"] = str(error_path)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(plistlib.dumps(payload))
        temporary = handle.name
    os.replace(temporary, destination)
    domain = "gui/" + str(os.getuid())
    subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True, check=False)
    subprocess.run(["launchctl", "bootstrap", domain, str(destination)], check=True, capture_output=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".local/share/stop-time")
    parser.add_argument("--publish-config", type=Path)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--install", action="store_true")
    args = parser.parse_args()
    if (args.watch or args.install) and args.publish_config is None:
        parser.error("Publishing requires an owner-only configuration file")
    config = load_publish_config(args.publish_config) if args.publish_config else None
    if args.install:
        install(args.publish_config, args.data_dir)
        print("Installed the parent-page publisher.")
        return
    while True:
        if config:
            try:
                publish_snapshot(config, args.data_dir)
            except (OSError, ValueError, sqlite3.Error, urllib.error.URLError):
                if not args.watch:
                    print("Parent page could not be updated.", file=sys.stderr)
                    return 1
                # Never print errors containing URLs, headers, or response data.
        else:
            print(json.dumps(snapshot(args.data_dir)))
        if not args.watch:
            return 0
        time.sleep(30)


if __name__ == "__main__":
    sys.exit(main())
