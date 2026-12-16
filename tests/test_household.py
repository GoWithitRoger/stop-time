import household_support  # noqa: F401
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import stoptime.household as household_module
from stoptime.errors import StopTimeError
from stoptime.doctor import build_doctor_report
from stoptime.reports import print_doctor_report
from household_support import SYNTHETIC_HOUSEHOLD, use_household, write_household


class HouseholdLoadingTests(unittest.TestCase):
    def test_valid_file_exposes_typed_values(self) -> None:
        with use_household({"timezone": "America/New_York", "publishOrigins": ["https://a.example.org/"]}):
            home = household_module.household()
            self.assertEqual(home.zone.key, "America/New_York")
            self.assertEqual(home.collection_start_time("fromSchool").isoformat(), "15:15:00")
            self.assertEqual(home.agent_label("morning"), "com.example.bus-arrival.morning")
            self.assertEqual(home.publish_origins, ("https://a.example.org",))

    def test_weather_station_defaults_to_one_public_station_and_can_be_changed(self) -> None:
        with use_household():
            self.assertEqual(household_module.household().weather_station, "KDAL")
        with use_household({"weatherStation": "kaus"}):
            self.assertEqual(household_module.household().weather_station, "KAUS")
        for bad in ("", "NOT A STATION", "K", "../KDAL", 7):
            with self.subTest(bad), tempfile.TemporaryDirectory() as directory:
                path = write_household(directory, {"weatherStation": bad})
                with self.assertRaises(StopTimeError):
                    household_module.load_household(path)

    def test_missing_file_names_the_file_and_the_example(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "household.local.json"
            with self.assertRaises(StopTimeError) as caught:
                household_module.load_household(missing)
        self.assertIn(str(missing), str(caught.exception))
        self.assertIn("household.example.json", str(caught.exception))

    def test_invalid_values_are_rejected_not_defaulted(self) -> None:
        bad = {
            "timezone": {"timezone": "Not/AZone"},
            "clock": {"collectionStart": {"toSchool": "6:20", "fromSchool": "15:15"}},
            "origin_with_path": {"publishOrigins": ["https://host.example.org/api"]},
            "http_origin": {"publishOrigins": ["http://host.example.org"]},
            "contact": {"contact": {"name": "Only a name"}},
            "prefix": {"agentLabelPrefix": "bad prefix"},
        }
        for name, overrides in bad.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                path = write_household(directory, overrides)
                with self.assertRaises(StopTimeError):
                    household_module.load_household(path)

    def test_unknown_keys_are_rejected_but_comment_keys_are_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "household.local.json"
            path.write_text(json.dumps({**SYNTHETIC_HOUSEHOLD, "_comment": "ok"}))
            self.assertEqual(household_module.load_household(path).timezone, "America/Chicago")
            path.write_text(json.dumps({**SYNTHETIC_HOUSEHOLD, "extra": 1}))
            with self.assertRaises(StopTimeError):
                household_module.load_household(path)

    def test_committed_example_is_valid(self) -> None:
        example = Path(__file__).resolve().parents[1] / "household.example.json"
        self.assertEqual(household_module.load_household(example).agent_label_prefix, "com.example.bus-arrival")

    def test_doctor_reports_missing_household_as_failing_check(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = root / "absent.json"
            with mock.patch.dict(os.environ, {"STOPTIME_HOUSEHOLD_FILE": str(missing)}):
                report = build_doctor_report(
                    project_dir=root, data_dir=root, launch_agent_dir=root, uid=501)
                output = io.StringIO()
                with redirect_stdout(output):
                    print_doctor_report(report)
        self.assertEqual(report["overallState"], "attention_needed")
        self.assertIn("household_config_not_ready", report["issues"])
        self.assertIn("household.example.json", output.getvalue())


if __name__ == "__main__":
    unittest.main()
