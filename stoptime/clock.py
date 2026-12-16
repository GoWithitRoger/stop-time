"""Validated clock parsing shared by tracking, alerts, and history modeling."""

from __future__ import annotations

import re
from datetime import datetime, time
from typing import Any, Optional


_CLOCK_FORMATS = (
    "%H:%M",
    "%H:%M:%S",
    "%I:%M%p",
    "%I:%M %p",
    "%I:%M:%S%p",
    "%I:%M:%S %p",
)
_EMBEDDED_CLOCK = re.compile(
    r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?(?![A-Z0-9])"
)


def parse_clock_time(value: Any) -> Optional[time]:
    """Parse a validated 12/24-hour clock, including one embedded in text."""

    if value is None:
        return None
    normalized = " ".join(str(value).strip().upper().replace(".", "").split())
    if not normalized:
        return None
    for pattern in _CLOCK_FORMATS:
        try:
            return datetime.strptime(normalized, pattern).time()
        except ValueError:
            continue

    match = _EMBEDDED_CLOCK.search(normalized)
    if match is None:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    second = int(match.group(3)) if match.group(3) is not None else 0
    meridiem = match.group(4)
    if not 0 <= minute <= 59 or not 0 <= second <= 59:
        return None
    if meridiem is not None:
        if not 1 <= hour <= 12:
            return None
        hour %= 12
        if meridiem == "PM":
            hour += 12
    elif not 0 <= hour <= 23:
        return None
    return time(hour, minute, second)


def parse_clock_minutes(value: Any) -> Optional[float]:
    """Return validated wall-clock minutes after midnight."""

    parsed = parse_clock_time(value)
    if parsed is None:
        return None
    return parsed.hour * 60.0 + parsed.minute + parsed.second / 60.0
