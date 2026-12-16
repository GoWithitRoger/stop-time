import household_support  # noqa: F401
import datetime as dt
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from stoptime.parent import snapshot


class ParentWeatherTests(unittest.TestCase):
    def test_optional_weather_is_read_only_and_does_not_change_trip(self):
        now = dt.datetime(2026, 10, 1, 12, tzinfo=dt.timezone.utc)
        context = {"toSchool": {"condition": "rain", "source": "forecast",
            "issuedAt": "2026-10-01T11:00:00Z", "validFrom": "2026-10-01T12:00:00Z",
            "validUntil": "2026-10-01T13:00:00Z"}, "fromSchool": None}
        helper = Mock(return_value=context)
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict("sys.modules", {"stoptime.weather": types.SimpleNamespace(public_weather=helper)}):
                result = snapshot(Path(directory), now=now)
            self.assertEqual(result["weather"], context)
            self.assertIsNone(result["trips"]["toSchool"]["arrival"])
            self.assertEqual(helper.call_args.kwargs["targets"], {"toSchool": None, "fromSchool": None})

    def test_weather_failure_or_absence_preserves_legacy_snapshot(self):
        now = dt.datetime(2026, 10, 1, 12, tzinfo=dt.timezone.utc)
        for helper in [Mock(return_value={"toSchool": None, "fromSchool": None}), Mock(side_effect=OSError("offline"))]:
            with tempfile.TemporaryDirectory() as directory:
                with patch.dict("sys.modules", {"stoptime.weather": types.SimpleNamespace(public_weather=helper)}):
                    result = snapshot(Path(directory), now=now)
                self.assertNotIn("weather", result)
                self.assertEqual(result["trips"]["toSchool"]["state"], "waiting")


if __name__ == "__main__":
    unittest.main()
