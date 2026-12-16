"""Fixed-time application reminders; no ETA calculation or provider requests.

The existing predeparture heartbeat captures the same current, sanitized parent
projection after its ordinary forecast pass. The publisher only relays this
immutable capture. Device opt-in remains entirely with the hosted application.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

from stoptime.household import household
from stoptime.household import zone
from stoptime.anchor_events import AnchorEventStore, REMINDER_KINDS
from stoptime.school_calendar import calendar_decision_from_file
from stoptime.run_state import read_run_state

UTC = dt.timezone.utc


def schedule():
    """Household reminder clocks, a fixed twenty minutes before each pickup clock."""
    home = household()
    return {"toSchool": ("morning", REMINDER_KINDS[0], home.reminder_time("toSchool")),
            "fromSchool": ("afternoon", REMINDER_KINDS[1], home.reminder_time("fromSchool"))}


EMIT_WINDOW_SECONDS = 90
BASES = {"live": {"movement_traffic", "movement_history", "movement"},
         "conditional": {"traffic_scenario", "history_scenario", "history_traffic_scenario"},
         "preliminary": {"past_trips"}}


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(UTC) if result.utcoffset() is not None else None
    except ValueError:
        return None


def capture_eta(trip, now):
    """Only copy eligible current projection fields; never derive an estimate."""
    unavailable = {"state": "unavailable", "basis": "none", "updatedAt": None,
                   "expiresAt": None, "arrival": None, "assumedDepartureAt": None,
                   "timezone": household().timezone}
    if not isinstance(trip, dict) or trip.get("basis") not in BASES.get(trip.get("state"), set()):
        return unavailable
    updated, expiry = _stamp(trip.get("updatedAt")), _stamp(trip.get("expiresAt"))
    if (updated is None or expiry is None or not 0 <= (now-updated).total_seconds() < 600
            or not now < expiry <= now + dt.timedelta(seconds=600)):
        return unavailable
    arrival = trip.get("arrival")
    if not isinstance(arrival, dict) or arrival.get("target") != "near_stop" or not isinstance(arrival.get("provisional"), bool):
        return unavailable
    point, low, high = [_stamp(arrival.get(key)) for key in ("pointAt", "lowAt", "highAt")]
    if (any(arrival.get(key) is not None and value is None for key, value in zip(("pointAt", "lowAt", "highAt"), (point, low, high)))
            or bool(low) != bool(high) or low and high and low > high
            or not (point and point > now or low and high and high > now)):
        return unavailable
    assumed = trip.get("assumedDepartureAt")
    if assumed is not None and _stamp(assumed) is None or trip["state"] == "conditional" and assumed is None:
        return unavailable
    return {"state": trip["state"], "basis": trip["basis"], "updatedAt": trip["updatedAt"],
            "expiresAt": trip["expiresAt"],
            "arrival": {key: arrival.get(key) for key in ("pointAt", "lowAt", "highAt", "target", "provisional")},
            "assumedDepartureAt": assumed, "timezone": household().timezone}


def _eligible(data_dir, direction, name, now):
    local = now.astimezone(zone())
    calendar_path = data_dir / "service-calendar.json"
    calendar = (calendar_decision_from_file(calendar_path, now, name) if calendar_path.exists()
                else {"status": "unknown", "known": False})
    if (calendar.get("status") == "no_service"
            or direction == "fromSchool" and calendar.get("status") == "early_release"
            or local.weekday() >= 5 and not calendar.get("known")):
        return False
    # A start override is a collection clock, not evidence of no service before
    # it. Early-release changes the afternoon pickup, so its normal reminder is
    # skipped even if the collector did not observe that trip's arrival.
    run = (read_run_state(data_dir / f"{name}-state.json")
           or read_run_state(data_dir / f"{direction}-state.json"))
    return not (run and run.get("serviceDate") == local.date().isoformat()
                and run.get("direction") == direction
                and (run.get("arrivalConfirmed") or run.get("exitReason") in {"arrival_confirmed", "no_service"}))


def emit_reminders(data_dir, *, now=None):
    """First heartbeat within 90 seconds emits; later wakeups never catch up.

    Two-minute expiry is anchored to the scheduled clock, not this heartbeat.
    Missing current ETA still produces an honest unavailable reminder. Journal
    primary keys and immutable captures prevent duplicate/recomputed events on
    restart. An alert failure must never interrupt ordinary forecast emission.
    """
    data_dir = Path(data_dir)
    now = (now or dt.datetime.now(UTC)).astimezone(UTC)
    local = now.astimezone(zone())
    store = None
    emitted = []
    try:
        store = AnchorEventStore(data_dir / "observations.sqlite3", initialize=True)
        store.reminder_heartbeat(now)
        due = [(direction, name, kind, dt.datetime.combine(local.date(), clock, tzinfo=zone()).astimezone(UTC))
               for direction, (name, kind, clock) in schedule().items()]
        due = [(direction, name, kind, scheduled) for direction, name, kind, scheduled in due
               if 0 <= (now-scheduled).total_seconds() < EMIT_WINDOW_SECONDS
               and _eligible(data_dir, direction, name, now)]
        if not due:
            return []
        # Deferred import avoids a module-load cycle: the parent projector's
        # historical read uses the already-initialized predeparture module.
        from stoptime.parent import snapshot
        projection = snapshot(data_dir, now)
        for direction, _, kind, scheduled in due:
            trip = projection.get("trips", {}).get(direction)
            if isinstance(trip, dict) and trip.get("state") in {"arrived", "no_service"}:
                continue
            event = store.record_reminder(kind, local.date().isoformat(), scheduled,
                                          capture_eta(trip, now), now=now)
            if event:
                emitted.append(event)
        return emitted
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return []
    finally:
        if store is not None:
            store.close()
