"""Stateful, local arrival-soon notice gating for the tracker."""

from __future__ import annotations

import datetime as dt
import math
from stoptime.forecasting import OutlookResult
from typing import Any, Dict, Iterable, List, Optional


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _timestamp(value: Any) -> Optional[dt.datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def arrival_notice_quality_ready(
    report: Dict[str, Any],
    *,
    threshold: Optional[float] = None,
) -> bool:
    """Apply the conservative quality gate used for predictive notices."""

    journeys = _number(report.get("journeysEvaluated"))
    predictions = _number(report.get("predictions"))
    availability = _number(report.get("predictionAvailabilityPercent"))
    mean_error = _number(report.get("meanAbsoluteErrorMinutes"))
    journey_weighted_error = _number(
        report.get("journeyWeightedMeanAbsoluteErrorMinutes")
    )
    p90_error = _number(report.get("p90AbsoluteErrorMinutes"))
    coverage = _number(report.get("predictionIntervalCoveragePercent"))
    # Newer reports expose journey-weighted and nominal metrics. Keep the
    # fallback for older local reports, but never let a present metric bypass
    # the conservative gate.
    quality_error = journey_weighted_error if journey_weighted_error is not None else mean_error
    journey_coverage = _number(
        report.get("journeyWeightedPredictionIntervalCoveragePercent")
    )
    quality_coverage = journey_coverage if journey_coverage is not None else coverage
    overall_ready = bool(
        report.get("status") == "ready"
        and journeys is not None
        and journeys >= 3
        and predictions is not None
        and predictions >= 12
        and availability is not None
        and availability >= 80.0
        and quality_error is not None
        and quality_error <= 5.0
        and p90_error is not None
        and p90_error <= 10.0
        and quality_coverage is not None
        and quality_coverage >= 60.0
    )
    if not overall_ready or threshold is None:
        return overall_ready

    threshold_value = _number(threshold)
    windows = report.get("arrivalNoticeWindows")
    if threshold_value is None or threshold_value <= 0 or not isinstance(windows, dict):
        return False
    window = windows.get(f"{threshold_value:g}")
    if not isinstance(window, dict):
        return False
    window_predictions = _number(window.get("predictions"))
    window_availability = _number(window.get("predictionAvailabilityPercent"))
    window_mean_error = _number(window.get("meanAbsoluteErrorMinutes"))
    window_journey_error = _number(
        window.get("journeyWeightedMeanAbsoluteErrorMinutes")
    )
    window_p90_error = _number(window.get("p90AbsoluteErrorMinutes"))
    window_coverage = _number(window.get("predictionIntervalCoveragePercent"))
    window_journey_coverage = _number(
        window.get("journeyWeightedPredictionIntervalCoveragePercent")
    )
    window_quality_error = (
        window_journey_error
        if window_journey_error is not None
        else window_mean_error
    )
    window_quality_coverage = (
        window_journey_coverage
        if window_journey_coverage is not None
        else window_coverage
    )
    events = report.get("arrivalNoticeEvents")
    event = events.get(f"{threshold_value:g}") if isinstance(events, dict) else None
    # Event replay is stricter than aggregate accuracy: when present, require
    # enough genuine opportunities and no known unsafe event outcomes.
    if events is not None:
        if not isinstance(event, dict):
            return False
        event_journeys = _number(event.get("journeysWithOpportunity"))
        event_notices = _number(event.get("journeysWithNotice"))
        event_mae = _number(event.get("meanAbsoluteErrorToThresholdMinutes"))
        if (
            event_journeys is None
            or event_journeys < 3
            or event_notices is None
            or event_notices < 3
            or _number(event.get("missedNotices")) != 0
            or _number(event.get("prematureNotices")) != 0
            or _number(event.get("noticesAfterArrival")) != 0
            or event_mae is None
            or event_mae > max(2.0, threshold_value * 0.4)
        ):
            return False
    return bool(
        window_predictions is not None
        and window_predictions >= 6
        and window_availability is not None
        and window_availability >= 80.0
        and window_quality_error is not None
        and window_quality_error <= max(2.0, threshold_value * 0.4)
        and window_p90_error is not None
        and window_p90_error <= max(3.0, threshold_value * 0.6)
        and window_quality_coverage is not None
        and window_quality_coverage >= 60.0
    )


class ArrivalNoticeMonitor:
    """Emit each configured learned-ETA threshold once per tracker run."""

    def __init__(
        self,
        thresholds: Iterable[float],
        *,
        quality_ready: bool,
        allowed_thresholds: Optional[Iterable[float]] = None,
        confirmations: int = 2,
    ):
        normalized = set()
        for raw in thresholds:
            value = _number(raw)
            if value is None or value <= 0 or not value.is_integer():
                raise ValueError("Arrival notice thresholds must be positive whole minutes.")
            normalized.add(int(value))
        if confirmations < 1:
            raise ValueError("Arrival notice confirmations must be positive.")
        self.thresholds = sorted(normalized, reverse=True)
        self.quality_ready = quality_ready
        if allowed_thresholds is None:
            self.allowed_thresholds = set(self.thresholds)
        else:
            self.allowed_thresholds = {
                int(value)
                for value in allowed_thresholds
                if _number(value) is not None and float(value).is_integer()
            } & normalized
        self.confirmations = confirmations
        self._counts = {threshold: 0 for threshold in self.thresholds}
        self._sent: set[int] = set()
        self._last_fix_at: Optional[dt.datetime] = None

    def update(self, outlook: OutlookResult) -> List[str]:
        """Evaluate one canonical outlook; no legacy ETA sample fields."""
        if not self.quality_ready:
            return []
        if not isinstance(outlook, OutlookResult):
            raise TypeError("Arrival notices require OutlookResult")
        history = outlook.provenance.get("history", {}) if isinstance(outlook.provenance, dict) else {}
        if history.get("routeVariantState") == "ambiguous":
            for threshold in self.thresholds:
                self._counts[threshold] = 0
            return []
        if outlook.evidence_status not in {"current", "limited"} or outlook.outlook_kind not in {"point_forecast", "bounds_only"}:
            return []
        gps = outlook.provenance.get("gps", {}) if isinstance(outlook.provenance, dict) else {}
        fix_at = _timestamp(gps.get("fixAt"))
        if fix_at is None or (
            self._last_fix_at is not None and fix_at <= self._last_fix_at
        ):
            return []
        self._last_fix_at = fix_at

        eta = _number(outlook.estimate_minutes)
        high_eta = None
        if outlook.predicted_arrival_high_at is not None and outlook.issued_at is not None:
            high_eta = (outlook.predicted_arrival_high_at - outlook.issued_at).total_seconds() / 60.0
        has_high_eta = high_eta is not None
        matched_runs = _number(history.get("comparableJourneys"))
        if (
            eta is None and outlook.outlook_kind != "bounds_only"
            or (eta is not None and not 0 <= eta <= 180)
            or (eta is None and high_eta is None)
            or (has_high_eta and (high_eta is None or not 0 <= high_eta <= 180))
            or matched_runs is None
            or matched_runs < 2
        ):
            for threshold in self.thresholds:
                self._counts[threshold] = 0
            return []
        conservative_eta = max(value for value in (eta, high_eta) if value is not None)

        notices = []
        for threshold in self.thresholds:
            if threshold not in self.allowed_thresholds:
                continue
            if threshold in self._sent:
                continue
            if conservative_eta <= threshold:
                self._counts[threshold] += 1
            else:
                self._counts[threshold] = 0
            if self._counts[threshold] >= self.confirmations:
                self._sent.add(threshold)
                notices.append(f"arrival_within_{threshold}_minutes")
        return notices

    def snapshot_state(self) -> Dict[str, Any]:
        """Return the bounded hysteresis cursor for v5 run-state persistence."""
        return {
            "sent": sorted(self._sent),
            "counts": {str(key): value for key, value in self._counts.items()},
            "lastFixAt": self._last_fix_at.isoformat(timespec="seconds") if self._last_fix_at else None,
        }

    def restore_state(self, value: Any) -> None:
        """Restore only configured thresholds and a valid monotonic fix cursor."""
        if not isinstance(value, dict):
            return
        sent = value.get("sent", [])
        counts = value.get("counts", {})
        if isinstance(sent, list):
            self._sent = {int(item) for item in sent if isinstance(item, int) and item in self.thresholds}
        if isinstance(counts, dict):
            for threshold in self.thresholds:
                raw = counts.get(str(threshold), 0)
                if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw < self.confirmations:
                    self._counts[threshold] = raw
        fix = _timestamp(value.get("lastFixAt"))
        if fix is not None:
            self._last_fix_at = fix
