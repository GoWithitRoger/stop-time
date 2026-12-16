import household_support  # noqa: F401
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from stoptime.school_calendar import (
    calendar_decision,
    calendar_decision_from_file,
    load_calendar_file,
    parse_calendar,
)


class CalendarTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calendar = parse_calendar({
            "timezone": "America/Chicago",
            "dates": {
                "2026-09-08": {"status": "normal", "starts": {"morning": "06:30", "afternoon": "3:15 PM"}},
                "2026-09-09": {"status": "no_service"},
                "2026-09-10": {"status": "early_release"},
            },
        })

    def test_unknown_date_fails_open_and_is_explicit(self) -> None:
        result = calendar_decision(self.calendar, datetime(2026, 9, 11, 5, tzinfo=timezone.utc), "morning")
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["should_run"])
        self.assertFalse(result["known"])

    def test_no_service_and_start_override(self) -> None:
        before = self.calendar.decision(datetime(2026, 9, 8, 11, 20, tzinfo=timezone.utc), "morning")
        self.assertFalse(before.should_run)
        self.assertEqual(before.start, "06:30:00")
        closed = self.calendar.decision(datetime(2026, 9, 9, 12, tzinfo=timezone.utc), "afternoon")
        self.assertFalse(closed.should_run)
        self.assertEqual(closed.status, "no_service")

    def test_early_release_without_override_fails_open(self) -> None:
        result = self.calendar.decision(datetime(2026, 9, 10, 12, tzinfo=timezone.utc), "afternoon")
        self.assertTrue(result.should_run)
        self.assertEqual(result.status, "early_release")

    def test_timezone_conversion_and_aware_requirement(self) -> None:
        result = self.calendar.decision(datetime(2026, 9, 8, 11, 30, tzinfo=timezone.utc), "morning")
        self.assertTrue(result.should_run)  # 06:30 Chicago
        with self.assertRaises(ValueError):
            self.calendar.decision(datetime(2026, 9, 8, 6, 30), "morning")

    def test_validation_bounds(self) -> None:
        with self.assertRaises(ValueError):
            parse_calendar({"timezone": "UTC", "dates": {}})
        with self.assertRaises(ValueError):
            parse_calendar({"dates": {"2026-09-08": {"status": "holiday"}}})
        with self.assertRaises(ValueError):
            parse_calendar({"dates": {"2026-09-08": {"status": "normal", "starts": {"morning": "25:00"}}}})

    def test_owner_only_file_and_cli_helper(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "calendar.json"
            path.write_text(json.dumps({"dates": {"2026-09-09": {"status": "no_service"}}}), encoding="utf-8")
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            result = calendar_decision_from_file(path, datetime(2026, 9, 9, 12, tzinfo=timezone.utc), "morning")
            self.assertFalse(result["should_run"])
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IROTH)
            with self.assertRaises(ValueError):
                load_calendar_file(path)


if __name__ == "__main__":
    unittest.main()
