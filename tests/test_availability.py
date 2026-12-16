import household_support  # noqa: F401
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from stoptime.availability import (
    SOURCE_UNAVAILABLE,
    NO_LIVE_GPS_NEAR_SCHEDULE,
    AvailabilityMonitor,
    ServiceFailureMonitor,
)


class AvailabilityMonitorTests(unittest.TestCase):
    tz = ZoneInfo("America/Chicago")

    def at(self, clock: str) -> datetime:
        return datetime.fromisoformat(f"2026-09-02T{clock}-05:00").astimezone(self.tz)

    def test_requires_three_consecutive_missing_observations_then_emits_new(self) -> None:
        monitor = AvailabilityMonitor()
        self.assertEqual(monitor.update(self.at("15:45"), "16:00", False), {"active": None, "new": None})
        self.assertEqual(monitor.update(self.at("15:50"), "16:00", False), {"active": None, "new": None})
        expected = {"active": NO_LIVE_GPS_NEAR_SCHEDULE, "new": NO_LIVE_GPS_NEAR_SCHEDULE}
        self.assertEqual(monitor.update(self.at("15:55"), "16:00", False), expected)
        self.assertEqual(monitor.update(self.at("16:00"), "16:00", False), {"active": NO_LIVE_GPS_NEAR_SCHEDULE, "new": None})

    def test_window_is_inclusive_and_outside_observations_do_not_alert(self) -> None:
        monitor = AvailabilityMonitor()
        for clock in ("15:29", "16:31"):
            result = monitor.update(self.at(clock), "16:00", False)
            self.assertEqual(result, {"active": None, "new": None})

    def test_accepts_twelve_hour_schedule_formats(self) -> None:
        expected = {
            "active": NO_LIVE_GPS_NEAR_SCHEDULE,
            "new": NO_LIVE_GPS_NEAR_SCHEDULE,
        }
        for value in (
            "4:20PM",
            "4:20 PM",
            "4:20:00PM",
            "4:20:00 PM",
            "4:20 p.m.",
        ):
            with self.subTest(value=value):
                monitor = AvailabilityMonitor(required_observations=1)
                self.assertEqual(
                    monitor.update(self.at("16:20"), value, False),
                    expected,
                )

    def test_live_recovery_clears_and_allows_later_reactivation(self) -> None:
        monitor = AvailabilityMonitor()
        for clock in ("15:45", "15:50", "15:55"):
            monitor.update(self.at(clock), "16:00", False)
        self.assertEqual(monitor.update(self.at("16:00"), "16:00", True), {"active": None, "new": None})
        for clock in ("16:01", "16:02"):
            self.assertEqual(monitor.update(self.at(clock), "16:00", False), {"active": None, "new": None})
        self.assertEqual(
            monitor.update(self.at("16:03"), "16:00", False),
            {"active": NO_LIVE_GPS_NEAR_SCHEDULE, "new": NO_LIVE_GPS_NEAR_SCHEDULE},
        )

    def test_invalid_schedule_never_alerts_or_leaks_prior_state(self) -> None:
        monitor = AvailabilityMonitor()
        for clock in ("15:45", "15:50", "15:55"):
            monitor.update(self.at(clock), "16:00", False)
        self.assertEqual(monitor.update(self.at("15:56"), "not-a-clock", False), {"active": None, "new": None})
        self.assertEqual(monitor.update(self.at("15:57"), "16:00", False), {"active": None, "new": None})

    def test_midnight_schedule_uses_nearest_occurrence(self) -> None:
        monitor = AvailabilityMonitor()
        now = datetime.fromisoformat("2026-09-03T00:15:00-05:00").astimezone(self.tz)
        for minutes in (0, 5, 10):
            result = monitor.update(now.replace(minute=minutes), "00:00", False)
        self.assertEqual(result["new"], NO_LIVE_GPS_NEAR_SCHEDULE)


class ServiceFailureMonitorTests(unittest.TestCase):
    def test_alerts_once_per_consecutive_failure_streak(self) -> None:
        monitor = ServiceFailureMonitor()

        self.assertEqual(monitor.update(failed=True), {"active": None, "new": None})
        self.assertEqual(monitor.update(failed=True), {"active": None, "new": None})
        expected = {"active": SOURCE_UNAVAILABLE, "new": SOURCE_UNAVAILABLE}
        self.assertEqual(monitor.update(failed=True), expected)
        self.assertEqual(
            monitor.update(failed=True),
            {"active": SOURCE_UNAVAILABLE, "new": None},
        )
        self.assertEqual(monitor.update(failed=False), {"active": None, "new": None})
        monitor.update(failed=True)
        monitor.update(failed=True)
        self.assertEqual(monitor.update(failed=True), expected)


if __name__ == "__main__":
    unittest.main()
