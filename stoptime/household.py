"""Household-specific values, read once from one ignored local file.

Everything that identifies a family or deployment (time zone, collection and
reminder times, LaunchAgent label prefix, publish origin, parent-page contact,
optional weather station)
lives in ``household.local.json`` at the project root. ``household.example.json``
shows the shape. Nothing is read at import time: call :func:`household` when a
value is needed.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from stoptime.errors import StopTimeError

HOUSEHOLD_ENV = "STOPTIME_HOUSEHOLD_FILE"
HOUSEHOLD_FILENAME = "household.local.json"
EXAMPLE_FILENAME = "household.example.json"
DIRECTIONS = ("toSchool", "fromSchool")
_CLOCK = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_PREFIX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]$")
# Stricter than RFC 5322 so the address is safe in a mailto: link on the parent page.
_EMAIL = re.compile(r"^[^@\s<>\"'?&#%]+@[^@\s<>\"'?&#%]+\.[^@\s<>\"'?&#%]+$")
_KEYS = {"timezone", "collectionStart", "reminders", "predepartureCutoff",
         "agentLabelPrefix", "publishOrigins", "contact", "weatherStation"}
DEFAULT_WEATHER_STATION = "KDAL"
_STATION = re.compile(r"^[A-Z][A-Z0-9]{2,4}$")


def household_path() -> Path:
    override = os.environ.get(HOUSEHOLD_ENV)
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent.parent / HOUSEHOLD_FILENAME


def parse_clock(value: str) -> dt.time:
    hour, minute = value.split(":")
    return dt.time(int(hour), int(minute))


@dataclass(frozen=True)
class Household:
    timezone: str
    collection_start: dict[str, str]
    reminders: dict[str, str]
    predeparture_cutoff: str
    agent_label_prefix: str
    publish_origins: tuple[str, ...]
    contact: dict[str, str]
    weather_station: str = DEFAULT_WEATHER_STATION

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def collection_start_time(self, direction: str) -> dt.time:
        return parse_clock(self.collection_start[direction])

    def reminder_time(self, direction: str) -> dt.time:
        return parse_clock(self.reminders[direction])

    @property
    def predeparture_cutoff_time(self) -> dt.time:
        return parse_clock(self.predeparture_cutoff)

    def agent_label(self, suffix: str) -> str:
        return f"{self.agent_label_prefix}.{suffix}"


def _fail(path: Path, reason: str) -> StopTimeError:
    return StopTimeError(
        f"Household file {path} {reason}. Copy {EXAMPLE_FILENAME} to "
        f"{HOUSEHOLD_FILENAME} (or set {HOUSEHOLD_ENV}) and fill in your values."
    )


def _clock_pair(path: Path, data: dict[str, Any], key: str) -> dict[str, str]:
    value = data.get(key)
    if (not isinstance(value, dict) or set(value) != set(DIRECTIONS)
            or any(not isinstance(item, str) or not _CLOCK.match(item) for item in value.values())):
        raise _fail(path, f'needs "{key}" with "toSchool" and "fromSchool" as "HH:MM"')
    return {direction: value[direction] for direction in DIRECTIONS}


def parse_household(data: object, path: Path) -> Household:
    if not isinstance(data, dict):
        raise _fail(path, "must contain a JSON object")
    unknown = {key for key in data if key not in _KEYS and not key.startswith("_")}
    if unknown:
        raise _fail(path, f"has unknown keys: {', '.join(sorted(unknown))}")
    timezone = data.get("timezone")
    try:
        if not isinstance(timezone, str) or not timezone:
            raise ZoneInfoNotFoundError(str(timezone))
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise _fail(path, 'needs "timezone" as an IANA name such as "America/New_York"') from None
    collection = _clock_pair(path, data, "collectionStart")
    reminders = _clock_pair(path, data, "reminders")
    cutoff = data.get("predepartureCutoff")
    if not isinstance(cutoff, str) or not _CLOCK.match(cutoff):
        raise _fail(path, 'needs "predepartureCutoff" as "HH:MM"')
    prefix = data.get("agentLabelPrefix")
    if not isinstance(prefix, str) or not _PREFIX.match(prefix):
        raise _fail(path, 'needs "agentLabelPrefix" as a reverse-DNS style label prefix')
    origins = data.get("publishOrigins")
    if not isinstance(origins, list) or not all(isinstance(item, str) for item in origins):
        raise _fail(path, 'needs "publishOrigins" as a list of https origins')
    for origin in origins:
        parsed = urlparse(origin)
        if (parsed.scheme != "https" or not parsed.netloc or parsed.username
                or origin.rstrip("/") != f"https://{parsed.netloc}"):
            raise _fail(path, f'has an invalid publish origin {origin!r}; use "https://host" with no path')
    contact = data.get("contact")
    if (not isinstance(contact, dict) or set(contact) != {"name", "email"}
            or not isinstance(contact["name"], str) or not contact["name"].strip()
            or not isinstance(contact["email"], str) or not _EMAIL.match(contact["email"])):
        raise _fail(path, 'needs "contact" with "name" and "email"')
    station = data.get("weatherStation", DEFAULT_WEATHER_STATION)
    if not isinstance(station, str) or not _STATION.match(station.strip().upper()):
        raise _fail(path, 'needs "weatherStation" as a public National Weather Service station id such as "KDAL"')
    return Household(
        weather_station=station.strip().upper(),
        timezone=timezone, collection_start=collection, reminders=reminders,
        predeparture_cutoff=cutoff, agent_label_prefix=prefix,
        publish_origins=tuple(origin.rstrip("/") for origin in origins),
        contact={"name": contact["name"].strip(), "email": contact["email"]},
    )


def load_household(path: Optional[Path] = None) -> Household:
    path = Path(path) if path is not None else household_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise _fail(path, "is missing") from None
    except (OSError, UnicodeError):
        raise _fail(path, "could not be read") from None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise _fail(path, "is not valid JSON") from None
    return parse_household(data, path)


_cache: Optional[tuple[Path, Household]] = None


def household() -> Household:
    """Return the cached household, loading it on first use."""
    global _cache
    path = household_path()
    if _cache is None or _cache[0] != path:
        _cache = (path, load_household(path))
    return _cache[1]


def reset_cache() -> None:
    global _cache
    _cache = None


def zone() -> ZoneInfo:
    return household().zone
