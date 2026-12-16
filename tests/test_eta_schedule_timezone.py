import household_support  # noqa: F401
import datetime as dt
import os
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from stoptime.eta_policy import schedule_evaluation


class ScheduleEvaluationTimezoneTests(unittest.TestCase):
    def _evaluate(self, service_date: str, issued_at: dt.datetime):
        return schedule_evaluation(
            service_date=service_date,
            target_stop_time="15:30",
            issued_at=issued_at,
            reason="synthetic_schedule_fallback",
            service_timezone=ZoneInfo("America/Chicago"),
        )

    def test_winter_and_summer_targets_use_the_service_zone_offset(self) -> None:
        winter = self._evaluate(
            "2027-01-15", dt.datetime(2027, 1, 15, 20, 30, tzinfo=dt.timezone.utc)
        )
        summer = self._evaluate(
            "2027-07-15", dt.datetime(2027, 7, 15, 20, 0, tzinfo=dt.timezone.utc)
        )

        self.assertEqual(
            winter.arrival_at, dt.datetime(2027, 1, 15, 21, 30, tzinfo=dt.timezone.utc)
        )
        self.assertEqual(
            summer.arrival_at, dt.datetime(2027, 7, 15, 20, 30, tzinfo=dt.timezone.utc)
        )
        self.assertEqual(winter.status, "declared_schedule")
        self.assertEqual(summer.status, "declared_schedule")

    def test_result_does_not_depend_on_the_machine_timezone(self) -> None:
        if not hasattr(time, "tzset"):
            self.skipTest("time.tzset is unavailable")

        original_tz = os.environ.get("TZ")
        try:
            results = []
            for machine_zone in ("UTC", "Pacific/Honolulu"):
                with patch.dict(os.environ, {"TZ": machine_zone}):
                    time.tzset()
                    result = self._evaluate(
                        "2027-01-15",
                        dt.datetime(2027, 1, 15, 20, 30, tzinfo=dt.timezone.utc),
                    )
                    results.append(result.arrival_at)
        finally:
            if original_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original_tz
            time.tzset()

        expected = dt.datetime(2027, 1, 15, 21, 30, tzinfo=dt.timezone.utc)
        self.assertEqual(results, [expected, expected])


if __name__ == "__main__":
    unittest.main()
