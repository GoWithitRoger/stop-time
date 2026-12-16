import household_support  # noqa: F401
import unittest
import datetime as dt
from dataclasses import replace
from typing import Optional

from stoptime.forecasting import OutlookResult
from stoptime.notices import ArrivalNoticeMonitor, arrival_notice_quality_ready


def sample(
    minute: int,
    eta: float,
    *,
    high_eta: Optional[float] = None,
    matched_runs: int = 5,
    telemetry: str = "fresh",
) -> OutlookResult:
    issued = dt.datetime(2026, 9, 3, 12, minute, tzinfo=dt.timezone.utc)
    provenance = {
        "gps": {"fixAt": issued.isoformat(), "state": telemetry},
        "history": {"comparableJourneys": matched_runs},
    }
    return OutlookResult(
        outlook_kind="point_forecast", estimate_minutes=eta,
        predicted_arrival_high_at=(issued + dt.timedelta(minutes=high_eta) if high_eta is not None else None),
        issued_at=issued, evidence_at=issued,
        evidence_status="current" if telemetry == "fresh" else "degraded",
        method="historical_route", provenance=provenance,
    )


class ArrivalNoticeMonitorTests(unittest.TestCase):
    def test_requires_two_consecutive_fresh_fixes_below_threshold(self) -> None:
        monitor = ArrivalNoticeMonitor([10], quality_ready=True)

        self.assertEqual(monitor.update(sample(0, 9.8)), [])
        self.assertEqual(monitor.update(sample(1, 9.4)), ["arrival_within_10_minutes"])

    def test_emits_each_threshold_only_once(self) -> None:
        monitor = ArrivalNoticeMonitor([10, 5], quality_ready=True)

        monitor.update(sample(0, 9.8))
        self.assertEqual(monitor.update(sample(1, 9.0)), ["arrival_within_10_minutes"])
        self.assertEqual(monitor.update(sample(2, 8.5)), [])
        self.assertEqual(monitor.update(sample(3, 4.9)), [])
        self.assertEqual(monitor.update(sample(4, 4.5)), ["arrival_within_5_minutes"])
        self.assertEqual(monitor.update(sample(5, 4.0)), [])

    def test_hysteresis_cursor_round_trips_through_canonical_state(self) -> None:
        source = ArrivalNoticeMonitor([10], quality_ready=True)
        source.update(sample(0, 9.8))
        saved = source.snapshot_state()
        restored = ArrivalNoticeMonitor([10], quality_ready=True)
        restored.restore_state(saved)

        self.assertEqual(restored.update(sample(1, 9.4)), ["arrival_within_10_minutes"])

    def test_prediction_upper_bound_must_also_cross_threshold(self) -> None:
        monitor = ArrivalNoticeMonitor([5], quality_ready=True)

        self.assertEqual(monitor.update(sample(0, 4.0, high_eta=8.0)), [])
        self.assertEqual(monitor.update(sample(1, 3.5, high_eta=6.0)), [])
        self.assertEqual(monitor.update(sample(2, 3.0, high_eta=4.8)), [])
        self.assertEqual(
            monitor.update(sample(3, 2.8, high_eta=4.5)),
            ["arrival_within_5_minutes"],
        )

    def test_invalid_upper_bound_breaks_notice_confirmation(self) -> None:
        monitor = ArrivalNoticeMonitor([10], quality_ready=True)

        self.assertEqual(monitor.update(sample(0, 8.0, high_eta=9.0)), [])
        invalid = sample(1, 7.0, telemetry="stale")
        self.assertEqual(monitor.update(invalid), [])
        self.assertEqual(monitor.update(sample(2, 6.0, high_eta=12.0)), [])
        self.assertEqual(monitor.update(sample(3, 5.0, high_eta=6.0)), [])
        self.assertEqual(monitor.update(sample(4, 4.0, high_eta=5.0)), ["arrival_within_10_minutes"])

    def test_withholds_notice_until_two_matching_completed_runs_exist(self) -> None:
        monitor = ArrivalNoticeMonitor([10], quality_ready=True)

        self.assertEqual(monitor.update(sample(0, 8.0, matched_runs=1)), [])
        self.assertEqual(monitor.update(sample(1, 7.0, matched_runs=1)), [])
        self.assertEqual(monitor.update(sample(2, 6.0, matched_runs=2)), [])
        self.assertEqual(monitor.update(sample(3, 5.0, matched_runs=2)), ["arrival_within_10_minutes"])

    def test_rejects_stale_duplicate_and_out_of_order_fixes(self) -> None:
        monitor = ArrivalNoticeMonitor([10], quality_ready=True)

        self.assertEqual(monitor.update(sample(1, 8.0, telemetry="stale")), [])
        self.assertEqual(monitor.update(sample(2, 8.0)), [])
        self.assertEqual(monitor.update(sample(2, 7.5)), [])
        self.assertEqual(monitor.update(sample(1, 7.0)), [])
        self.assertEqual(monitor.update(sample(3, 6.5)), ["arrival_within_10_minutes"])

    def test_invalid_eta_does_not_advance_confirmation(self) -> None:
        monitor = ArrivalNoticeMonitor([10], quality_ready=True)

        bad = OutlookResult(
            outlook_kind="point_forecast", estimate_minutes="not-a-number",
            issued_at=dt.datetime(2026, 9, 3, 12, tzinfo=dt.timezone.utc),
            evidence_at=dt.datetime(2026, 9, 3, 12, tzinfo=dt.timezone.utc), evidence_status="current",
            method="historical_route", provenance={"gps": {"fixAt": "2026-09-03T12:00:00+00:00"}, "history": {"comparableJourneys": 5}},
        )
        self.assertEqual(monitor.update(bad), [])
        self.assertEqual(monitor.update(sample(1, 8.0)), [])
        self.assertEqual(monitor.update(sample(2, 7.0)), ["arrival_within_10_minutes"])

    def test_thresholds_must_be_positive_finite_whole_minutes(self) -> None:
        for invalid in (0, -1, float("inf"), 2.5):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    ArrivalNoticeMonitor([invalid], quality_ready=True)

    def test_withholds_arrival_notice_when_backtest_quality_is_not_ready(self) -> None:
        monitor = ArrivalNoticeMonitor([10], quality_ready=False)

        self.assertEqual(monitor.update(sample(0, 8.0)), [])
        self.assertEqual(monitor.update(sample(1, 7.0)), [])

    def test_unresolved_route_variant_breaks_notice_confirmation(self) -> None:
        monitor = ArrivalNoticeMonitor([10], quality_ready=True)

        self.assertEqual(monitor.update(sample(0, 8.0)), [])
        ambiguous = replace(
            sample(1, 7.0),
            provenance={"gps": {"fixAt": "2026-09-03T12:01:00+00:00"}, "history": {"comparableJourneys": 5, "routeVariantState": "ambiguous"}},
        )
        self.assertEqual(monitor.update(ambiguous), [])
        self.assertEqual(monitor.update(sample(2, 6.0)), [])
        self.assertEqual(
            monitor.update(sample(3, 5.0)),
            ["arrival_within_10_minutes"],
        )

    def test_only_quality_approved_thresholds_can_fire(self) -> None:
        monitor = ArrivalNoticeMonitor(
            [10, 5],
            quality_ready=True,
            allowed_thresholds=[10],
        )

        monitor.update(sample(0, 4.0))
        self.assertEqual(
            monitor.update(sample(1, 3.0)),
            ["arrival_within_10_minutes"],
        )
        self.assertEqual(monitor.update(sample(2, 2.0)), [])

    def test_quality_gate_requires_error_and_interval_coverage_bounds(self) -> None:
        ready = {
            "status": "ready",
            "journeysEvaluated": 3,
            "predictions": 30,
            "predictionAvailabilityPercent": 90.0,
            "meanAbsoluteErrorMinutes": 3.0,
            "p90AbsoluteErrorMinutes": 7.0,
            "predictionIntervalCoveragePercent": 75.0,
            "arrivalNoticeWindows": {
                "5": {
                    "predictions": 8,
                    "predictionAvailabilityPercent": 87.5,
                    "meanAbsoluteErrorMinutes": 1.5,
                    "p90AbsoluteErrorMinutes": 2.5,
                    "predictionIntervalCoveragePercent": 75.0,
                }
            },
        }
        self.assertTrue(arrival_notice_quality_ready(ready))
        self.assertTrue(arrival_notice_quality_ready(ready, threshold=5))

        measured_bad = dict(ready)
        measured_bad["predictionIntervalCoveragePercent"] = 10.0
        measured_bad["nominalPredictionIntervalCoveragePercent"] = 60.0
        self.assertFalse(arrival_notice_quality_ready(measured_bad))

        unsafe_events = dict(ready)
        unsafe_events["arrivalNoticeEvents"] = {
            "5": {
                "journeysWithOpportunity": 3,
                "journeysWithNotice": 2,
                "missedNotices": 1,
                "prematureNotices": 0,
                "noticesAfterArrival": 0,
                "meanAbsoluteErrorToThresholdMinutes": 1.0,
            }
        }
        self.assertFalse(arrival_notice_quality_ready(unsafe_events, threshold=5))

        for key, value in (
            ("journeysEvaluated", 2),
            ("predictions", 11),
            ("predictionAvailabilityPercent", 79.9),
            ("meanAbsoluteErrorMinutes", 5.1),
            ("p90AbsoluteErrorMinutes", 10.1),
            ("predictionIntervalCoveragePercent", 59.9),
        ):
            with self.subTest(key=key):
                failing = dict(ready)
                failing[key] = value
                self.assertFalse(arrival_notice_quality_ready(failing))

        failing_window = dict(ready)
        failing_window["arrivalNoticeWindows"] = {
            "5": {
                **ready["arrivalNoticeWindows"]["5"],
                "p90AbsoluteErrorMinutes": 3.1,
            }
        }
        self.assertFalse(
            arrival_notice_quality_ready(failing_window, threshold=5)
        )


if __name__ == "__main__":
    unittest.main()
