"""Optional weather context from one public station, never an input to ETA arithmetic.

Only the public National Weather Service station named by ``weatherStation`` in
the household file (default KDAL, Dallas Love Field) and the grid discovered
from its published geometry are queried. No route, student stop or device coordinates leave this
module. The existing application heartbeat owns acquisition; publishers only
read a sanitized projection. Observations describe the area at their measured
clock, while future pickup clocks always select an hourly forecast.
"""
from __future__ import annotations

from stoptime.household import household
from stoptime.household import zone
from stoptime.telemetry import NORMAL_HEARTBEAT_AGE_SECONDS

import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from stoptime.school_calendar import calendar_decision_from_file
from stoptime.clock import parse_clock_time
from stoptime.run_state import read_run_state

UTC = dt.timezone.utc
NAMES = {"toSchool": "morning", "fromSchool": "afternoon"}
CONDITIONS = frozenset(("clear", "cloudy", "rain", "snow", "thunderstorms", "fog", "wind"))
PUBLIC_FIELDS = ("condition", "source", "issuedAt", "validFrom", "validUntil")
API_STATIONS = "https://api.weather.gov/stations/"
USER_AGENT = "StopTimeWeather/1.0 (public weather context; no personal locations)"
REFRESH_SECONDS = 1800
TOTAL_FETCH_SECONDS = 5.0
COLD_FETCH_SECONDS = 15.0
PARTIAL_RETRY_SECONDS = 60
METADATA_MAX_AGE_SECONDS = 30 * 86400
FORECAST_MAX_AGE_SECONDS = 12 * 3600
OBSERVATION_MAX_AGE_SECONDS = 90 * 60
MAX_BYTES = 2 * 1024 * 1024
CACHE_NAME = "weather-cache.json"
HISTORY_NAME = "weather-history.jsonl"


def station_id():
    return household().weather_station


def station_url():
    return API_STATIONS + station_id()


def observation_url():
    return station_url() + "/observations/latest"


def _stamp(value):
    if isinstance(value, dt.datetime):
        return value.astimezone(UTC) if value.utcoffset() is not None else None
    if not isinstance(value, str):
        return None
    try:
        result = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(UTC) if result.utcoffset() is not None else None
    except ValueError:
        return None


def _iso(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _check_file(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError("Weather state must be an owner-only regular file")


def _read_private(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        _check_file(handle.fileno())
        raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Weather state too large")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Weather state must be an object")
        return value


def _optional_private(path):
    try:
        return _read_private(path)
    except (OSError, ValueError):
        return {}


def _write_private(path, value):
    path = Path(path)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Unsafe weather state path")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = handle.name
            os.fchmod(handle.fileno(), 0o600)
            json.dump(value, handle, separators=(",", ":"), allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            os.unlink(temporary)


def _allowed_url(url, *, hourly=False):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc != "api.weather.gov"
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            return False
        pattern = (r"/gridpoints/[A-Z]{3}/-?\d+,-?\d+/forecast/hourly" if hourly else
                   r"(?:/stations/" + re.escape(station_id()) + r"(?:/observations/latest)?|/points/-?\d+(?:\.\d+)?,-?\d+(?:\.\d+)?)")
        return re.fullmatch(pattern, parsed.path) is not None
    except ValueError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Weather redirects are not permitted")


def _fetch_json(url, deadline):
    """Bounded, verified HTTPS only; never forward data through redirects."""
    if not (_allowed_url(url) or _allowed_url(url, hourly=True)):
        raise ValueError("Untrusted weather endpoint")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Weather acquisition budget exhausted")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                 "Accept": "application/geo+json"})
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(request, timeout=min(3.0, remaining)) as response:
        if response.geturl() != url:
            raise ValueError("Unexpected weather endpoint")
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES or time.monotonic() > deadline:
        raise ValueError("Weather response exceeded acquisition bounds")
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Weather response must be an object")
    return value


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _measurement(value):
    return _finite(value.get("value")) if isinstance(value, dict) else None


def _temperature_c(value):
    if not isinstance(value, dict):
        return None
    number = _measurement(value)
    if number is None:
        return None
    if value.get("unitCode") == "wmoUnit:degC":
        return number
    if value.get("unitCode") == "wmoUnit:degF":
        return (number-32) * 5 / 9
    return None


def _precipitation_mm(value):
    if not isinstance(value, dict):
        return None
    number = _measurement(value)
    factors = {"wmoUnit:mm": 1., "wmoUnit:m": 1000., "wmoUnit:in": 25.4}
    unit = value.get("unitCode")
    return number * factors[unit] if number is not None and number >= 0 and unit in factors else None


def _wind_mps(value):
    if isinstance(value, dict):
        number = _measurement(value)
        unit = value.get("unitCode")
        if number is None or number < 0:
            return None
        factors = {"wmoUnit:m_s-1": 1., "wmoUnit:km_h-1": 1 / 3.6,
                   "wmoUnit:mi_h-1": 0.44704, "wmoUnit:kn": 0.514444}
        return number * factors[unit] if unit in factors else None
    if isinstance(value, str):
        numbers = [float(number) for number in re.findall(r"\d+(?:\.\d+)?", value)]
        factors = {"mph": 0.44704, "km/h": 1 / 3.6, "kts": 0.514444, "m/s": 1.}
        factor = next((factor for unit, factor in factors.items() if unit in value.lower()), None)
        return max(numbers) * factor if numbers and factor is not None else None
    return None


def _condition(text, wind=None, gust=None):
    text = text.lower() if isinstance(text, str) else ""
    for condition, words in (("thunderstorms", ("thunder",)),
                             ("snow", ("snow", "sleet", "ice pellet", "wintry", "freezing rain")),
                             ("rain", ("rain", "shower", "drizzle")),
                             ("fog", ("fog", "mist", "haze"))):
        if any(word in text for word in words):
            return condition
    if any(word in text for word in ("windy", "breezy")) or any(
            value is not None and value >= 11.176 for value in (wind, gust)):
        return "wind"
    if any(word in text for word in ("cloud", "overcast")):
        return "cloudy"
    if any(word in text for word in ("clear", "sunny", "fair")):
        return "clear"
    return None


def _normalize_observation(value, now):
    properties = value.get("properties")
    if not isinstance(properties, dict):
        return None
    issued = _stamp(properties.get("timestamp"))
    wind, gust = [_wind_mps(properties.get(key)) for key in ("windSpeed", "windGust")]
    condition = _condition(properties.get("textDescription"), wind, gust)
    if issued is None or not 0 <= (now-issued).total_seconds() < OBSERVATION_MAX_AGE_SECONDS or condition is None:
        return None
    return {"condition": condition, "source": "observed", "issuedAt": _iso(issued),
            "validFrom": _iso(issued), "validUntil": _iso(issued + dt.timedelta(seconds=OBSERVATION_MAX_AGE_SECONDS)),
            "temperatureC": _temperature_c(properties.get("temperature")),
            "windSpeedMps": wind, "windGustMps": gust,
            "precipitationLastHourMm": _precipitation_mm(properties.get("precipitationLastHour"))}


def _normalize_forecast(value, now):
    properties = value.get("properties")
    if not isinstance(properties, dict):
        raise ValueError("Missing hourly forecast properties")
    issued = _stamp(properties.get("generatedAt")) or _stamp(properties.get("updateTime"))
    periods = properties.get("periods")
    if (issued is None or not 0 <= (now-issued).total_seconds() < FORECAST_MAX_AGE_SECONDS
            or not isinstance(periods, list) or len(periods) > 200):
        raise ValueError("Invalid hourly forecast issuance")
    result = []
    for period in periods:
        if not isinstance(period, dict):
            continue
        start, end = [_stamp(period.get(key)) for key in ("startTime", "endTime")]
        wind = _wind_mps(period.get("windSpeed"))
        condition = _condition(period.get("shortForecast"), wind)
        if (start is None or end is None or not 0 < (end-start).total_seconds() <= 7200
                or end <= now or start > now + dt.timedelta(days=3) or condition is None):
            continue
        temperature = _finite(period.get("temperature"))
        if temperature is not None:
            temperature = ((temperature-32) * 5 / 9 if period.get("temperatureUnit") == "F"
                           else temperature if period.get("temperatureUnit") == "C" else None)
        probability = _measurement(period.get("probabilityOfPrecipitation"))
        result.append({"condition": condition, "source": "forecast", "issuedAt": _iso(issued),
                       "validFrom": _iso(start), "validUntil": _iso(end), "temperatureC": temperature,
                       "windSpeedMps": wind,
                       "precipitationProbabilityPercent": probability if probability is not None and 0 <= probability <= 100 else None})
    if not result:
        raise ValueError("No usable hourly forecast periods")
    return sorted(result, key=lambda item: item["validFrom"])


def _forecast_endpoint(cache, now, deadline):
    metadata = cache.get("metadata") or {}
    verified = _stamp(metadata.get("verifiedAt")) if isinstance(metadata, dict) else None
    if (verified is not None and 0 <= (now-verified).total_seconds() < METADATA_MAX_AGE_SECONDS
            and metadata.get("station") == station_id()
            and _allowed_url(metadata.get("hourlyUrl"), hourly=True)):
        return metadata["hourlyUrl"]
    station = _fetch_json(station_url(), deadline)
    properties = station.get("properties") or {}
    geometry = station.get("geometry")
    coordinates = geometry.get("coordinates") if isinstance(geometry, dict) else None
    if (not isinstance(properties, dict) or properties.get("stationIdentifier") != station_id()
            or not isinstance(coordinates, list) or len(coordinates) != 2):
        raise ValueError("Unverified public station metadata")
    longitude, latitude = [_finite(number) for number in coordinates]
    if latitude is None or longitude is None or not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        raise ValueError("Invalid public station geometry")
    points = _fetch_json("https://api.weather.gov/points/{:.4f},{:.4f}".format(latitude, longitude), deadline)
    point_properties = points.get("properties")
    hourly = point_properties.get("forecastHourly") if isinstance(point_properties, dict) else None
    if not _allowed_url(hourly, hourly=True):
        raise ValueError("Unverified public hourly endpoint")
    cache["metadata"] = {"verifiedAt": _iso(now), "hourlyUrl": hourly, "station": station_id()}
    return hourly


def _scheduled_target(data_dir, direction, now):
    name = NAMES[direction]
    context = _optional_private(data_dir / (name + "-prediction-context.json"))
    verified = _stamp(context.get("verifiedAt"))
    sample = context.get("sample")
    if (context.get("direction") == direction and verified is not None
            and 0 <= (now-verified).total_seconds() <= 7 * 86400 and isinstance(sample, dict)):
        clock = parse_clock_time(sample.get("targetStopTime"))
        if clock is not None:
            return dt.datetime.combine(now.astimezone(zone()).date(), clock, tzinfo=zone()).astimezone(UTC)
    # Reuse the existing configured reminder timetable and its pickup offset.
    from stoptime.reminders import schedule
    clock = schedule()[direction][2]
    return (dt.datetime.combine(now.astimezone(zone()).date(), clock, tzinfo=zone())
            + dt.timedelta(minutes=20)).astimezone(UTC)


def _eligible(data_dir, direction, now, target):
    local = now.astimezone(zone())
    name = NAMES[direction]
    calendar_path = data_dir / "service-calendar.json"
    calendar = (calendar_decision_from_file(calendar_path, now, name) if calendar_path.exists()
                else {"status": "unknown", "known": False})
    if (calendar.get("status") == "no_service" or direction == "fromSchool" and calendar.get("status") == "early_release"
            or local.weekday() >= 5 and not calendar.get("known")):
        return False
    run = (read_run_state(data_dir / (name + "-state.json"))
           or read_run_state(data_dir / (direction + "-state.json")))
    if run and run.get("serviceDate") == local.date().isoformat() and run.get("direction") == direction:
        if run.get("arrivalConfirmed") or run.get("exitReason") in {"arrival_confirmed", "no_service"}:
            return False
        updated = _stamp(run.get("updatedAt"))
        if run.get("phase") in {"starting", "tracking"} and updated is not None and 0 <= (now-updated).total_seconds() <= NORMAL_HEARTBEAT_AGE_SECONDS:
            return True
    start = target - dt.timedelta(hours=3)
    if direction == "toSchool":
        start = max(start, dt.datetime.combine(local.date(), household().predeparture_cutoff_time, tzinfo=zone()).astimezone(UTC))
    return target.astimezone(zone()).date() == local.date() and start <= now < target + dt.timedelta(hours=1)


def _archive(data_dir, cache, eligible, targets, now):
    """Append immutable records; a locked tail scan also deduplicates restarts."""
    rows = []
    day = now.astimezone(zone()).date().isoformat()
    for direction in eligible:
        records = [cache.get("observation")] + list(cache.get("forecast") or [])
        target = targets[direction]
        for record in records:
            if not isinstance(record, dict):
                continue
            start, end = _stamp(record.get("validFrom")), _stamp(record.get("validUntil"))
            if start is None or end is None or end <= target - dt.timedelta(hours=3) or start >= target + dt.timedelta(hours=1):
                continue
            row = {"schemaVersion": 1, "provider": "nws", "station": station_id(),
                   "serviceDate": day, "direction": direction, "weather": record}
            row["id"] = hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
            row["capturedAt"] = _iso(now)
            rows.append(row)
    if not rows:
        return 0
    path = data_dir / HISTORY_NAME
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as handle:
        _check_file(handle.fileno())
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        size = os.fstat(handle.fileno()).st_size
        # The latest two MiB contain far more than a day of normalized records.
        handle.seek(max(0, size-MAX_BYTES))
        tail = handle.read(MAX_BYTES)
        existing = set()
        for line in tail.splitlines():
            try:
                value = json.loads(line)
                if isinstance(value, dict):
                    existing.add(value.get("id"))
            except ValueError:
                continue
        handle.seek(0, os.SEEK_END)
        added = 0
        if tail and not tail.endswith("\n"):
            handle.write("\n")
        for row in rows:
            if row["id"] not in existing:
                handle.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")
                existing.add(row["id"])
                added += 1
        handle.flush()
        os.fsync(handle.fileno())
        return added


def _metadata_fresh(cache, now):
    metadata = cache.get("metadata")
    if not isinstance(metadata, dict):
        return False
    verified = _stamp(metadata.get("verifiedAt"))
    return (verified is not None and 0 <= (now-verified).total_seconds() < METADATA_MAX_AGE_SECONDS
            and _allowed_url(metadata.get("hourlyUrl"), hourly=True))


def _component_fresh(cache, component, now):
    fetched = _stamp(cache.get(component + "FetchedAt"))
    record = cache.get(component)
    if component == "observation":
        # Migrate an earlier partial cache without issuing the same successful
        # observation request a second time on its next heartbeat.
        if fetched is None and isinstance(record, dict):
            fetched = _stamp(cache.get("lastAttemptAt"))
        usable = _public_record(record, now, now) is not None
    else:
        usable = (isinstance(record, list) and bool(record)
                  and any(isinstance(row, dict) and _stamp(row.get("validUntil")) is not None
                          and _stamp(row["validUntil"]) > now for row in record))
    return fetched is not None and 0 <= (now-fetched).total_seconds() < REFRESH_SECONDS and usable


def _failure_category(error):
    if isinstance(error, urllib.error.HTTPError):
        return "http"
    if isinstance(error, (TimeoutError,)):
        return "timeout"
    if isinstance(error, urllib.error.URLError):
        return "timeout" if isinstance(error.reason, TimeoutError) else "network"
    if isinstance(error, OSError):
        return "network"
    return "normalization"


def emit_weather(data_dir, *, now=None):
    """Best-effort 30-minute refresh, with one prompt partial-failure retry.

    Forecast and notification work must run first. No new service, collector
    lease, provider key, ETA arithmetic or user-reported weather mutation.
    """
    now = _stamp(now) if now is not None else dt.datetime.now(UTC)
    if now is None:
        return 0
    data_dir = Path(data_dir)
    try:
        targets = {direction: _scheduled_target(data_dir, direction, now) for direction in NAMES}
        eligible = [direction for direction in NAMES if _eligible(data_dir, direction, now, targets[direction])]
        if not eligible or not data_dir.is_dir() or data_dir.is_symlink():
            return 0
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(data_dir / "weather.lock", flags, 0o600)
        with os.fdopen(fd, "r+") as lock:
            _check_file(lock.fileno())
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            cache = _optional_private(data_dir / CACHE_NAME)
            attempted = _stamp(cache.get("lastAttemptAt"))
            next_attempt = _stamp(cache.get("nextAttemptAt"))
            count = cache.get("failureCount", 0)
            count = count if isinstance(count, int) and 0 <= count <= 8 else 0
            observation_fresh = _component_fresh(cache, "observation", now)
            forecast_fresh = _component_fresh(cache, "forecast", now)
            metadata_fresh = _metadata_fresh(cache, now)
            # Recover old cold-start caches whose first missing hourly request
            # was incorrectly deferred for thirty minutes. Only one prompt
            # retry is allowed before persistent failures use normal backoff.
            partial_retry = (count == 1 and not forecast_fresh and (observation_fresh or metadata_fresh)
                             and attempted is not None
                             and PARTIAL_RETRY_SECONDS <= (now-attempted).total_seconds() < REFRESH_SECONDS)
            if (not partial_retry and (next_attempt is not None and now < next_attempt
                    or next_attempt is None and attempted is not None
                    and (now-attempted).total_seconds() < REFRESH_SECONDS)):
                return 0
            # Persist a conservative restart gate before bounded network work.
            cache.update(schemaVersion=1, lastAttemptAt=_iso(now),
                         nextAttemptAt=_iso(now + dt.timedelta(seconds=REFRESH_SECONDS)))
            _write_private(data_dir / CACHE_NAME, cache)
            started = time.monotonic()
            deadline = started + (TOTAL_FETCH_SECONDS if metadata_fresh else COLD_FETCH_SECONDS)
            errors = cache.get("lastErrors")
            errors = ({key: value for key, value in errors.items()
                       if key in {"observation", "forecast"} and value in {"timeout", "http", "network", "normalization"}}
                      if isinstance(errors, dict) else {})
            if not observation_fresh:
                try:
                    payload = _fetch_json(observation_url(), deadline)
                    received = now + dt.timedelta(seconds=max(0., time.monotonic()-started))
                    observation = _normalize_observation(payload, received)
                    if observation is None:
                        raise ValueError("No usable observation")
                    cache["observation"] = observation
                    cache["observationFetchedAt"] = _iso(received)
                    errors.pop("observation", None)
                except (OSError, ValueError, TypeError, KeyError) as error:
                    errors["observation"] = _failure_category(error)
            if not forecast_fresh:
                try:
                    hourly = _forecast_endpoint(cache, now, deadline)
                    payload = _fetch_json(hourly, deadline)
                    # NWS may generate this response after the heartbeat began.
                    # Normalize against receipt, preserving its original issue
                    # clock without admitting genuinely future-issued data.
                    received = now + dt.timedelta(seconds=max(0., time.monotonic()-started))
                    cache["forecast"] = _normalize_forecast(payload, received)
                    cache["forecastFetchedAt"] = _iso(received)
                    errors.pop("forecast", None)
                except (OSError, ValueError, TypeError, KeyError) as error:
                    errors["forecast"] = _failure_category(error)
            count = min(count+1, 8) if errors else 0
            cache["failureCount"] = count
            cache["lastErrors"] = errors
            completed_piece = (_component_fresh(cache, "observation", now)
                               or _component_fresh(cache, "forecast", now) or _metadata_fresh(cache, now))
            delay = (PARTIAL_RETRY_SECONDS if errors and count == 1 and completed_piece else
                     min(4 * 3600, REFRESH_SECONDS * (2 ** max(0, count-1))))
            cache["nextAttemptAt"] = _iso(now + dt.timedelta(seconds=delay))
            _write_private(data_dir / CACHE_NAME, cache)
            captured = now + dt.timedelta(seconds=max(0., time.monotonic()-started))
            return _archive(data_dir, cache, eligible, targets, captured)
    except (OSError, ValueError, TypeError, KeyError):
        return 0


def _public_record(record, now, target):
    if not isinstance(record, dict) or record.get("condition") not in CONDITIONS:
        return None
    source = record.get("source")
    issued, start, end = [_stamp(record.get(key)) for key in ("issuedAt", "validFrom", "validUntil")]
    if issued is None or start is None or end is None or not start < end or issued > now:
        return None
    if source == "forecast":
        if (not 0 <= (now-issued).total_seconds() < FORECAST_MAX_AGE_SECONDS
                or not start <= target < end or now >= end
                or (end-start).total_seconds() > 7200 or target > now + dt.timedelta(hours=24)):
            return None
    elif source == "observed":
        # Never promote a present observation into tomorrow's/future weather.
        if (target > now or not start <= now < end
                or (end-start).total_seconds() > OBSERVATION_MAX_AGE_SECONDS
                or not 0 <= (now-issued).total_seconds() < OBSERVATION_MAX_AGE_SECONDS):
            return None
    else:
        return None
    return {key: record[key] for key in PUBLIC_FIELDS}


def public_weather(data_dir, *, now=None, targets=None):
    """Read-only per-direction context, with no location IDs or raw descriptions.

    Targets are the caller's already-projected pickup clocks, not inputs to a
    recalculation. Missing clocks use authenticated stop times or the existing
    reminder timetable. No requests, file writes or exact-stop weather claim.
    """
    result = {direction: None for direction in NAMES}
    now = _stamp(now) if now is not None else dt.datetime.now(UTC)
    if now is None:
        return result
    data_dir = Path(data_dir)
    cache = _optional_private(data_dir / CACHE_NAME)
    fetched = _stamp(cache.get("forecastFetchedAt"))
    forecasts = cache.get("forecast")
    forecasts = forecasts if isinstance(forecasts, list) and len(forecasts) <= 200 else []
    for direction in NAMES:
        try:
            supplied = targets.get(direction) if isinstance(targets, dict) else None
            target = _stamp(supplied) or _scheduled_target(data_dir, direction, now)
            if not _eligible(data_dir, direction, now, target):
                continue
            if target <= now:
                result[direction] = _public_record(cache.get("observation"), now, target)
            if result[direction] is None and fetched is not None and 0 <= (now-fetched).total_seconds() < FORECAST_MAX_AGE_SECONDS:
                result[direction] = next((public for record in forecasts
                                          for public in [_public_record(record, now, target)] if public is not None), None)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return result
