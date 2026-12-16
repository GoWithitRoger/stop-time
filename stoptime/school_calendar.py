"""Optional, local-only school service calendar decisions.

The calendar file is JSON with this shape::

    {"timezone": "America/New_York", "dates": {
        "2026-09-08": {"status": "normal",
                        "starts": {"morning": "06:30"}},
        "2026-10-09": {"status": "early_release"},
        "2026-10-12": {"status": "no_service"}
    }}

Dates not present in the file are deliberately *unknown* and fail open.  The
module never infers weekends, holidays, or closures.  Files are optional and
must be owner-only (mode 0400/0600 are typical); callers can pass a path or
use :func:`load_calendar_file` directly.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from stoptime.household import household
from stoptime.clock import parse_clock_time


DEFAULT_MAX_BYTES = 1_048_576
DEFAULT_MAX_DATES = 3_000
_STATUSES = frozenset(("normal", "no_service", "early_release"))
_DIRECTIONS = frozenset(("morning", "afternoon"))


@dataclass(frozen=True)
class CalendarEntry:
    status: str
    starts: Mapping[str, time]


@dataclass(frozen=True)
class CalendarDecision:
    """A JSON-friendly answer to whether a direction may run now."""

    date: str
    direction: str
    status: str
    known: bool
    should_run: bool
    start: Optional[str]
    reason: str

    def as_dict(self) -> dict[str, Any]:
        """Return a stable mapping suitable for a CLI JSON response."""

        return {
            "date": self.date,
            "direction": self.direction,
            "status": self.status,
            "known": self.known,
            "should_run": self.should_run,
            "start": self.start,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SchoolCalendar:
    """Validated calendar and its explicit local timezone."""

    timezone: ZoneInfo
    dates: Mapping[date, CalendarEntry]

    def decision(self, when: datetime, direction: str) -> CalendarDecision:
        """Decide whether ``direction`` should run at aware ``when``.

        Naive datetimes are rejected: silently interpreting them in the
        machine timezone would undermine the calendar's explicit timezone.
        Before a configured start override, ``should_run`` is false.  Missing
        dates and entries without a start override fail open.
        """

        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError("when must be timezone-aware")
        direction = _validate_direction(direction)
        local = when.astimezone(self.timezone)
        day = local.date()
        entry = self.dates.get(day)
        if entry is None:
            return CalendarDecision(day.isoformat(), direction, "unknown", False, True, None,
                                    "unknown_calendar_date_fail_open")
        if entry.status == "no_service":
            return CalendarDecision(day.isoformat(), direction, entry.status, True, False, None,
                                    "no_service")
        start = entry.starts.get(direction)
        start_text = start.isoformat(timespec="seconds") if start is not None else None
        if start is None:
            return CalendarDecision(day.isoformat(), direction, entry.status, True, True, None,
                                    "no_start_override_fail_open")
        start_at = datetime.combine(day, start, tzinfo=self.timezone)
        if local < start_at:
            return CalendarDecision(day.isoformat(), direction, entry.status, True, False, start_text,
                                    "before_start_override")
        return CalendarDecision(day.isoformat(), direction, entry.status, True, True, start_text,
                                "after_start_override")


def _validate_direction(direction: Any) -> str:
    value = str(direction).strip().lower()
    if value not in _DIRECTIONS:
        raise ValueError("direction must be 'morning' or 'afternoon'")
    return value


def parse_calendar(data: Mapping[str, Any]) -> SchoolCalendar:
    """Validate a decoded calendar mapping and return a :class:`SchoolCalendar`."""

    if not isinstance(data, Mapping):
        raise ValueError("calendar JSON must be an object")
    timezone_name = household().timezone
    if data.get("timezone", timezone_name) != timezone_name:
        raise ValueError(f"calendar timezone must be {timezone_name}")
    raw_dates = data.get("dates")
    if not isinstance(raw_dates, Mapping) or len(raw_dates) > DEFAULT_MAX_DATES:
        raise ValueError("dates must be an object with at most 3000 entries")
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:  # pragma: no cover - platform failure
        raise ValueError(f"timezone unavailable: {timezone_name}") from exc
    entries: dict[date, CalendarEntry] = {}
    for raw_day, raw_entry in raw_dates.items():
        if not isinstance(raw_day, str):
            raise ValueError("calendar dates must be ISO date strings")
        try:
            parsed_day = date.fromisoformat(raw_day)
        except ValueError as exc:
            raise ValueError(f"invalid calendar date: {raw_day!r}") from exc
        if not isinstance(raw_entry, Mapping):
            raise ValueError(f"entry for {raw_day} must be an object")
        status = raw_entry.get("status")
        if status not in _STATUSES:
            raise ValueError(f"invalid status for {raw_day}: {status!r}")
        raw_starts = raw_entry.get("starts", {})
        if not isinstance(raw_starts, Mapping):
            raise ValueError(f"starts for {raw_day} must be an object")
        starts: dict[str, time] = {}
        for raw_direction, raw_clock in raw_starts.items():
            direction = _validate_direction(raw_direction)
            parsed_clock = parse_clock_time(raw_clock)
            if parsed_clock is None:
                raise ValueError(f"invalid start time for {raw_day}/{direction}")
            starts[direction] = parsed_clock
        entries[parsed_day] = CalendarEntry(status, starts)
    return SchoolCalendar(timezone, entries)


def load_calendar_file(path: os.PathLike[str] | str, *, max_bytes: int = DEFAULT_MAX_BYTES) -> SchoolCalendar:
    """Read and validate an owner-only calendar JSON file without following symlinks."""

    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    target = Path(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise ValueError(f"cannot open calendar file: {target}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("calendar path must be a regular file")
        if info.st_mode & 0o077:
            raise ValueError("calendar file must be owner-only (no group/other permissions)")
        if info.st_size > max_bytes:
            raise ValueError(f"calendar file exceeds {max_bytes} bytes")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            try:
                decoded = json.load(handle)
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError("invalid calendar JSON") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    return parse_calendar(decoded)


def calendar_decision(calendar: SchoolCalendar, when: datetime, direction: str) -> dict[str, Any]:
    """CLI-friendly helper returning a decision mapping."""

    return calendar.decision(when, direction).as_dict()


def calendar_decision_from_file(path: os.PathLike[str] | str, when: datetime, direction: str) -> dict[str, Any]:
    """Load a local calendar and return a CLI-friendly decision mapping."""

    return calendar_decision(load_calendar_file(path), when, direction)
