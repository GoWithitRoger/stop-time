"""Source-fix validity and collector GPS health, independent of API liveness."""

from __future__ import annotations

import datetime as dt
import math
from typing import Any, Mapping, Optional

# Provider cadence includes repeated fixes and occasional skipped polls. These
# are operating tolerances, not permission to change a source timestamp.
MAX_FRESH_FIX_AGE_SECONDS = 180
NORMAL_TRAFFIC_AGE_SECONDS = 360
NORMAL_HEARTBEAT_AGE_SECONDS = 300
MAX_ANCHOR_FIX_GAP_SECONDS = 300


def parse_server_time(value: Any) -> Optional[dt.datetime]:
    if value in (None, ""):
        return None
    try:
        number = float(value)
        if number > 1e12:
            number /= 1000.0
        if number > 1e9:
            return dt.datetime.fromtimestamp(number, tz=dt.timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def _coordinate(value: Any, limit: float) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and -limit <= number <= limit else None


def sample_telemetry_state(sample: Mapping[str, Any]) -> str:
    """Classify one provider observation using its source clock, not receipt time."""
    if _coordinate(sample.get("busLatitude"), 90) is None or _coordinate(sample.get("busLongitude"), 180) is None:
        return "invalid"
    raw_fix_at = str(sample.get("gpsLastUpdate") or "").strip()
    if not raw_fix_at:
        return "unknown"
    fix_at = parse_server_time(raw_fix_at)
    observed_at = parse_server_time(sample.get("observedAt"))
    age_value = sample.get("gpsAgeSeconds")
    raw_age = str(age_value).strip() if age_value is not None else ""
    try:
        age = float(raw_age) if raw_age else None
    except ValueError:
        age = None
    if fix_at is None or observed_at is None or (raw_age and (age is None or not math.isfinite(age))):
        return "invalid"
    if (age is not None and not 0 <= age <= MAX_FRESH_FIX_AGE_SECONDS) or not -30 <= (observed_at - fix_at).total_seconds() <= MAX_FRESH_FIX_AGE_SECONDS:
        return "stale"
    return "fresh"


def collector_telemetry_health(
    state: Mapping[str, Any], now: dt.datetime, *, grace_seconds: float = 180.0,
) -> dict[str, Any]:
    """Explain whether an active API heartbeat contains usable current GPS."""
    observed_fix = parse_server_time(state.get("lastObservedGpsFixAt"))
    fresh_received = parse_server_time(state.get("lastLiveGpsAt"))
    started = parse_server_time(state.get("startedAt"))
    api_received = parse_server_time(state.get("lastSuccessfulApiAt"))
    def age(stamp: Optional[dt.datetime]) -> Optional[float]:
        return round(max(0.0, (now - stamp).total_seconds()), 1) if stamp is not None and stamp <= now else None

    observed_age = age(observed_fix)
    fresh_age = age(fresh_received)
    result = {
        "state": "awaiting_first_response",
        "lastObservedFixAt": observed_fix.isoformat(timespec="seconds") if observed_fix else None,
        "observedFixAgeSeconds": observed_age,
        "lastFreshGpsReceivedAt": fresh_received.isoformat(timespec="seconds") if fresh_received else None,
        "freshGpsReceiptAgeSeconds": fresh_age,
        "lastApiResponseAgeSeconds": age(api_received),
        "attentionRequired": False,
    }
    phase = state.get("phase", state.get("state"))
    latest = state.get("lastTelemetryState")
    if latest is None and api_received is not None:
        latest = "fresh" if fresh_received == api_received else "no_current_fix"
    if phase not in {"starting", "tracking"}:
        result["state"] = "not_active"
    elif latest == "fresh" and observed_fix and observed_age is not None and observed_age <= MAX_FRESH_FIX_AGE_SECONDS:
        result["state"] = "fresh"
    elif latest == "fresh" and observed_fix is None and fresh_received and fresh_age is not None and fresh_age <= MAX_FRESH_FIX_AGE_SECONDS:
        # Older v5 run state did not persist the source clock. Its fresh-GPS
        # counter remains useful during migration, but only briefly.
        result["state"] = "fresh"
    elif latest == "stale" or (latest == "fresh" and observed_fix and observed_age is not None and observed_age > MAX_FRESH_FIX_AGE_SECONDS):
        result["state"] = "stale_gps"
    elif latest in {"invalid", "unknown", "no_current_fix", "fresh"}:
        result["state"] = "no_current_fix"
    if result["state"] in {"stale_gps", "no_current_fix"}:
        reference = fresh_received or started
        reference_age = age(reference)
        result["attentionRequired"] = reference_age is not None and reference_age > grace_seconds
    return result
