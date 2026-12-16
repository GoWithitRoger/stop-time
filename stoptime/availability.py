"""Small stateful monitor for missing live GPS around a scheduled stop."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from stoptime.clock import parse_clock_time


NO_LIVE_GPS_NEAR_SCHEDULE = "no_live_gps_near_schedule"
SOURCE_UNAVAILABLE = "source_unavailable"
_WINDOW = timedelta(minutes=30)


def _scheduled_datetime(now: datetime, scheduled_time: str) -> datetime | None:
    """Parse a local clock value and attach the timezone from ``now``."""
    if not isinstance(scheduled_time, str) or now.tzinfo is None or now.utcoffset() is None:
        return None

    parsed = parse_clock_time(scheduled_time)
    if parsed is None:
        return None

    # Pick the nearest occurrence, which also handles schedules around midnight.
    candidates = [
        datetime.combine(now.date() + timedelta(days=offset), parsed, tzinfo=now.tzinfo)
        for offset in (-1, 0, 1)
    ]
    return min(candidates, key=lambda candidate: abs(candidate - now))


class AvailabilityMonitor:
    """Track consecutive missing fixes and report a debounced anomaly."""

    def __init__(self, required_observations: int = 3) -> None:
        if required_observations < 1:
            raise ValueError("required_observations must be positive")
        self.required_observations = required_observations
        self._consecutive_missing = 0
        self._active = False

    def update(
        self, now: datetime, scheduled_time: str, has_live: bool
    ) -> dict[str, Any]:
        """Process an observation and return ``active`` and ``new`` alert codes.

        Both values are either ``no_live_gps_near_schedule`` or ``None``.
        ``new`` is populated only on the transition into the active state.
        """
        scheduled = _scheduled_datetime(now, scheduled_time)
        in_window = scheduled is not None and abs(now - scheduled) <= _WINDOW

        if not in_window or has_live:
            self._consecutive_missing = 0
            self._active = False
            return {"active": None, "new": None}

        self._consecutive_missing += 1
        newly_active = False
        if not self._active and self._consecutive_missing >= self.required_observations:
            self._active = True
            newly_active = True

        code = NO_LIVE_GPS_NEAR_SCHEDULE if self._active else None
        return {"active": code, "new": code if newly_active else None}


class ServiceFailureMonitor:
    """Debounce consecutive transient data-source failures."""

    def __init__(self, required_failures: int = 3) -> None:
        if required_failures < 1:
            raise ValueError("required_failures must be positive")
        self.required_failures = required_failures
        self._consecutive_failures = 0
        self._active = False

    def update(self, *, failed: bool) -> dict[str, Any]:
        if not failed:
            self._consecutive_failures = 0
            self._active = False
            return {"active": None, "new": None}

        self._consecutive_failures += 1
        newly_active = False
        if not self._active and self._consecutive_failures >= self.required_failures:
            self._active = True
            newly_active = True
        code = SOURCE_UNAVAILABLE if self._active else None
        return {"active": code, "new": code if newly_active else None}
