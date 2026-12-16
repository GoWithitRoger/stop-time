"""A simulated bus on a made-up route, so the whole app runs with no account.

The town, school, stop and coordinates are invented. The bus leaves the school,
drives a fixed route, waits at two earlier stops and reaches the family's
stop. A ``DayProfile`` changes how one day runs (a late departure, longer waits,
slower driving); ``python3 -m stoptime.demo_run`` uses it to invent several
different days. To watch a single run in real time with
``--data-source demo``, ``STOPTIME_DEMO_SPEED`` raises the speed (1 is real
time, 6 is six times faster).

This is also the model to follow when writing an adapter for a real service:
it implements exactly the four methods of ``BusDataSource`` and returns only the
neutral shapes from ``stoptime.data_source``.
"""

from __future__ import annotations

import datetime as dt
import math
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from stoptime.errors import DataSourceError, StopTimeError

# A straight-line road north from the school, with one jog, on an invented grid.
SCHOOL = (40.000, -105.000)
FAMILY_STOP = (40.100, -105.000)
_ROUTE = [
    SCHOOL,
    (40.030, -105.000),
    (40.045, -104.990),
    (40.070, -104.990),
    (40.085, -105.000),
    FAMILY_STOP,
]
# The only login the simulated source accepts when one is given. Collector runs
# give none (``requires_login`` is False); this exists so setup-link enrollment
# can be tried end to end with no real portal.
DEMO_EMAIL = "parent@example.com"
DEMO_PASSWORD = "demo-password"
STUDENT_ID = "demo-student-1"
VEHICLE_ID = "demo-bus-12"
RIDE_MINUTES = 14.0  # school to the family's stop, at speed 1
SCHOOL_WAIT_MINUTES = 1.0
SPEED_ENV = "STOPTIME_DEMO_SPEED"
# The bus stops twice before the family's stop (route points 1 and 3).
EARLIER_STOP_INDEXES = (1, 3)
NOMINAL_DWELL_SECONDS = 60.0


@dataclass(frozen=True)
class DayProfile:
    """How one simulated service day differs from the schedule.

    The default is a nominal day: the bus leaves on time, waits a minute at
    each earlier stop and reaches the family's stop 14 minutes after leaving.
    """

    departure_delay_minutes: float = 0.0  # leaves the school this much late
    dwell_seconds: Tuple[float, float] = (NOMINAL_DWELL_SECONDS, NOMINAL_DWELL_SECONDS)
    drive_factor: float = 1.0  # above 1 is slower driving between stops


_day_profile = DayProfile()


def set_day_profile(profile: Optional[DayProfile]) -> None:
    """Choose the day every new ``DemoSource`` simulates (demo and tests only)."""
    global _day_profile
    _day_profile = profile or DayProfile()


def _leg_lengths() -> List[float]:
    return [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(_ROUTE, _ROUTE[1:])]


def position_at(fraction: float) -> Tuple[float, float]:
    """Point a fraction (0 to 1) of the way along the route."""
    fraction = min(1.0, max(0.0, fraction))
    lengths = _leg_lengths()
    target = fraction * sum(lengths)
    for (start, end), length in zip(zip(_ROUTE, _ROUTE[1:]), lengths):
        if target <= length or (start, end) == (_ROUTE[-2], _ROUTE[-1]):
            share = 0.0 if length == 0 else min(1.0, target / length)
            return (
                start[0] + (end[0] - start[0]) * share,
                start[1] + (end[1] - start[1]) * share,
            )
        target -= length
    return FAMILY_STOP


def _stop_fractions() -> Tuple[float, float]:
    lengths = _leg_lengths()
    total = sum(lengths)
    return tuple(  # type: ignore[return-value]
        sum(lengths[:index]) / total for index in EARLIER_STOP_INDEXES
    )


def progress_at(minutes_since_leaving: float, profile: DayProfile) -> float:
    """Fraction of the route covered a number of minutes after leaving school."""
    if minutes_since_leaving <= 0:
        return 0.0
    first, second = _stop_fractions()
    moving = (RIDE_MINUTES - 2 * NOMINAL_DWELL_SECONDS / 60.0) * profile.drive_factor
    timeline = [
        (first, first * moving, profile.dwell_seconds[0] / 60.0),
        (second, (second - first) * moving, profile.dwell_seconds[1] / 60.0),
        (1.0, (1.0 - second) * moving, 0.0),
    ]
    remaining, covered = minutes_since_leaving, 0.0
    for end, drive, dwell in timeline:
        if remaining <= drive:
            return covered + (end - covered) * (remaining / drive if drive else 1.0)
        remaining -= drive
        covered = end
        if remaining <= dwell:
            return covered
        remaining -= dwell
    return 1.0


def _clock(moment: dt.datetime) -> str:
    return moment.strftime("%I:%M %p").lstrip("0")


class DemoSource:
    """Simulated ``BusDataSource``. No account, no network."""

    requires_login = False

    def __init__(self, email: str = "", password: str = "", *, debug: bool = False,
                 speed: Optional[float] = None, clock: Any = None,
                 profile: Optional[DayProfile] = None):
        raw = os.environ.get(SPEED_ENV, "1") if speed is None else speed
        try:
            self.speed = float(raw)
        except (TypeError, ValueError):
            raise StopTimeError(f"{SPEED_ENV} must be a number.") from None
        if not 0 < self.speed <= 60:
            raise StopTimeError(f"{SPEED_ENV} must be above 0 and at most 60.")
        # Looked up on each call so a replaced ``time.time`` (see demo_clock) is honoured.
        self._clock = clock if clock is not None else (lambda: time.time())
        self.profile = profile or _day_profile
        self._email, self._password = email, password
        self._signed_in = False
        self._started = float(self._clock())

    def sign_in(self) -> None:
        if (self._email or self._password) and (self._email, self._password) != (DEMO_EMAIL, DEMO_PASSWORD):
            raise DataSourceError("Demo sign-in refused.", status=401)
        self._signed_in = True
        self._started = float(self._clock())

    def _simulated_minutes(self) -> float:
        return (float(self._clock()) - self._started) / 60.0 * self.speed

    def get_students(self) -> List[Dict[str, Any]]:
        return [{
            "student_id": STUDENT_ID,
            "display_name": "Sam Demo",
            "school_label": "Maple Hollow Elementary",
            "access": "granted",
        }]

    def get_trips(self, student: Dict[str, Any]) -> List[Dict[str, Any]]:
        # Scheduled times are a few minutes after the demo starts, so the
        # simulated bus is always "on time" for the trip being watched. The
        # collector reads them as the machine's local clock.
        begin = dt.datetime.fromtimestamp(self._started).astimezone()
        leave = begin + dt.timedelta(minutes=SCHOOL_WAIT_MINUTES / self.speed)
        arrive = leave + dt.timedelta(minutes=RIDE_MINUTES / self.speed)
        bus = {"bus_id": VEHICLE_ID, "bus_label": "12"}
        school = {"latitude": SCHOOL[0], "longitude": SCHOOL[1], "scheduled_time": _clock(leave)}
        home = {"latitude": FAMILY_STOP[0], "longitude": FAMILY_STOP[1], "scheduled_time": _clock(arrive)}
        return [
            {
                "trip_id": "demo-afternoon", "direction": "from_school", "route_label": "R7",
                "run_label": "PM1", "bus": dict(bus), "school_stop": school, "family_stop": home,
            },
            {
                "trip_id": "demo-morning", "direction": "to_school", "route_label": "R7",
                "run_label": "AM1", "bus": dict(bus), "family_stop": home,
                "school_stop": {
                    **school,
                    "scheduled_time": _clock(arrive + dt.timedelta(minutes=14 / self.speed)),
                },
            },
        ]

    def get_live_bus(self, student: Dict[str, Any], trip: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        minutes = self._simulated_minutes()
        leaving = SCHOOL_WAIT_MINUTES + self.profile.departure_delay_minutes
        progress = progress_at(minutes - leaving, self.profile)
        fraction = 1.0 - progress if trip.get("direction") == "to_school" else progress
        latitude, longitude = position_at(fraction)
        reported = dt.datetime.fromtimestamp(float(self._clock()) - 5, tz=dt.timezone.utc)
        return {
            "latitude": round(latitude, 6),
            "longitude": round(longitude, 6),
            "reported_at": reported.isoformat(timespec="seconds"),
            "bus_id": VEHICLE_ID,
        }
