import household_support  # noqa: F401
import datetime as dt
import unittest

from stoptime.telemetry import parse_server_time, sample_telemetry_state


class ServerTimeParsingTests(unittest.TestCase):
    def test_rejects_nonfinite_and_overflowing_epochs(self) -> None:
        for value in (
            "inf", "-inf", "nan", "1e999",
            float("inf"), float("-inf"), float("nan"),
            1e30, 10 ** 400, 253_402_300_800_000,
        ):
            with self.subTest(value=value):
                self.assertIsNone(parse_server_time(value))

    def test_rejects_iso_times_that_overflow_when_converted_to_utc(self) -> None:
        for value in (
            "0001-01-01T00:00:00+01:00",
            "9999-12-31T23:59:59-01:00",
        ):
            with self.subTest(value=value):
                self.assertIsNone(parse_server_time(value))

    def test_preserves_supported_epoch_and_iso_forms(self) -> None:
        expected = dt.datetime(2023, 11, 14, 22, 13, 20, tzinfo=dt.timezone.utc)
        for value in (
            1_700_000_000, 1_700_000_000.0, "1700000000",
            1_700_000_000_000, "1700000000000",
            "2023-11-14T22:13:20Z", "2023-11-14T17:13:20-05:00",
            "2023-11-14T22:13:20", " 2023-11-14T22:13:20+00:00 ",
        ):
            with self.subTest(value=value):
                self.assertEqual(parse_server_time(value), expected)

    def test_installed_source_fix_tolerance_is_180_seconds(self) -> None:
        now = dt.datetime(2026, 10, 1, 12, tzinfo=dt.timezone.utc)
        state = {
            "phase": "tracking", "lastTelemetryState": "fresh",
            "lastObservedGpsFixAt": (now - dt.timedelta(seconds=180)).isoformat(),
            "lastLiveGpsAt": now.isoformat(), "lastSuccessfulApiAt": now.isoformat(),
        }
        self.assertEqual(sample_telemetry_state({
            "busLatitude": 40.0, "busLongitude": -104.0,
            "gpsLastUpdate": (now - dt.timedelta(seconds=180)).isoformat(),
            "observedAt": now.isoformat(), "gpsAgeSeconds": 180,
        }), "fresh")
        from stoptime.telemetry import collector_telemetry_health
        self.assertEqual(collector_telemetry_health(state, now)["state"], "fresh")
        state["lastObservedGpsFixAt"] = (now - dt.timedelta(seconds=181)).isoformat()
        self.assertEqual(collector_telemetry_health(state, now)["state"], "stale_gps")

    def test_overflowing_provider_timestamp_marks_sample_invalid(self) -> None:
        sample = {
            "busLatitude": 40.0,
            "busLongitude": -104.0,
            "gpsLastUpdate": "2023-11-14T22:13:20Z",
            "observedAt": "2023-11-14T22:13:20Z",
            "gpsAgeSeconds": 0,
        }
        self.assertEqual(sample_telemetry_state(sample), "fresh")
        for field in ("gpsLastUpdate", "observedAt"):
            with self.subTest(field=field):
                self.assertEqual(
                    sample_telemetry_state({**sample, field: "1e999"}),
                    "invalid",
                )


if __name__ == "__main__":
    unittest.main()
