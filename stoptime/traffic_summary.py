"""Small display-only traffic comparison, independent of the bus ETA model.

Google's static duration is a traffic-independent reference for the same road
route, not a usual-departure-time or calibrated bus baseline. These coarse
relative-delay thresholds are app heuristics, not provider congestion ratings.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Mapping


def _timestamp(value):
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, dt.datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(dt.timezone.utc)


def _duration(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 < value <= 86_400 and math.isfinite(value) else None


def traffic_summary(provenance, *, now):
    """Summarize an accepted outlook's original traffic-aware road comparison.

    Call only after the parent projection's journey/day/target and lifecycle
    gates. This helper does not validate private route identities or change an
    ETA. It deliberately retains a valid older comparison: callers must keep
    the original ``trafficCheckedAt`` and qualify aged/retained data as a
    "Last check" rather than claim that conditions are current. ``timing``
    records the original request's meaning, never its freshness. A future
    forecast therefore remains "expected" after its departure time passes.
    """
    if not isinstance(provenance, Mapping):
        return None
    traffic = provenance.get("traffic")
    if not isinstance(traffic, Mapping):
        return None
    identity = provenance.get("identity") or {}
    route = provenance.get("route") or {}
    lifecycle = provenance.get("lifecycle") or {}
    if not all(isinstance(value, Mapping) for value in (identity, route, lifecycle)):
        return None
    if (identity.get("state") in ("invalid", "mismatch", "mismatched", "unmatched", "quarantined")
            or route.get("incompatible") or route.get("state") in ("incompatible", "ambiguous")
            or any(lifecycle.get(key) for key in ("quarantined", "assignmentChanged", "targetChanged",
                                                  "arrivalConfirmed", "invalidTelemetry"))):
        return None
    if (traffic.get("disposition") != "used" or traffic.get("provider") != "google_routes"
            or traffic.get("method") not in ("traffic_aware", "traffic_aware_ordered_route")
            or traffic.get("state") not in ("fresh", "conditional", "limited", "stale")):
        return None
    duration = _duration(traffic.get("durationSeconds"))
    reference = _duration(traffic.get("staticDurationSeconds"))
    current = _timestamp(now)
    requested = _timestamp(traffic.get("requestedAt"))
    fetched = _timestamp(traffic.get("fetchedAt"))
    departure = _timestamp(traffic.get("providerDepartureAt"))
    hypothesis = _timestamp(traffic.get("departureHypothesisAt"))
    if (None in (duration, reference, current, requested, fetched, departure, hypothesis)
            or not requested <= fetched <= current):
        return None
    source = traffic.get("sourceKind")
    fix = _timestamp(traffic.get("sourceFixAt"))
    expected = (source == "fixed_stop" and traffic.get("sourceFixAt") is None
                and requested < departure and departure == hypothesis)
    if expected:
        timing = "expected"
    else:
        # Never turn malformed or expired forecast metadata into a live label.
        if (traffic.get("phase") == "predeparture_forecast" or not requested <= departure <= fetched
                or hypothesis > fetched or source not in ("current_fix", "fixed_stop")):
            return None
        if source == "current_fix":
            if (identity.get("state") != "matched" or fix is None
                    or not fix <= requested or not fix <= hypothesis <= fetched):
                return None
        elif traffic.get("sourceFixAt") is not None:
            return None
        timing = "current"
    delay = max(0, duration - reference)
    if delay < 60 or delay < reference * .10:
        level = "light"
    elif delay >= 180 and delay >= reference * .35:
        level = "heavy"
    else:
        level = "moderate"
    return {"level": level, "timing": timing}
