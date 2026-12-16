"""Trip and student selection helpers shared by the tracker modes."""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import re
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

from stoptime.errors import StopTimeError
from stoptime.clock import parse_clock_minutes as _parse_clock_minutes
from stoptime.eta_policy import as_float
from stoptime.telemetry import parse_server_time


def display_name(student: Dict[str, Any]) -> str:
    return str(student.get("display_name") or student.get("student_id") or "student").strip()


def approved_students(students: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [s for s in students if str(s.get("access") or "").casefold() == "granted"]


def choose_student(students: List[Dict[str, Any]], selector: Optional[str]) -> Dict[str, Any]:
    approved = approved_students(students)
    if not approved:
        states = sorted({str(s.get("access") or "unknown") for s in students})
        raise StopTimeError("No student with granted access was returned. Access values present: " + ", ".join(states))

    if selector:
        q = selector.casefold()
        matches = []
        for s in approved:
            hay = " ".join(
                str(s.get(k) or "")
                for k in ("display_name", "student_id", "school_label")
            ).casefold()
            if q in hay:
                matches.append(s)
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise StopTimeError(f"No student with granted access matched {selector!r}.")
        approved = matches

    if len(approved) == 1:
        return approved[0]

    if not sys.stdin.isatty():
        raise StopTimeError("Multiple students have granted access; rerun with --student NAME_OR_ID.")
    print("Approved students:")
    for i, s in enumerate(approved, 1):
        print(f"  {i}. {display_name(s)} — {s.get('school_label') or 'school not listed'}")
    while True:
        raw = input("Choose student number: ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(approved):
            return approved[int(raw) - 1]


def trip_label(trip: Dict[str, Any]) -> str:
    vehicle = trip.get("bus") if isinstance(trip.get("bus"), dict) else {}
    bits = [
        str(trip.get("route_label") or "").strip(),
        str(trip.get("run_label") or "").strip(),
        str(trip.get("direction") or "").strip(),
        str(vehicle.get("bus_label") or "").strip(),
    ]
    return " / ".join(x for x in bits if x) or str(trip.get("trip_id") or "trip")


def canonical_direction(value: Any) -> Optional[str]:
    compact = re.sub(r"[^a-z]", "", str(value or "").casefold())
    if compact in {"toschool", "morning"}:
        return "toSchool"
    if compact in {"fromschool", "afternoon"}:
        return "fromSchool"
    return None


def assignment_target_hash(trip: Dict[str, Any]) -> str:
    """Opaque identity for authorized assignment and target only."""
    vehicle = trip.get("bus") if isinstance(trip.get("bus"), dict) else {}
    target, origin = _trip_target_stop(trip), _trip_origin_stop(trip)
    values = [trip.get(key) for key in ("trip_id", "route_label", "run_label", "direction")]
    values.extend(vehicle.get(key) for key in ("bus_id", "bus_label"))
    values.extend(target.get(key) for key in ("latitude", "longitude", "scheduled_time"))
    values.extend(origin.get(key) for key in ("latitude", "longitude", "scheduled_time"))
    payload = "|".join(str(value or "").strip().casefold() for value in values)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _timestamp_clock_minutes(value: Any) -> Optional[float]:
    """Return the wall-clock minute carried by an ISO timestamp."""

    if value in (None, ""):
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        parsed = parse_server_time(value)
        if parsed is None:
            return None
        parsed = parsed.astimezone()
    return parsed.hour * 60 + parsed.minute + parsed.second / 60.0


def _trip_target_stop(trip: Dict[str, Any]) -> Dict[str, Any]:
    """The family's stop: where the bus arrives on a school-to-home trip."""
    stop = trip.get("family_stop")
    return stop if isinstance(stop, dict) else {}


def _trip_origin_stop(trip: Dict[str, Any]) -> Dict[str, Any]:
    """The school end of the trip."""
    stop = trip.get("school_stop")
    return stop if isinstance(stop, dict) else {}


def trip_assignment_fingerprint(trip: Dict[str, Any]) -> Tuple[str, ...]:
    """Identify trip facts whose change invalidates accumulated live evidence."""

    vehicle = trip.get("bus") if isinstance(trip.get("bus"), dict) else {}
    target = _trip_target_stop(trip)
    origin = _trip_origin_stop(trip)

    def normalized(value: Any) -> str:
        return str(value or "").strip().casefold()

    return tuple(
        normalized(value)
        for value in (
            trip.get("trip_id"),
            trip.get("route_label"),
            trip.get("run_label"),
            trip.get("direction"),
            vehicle.get("bus_id"),
            vehicle.get("bus_label"),
            target.get("latitude"),
            target.get("longitude"),
            target.get("scheduled_time"),
            origin.get("latitude"),
            origin.get("longitude"),
            origin.get("scheduled_time"),
        )
    )


def choose_trip(trips: List[Dict[str, Any]], selector: Optional[str]) -> Dict[str, Any]:
    if not trips:
        raise StopTimeError("No transportation trips were returned for the selected student.")
    if selector:
        q = selector.casefold()
        compact_q = re.sub(r"[^a-z0-9]", "", q)
        matches = []
        for t in trips:
            vehicle = t.get("bus") if isinstance(t.get("bus"), dict) else {}
            hay = " ".join(
                str(x or "")
                for x in (
                    t.get("route_label"), t.get("run_label"), t.get("direction"), t.get("trip_id"),
                    vehicle.get("bus_label"), vehicle.get("bus_id"),
                )
            ).casefold()
            compact_hay = re.sub(r"[^a-z0-9]", "", hay)
            if q in hay or (compact_q and compact_q in compact_hay):
                matches.append(t)
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise StopTimeError(f"No trip matched {selector!r}. Use --list-trips to see available values.")
        trips = matches

    if len(trips) == 1:
        return trips[0]

    # Directions are "to_school" and "from_school". In ordinary use, choose the
    # morning trip before noon and the afternoon trip after noon.
    desired = "toschool" if dt.datetime.now().hour < 12 else "fromschool"
    typed = [
        t
        for t in trips
        if re.sub(r"[^a-z0-9]", "", str(t.get("direction") or "").casefold()) == desired
    ]
    pool = typed or trips

    # If more than one remains, choose target scheduled time nearest to now.
    now = dt.datetime.now().hour * 60 + dt.datetime.now().minute
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for t in pool:
        m = _parse_clock_minutes(_trip_target_stop(t).get("scheduled_time"))
        scored.append((abs((m if m is not None else now + 9999) - now), t))
    return min(scored, key=lambda x: x[0])[1]


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_miles = 3958.7613
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r_miles * math.asin(math.sqrt(a))


def as_coordinate(value: Any, *, latitude: bool) -> Optional[float]:
    number = as_float(value)
    limit = 90.0 if latitude else 180.0
    return number if number is not None and -limit <= number <= limit else None
