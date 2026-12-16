"""Public-station synthetic fixtures only; provider calls are always mocked."""
import io
import household_support  # noqa: F401
import ast
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import stoptime.weather as weather
from stoptime.predeparture_service import emit, write_private
from stoptime.run_state import CollectorRunState

ZONE = ZoneInfo("America/Chicago")
NOW = dt.datetime(2026, 10, 1, 5, 15, tzinfo=ZONE).astimezone(dt.timezone.utc)
# Deliberately synthetic public-source metadata, never an account fixture.
HOURLY = "https://api.weather.gov/gridpoints/ZZZ/1,2/forecast/hourly"
STATION = {"properties": {"stationIdentifier": "KDAL"},
           "geometry": {"coordinates": [-100., 40.]}}
POINTS = {"properties": {"forecastHourly": HOURLY}}


def observation(now=NOW, description="Clear", **properties):
    return {"properties": {"timestamp": weather._iso(now-dt.timedelta(minutes=20)),
                           "textDescription": description,
                           "temperature": {"unitCode": "wmoUnit:degC", "value": 22},
                           "windSpeed": {"unitCode": "wmoUnit:km_h-1", "value": 10},
                           "windGust": {"unitCode": "wmoUnit:km_h-1", "value": None},
                           "precipitationLastHour": {"unitCode": "wmoUnit:mm", "value": 0}, **properties}}


def forecast(now=NOW, description="Chance Light Rain"):
    local = now.astimezone(ZONE)
    start = local.replace(hour=7, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)
    return {"properties": {"generatedAt": weather._iso(now-dt.timedelta(minutes=5)),
                           "periods": [{"startTime": weather._iso(start),
                                        "endTime": weather._iso(start+dt.timedelta(hours=1)),
                                        "shortForecast": description, "temperature": 70,
                                        "temperatureUnit": "F", "windSpeed": "5 to 10 mph",
                                        "probabilityOfPrecipitation": {"value": 40}}]}}


class WeatherTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)
        self.network = patch("stoptime.weather._fetch_json", side_effect=OSError("synthetic unavailable"))
        self.fetch = self.network.start()
        self.addCleanup(self.network.stop)

    def provider(self, now=NOW, *, description="Chance Light Rain", fail_forecast=False):
        def get(url, deadline):
            self.assertGreater(deadline, 0)
            if url == weather.observation_url():
                return observation(now)
            if url == weather.station_url():
                return STATION
            if url == "https://api.weather.gov/points/40.0000,-100.0000":
                return POINTS
            if url == HOURLY:
                if fail_forecast:
                    raise OSError("synthetic unavailable")
                return forecast(now, description)
            self.fail("Unexpected endpoint: " + url)
        self.fetch.side_effect = get

    def cache(self):
        return weather._read_private(self.path/weather.CACHE_NAME)

    def test_refresh_discovers_station_once_uses_cache_and_archive_is_immutable(self):
        self.provider()
        self.assertGreater(weather.emit_weather(self.path, now=NOW), 0)
        first = (self.path/weather.HISTORY_NAME).read_bytes()
        self.assertEqual(self.fetch.call_count, 4)
        self.assertEqual(self.cache()["metadata"]["hourlyUrl"], HOURLY)
        self.assertEqual((self.path/weather.CACHE_NAME).stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.path/weather.HISTORY_NAME).stat().st_mode & 0o777, 0o600)
        for minutes in (1, 5, 20, 29):
            self.assertEqual(weather.emit_weather(self.path, now=NOW+dt.timedelta(minutes=minutes)), 0)
        self.assertEqual(self.fetch.call_count, 4)
        # Same issuance/observation fetched again produces no mutable reissue.
        self.assertEqual(weather.emit_weather(self.path, now=NOW+dt.timedelta(minutes=30)), 0)
        self.assertEqual(self.fetch.call_count, 6)
        self.assertEqual((self.path/weather.HISTORY_NAME).read_bytes(), first)
        rows = [json.loads(line) for line in first.splitlines()]
        self.assertEqual({row["direction"] for row in rows}, {"toSchool"})
        self.assertEqual({row["serviceDate"] for row in rows}, {"2026-10-01"})
        self.assertEqual(len(rows), len({row["id"] for row in rows}))
        self.assertEqual({row["weather"]["source"] for row in rows}, {"observed", "forecast"})

    def test_configured_station_is_the_only_station_queried_and_verified(self):
        from household_support import use_household
        asked = []

        def get(url, deadline):
            asked.append(url)
            if url == "https://api.weather.gov/stations/KAUS/observations/latest":
                return observation()
            if url == "https://api.weather.gov/stations/KAUS":
                return {"properties": {"stationIdentifier": "KAUS"}, "geometry": STATION["geometry"]}
            if url == "https://api.weather.gov/points/40.0000,-100.0000":
                return POINTS
            if url == HOURLY:
                return forecast()
            self.fail("Unexpected endpoint: " + url)
        self.fetch.side_effect = get
        with use_household({"weatherStation": "KAUS"}):
            self.assertGreater(weather.emit_weather(self.path, now=NOW), 0)
            self.assertTrue(weather._allowed_url("https://api.weather.gov/stations/KAUS"))
            self.assertFalse(weather._allowed_url("https://api.weather.gov/stations/KDAL"))
        self.assertTrue(all("KDAL" not in url for url in asked))
        self.assertEqual(self.cache()["metadata"]["station"], "KAUS")
        rows = [json.loads(line) for line in (self.path/weather.HISTORY_NAME).read_text().splitlines()]
        self.assertEqual({row["station"] for row in rows}, {"KAUS"})

    def test_changing_the_station_discards_the_cached_forecast_grid(self):
        from household_support import use_household
        self.provider()
        weather.emit_weather(self.path, now=NOW)
        self.assertEqual(self.cache()["metadata"]["station"], "KDAL")
        self.fetch.reset_mock()
        self.fetch.side_effect = lambda url, deadline: (_ for _ in ()).throw(OSError("synthetic unavailable"))
        with use_household({"weatherStation": "KAUS"}):
            weather.emit_weather(self.path, now=NOW + dt.timedelta(minutes=31))
        asked = [call.args[0] for call in self.fetch.call_args_list]
        self.assertIn("https://api.weather.gov/stations/KAUS", asked)
        self.assertNotIn(HOURLY, asked)

    def test_projection_selects_future_pickup_forecast_and_whitelists_fields(self):
        self.provider()
        weather.emit_weather(self.path, now=NOW)
        self.fetch.reset_mock()
        before = {path.name: path.read_bytes() for path in self.path.iterdir() if path.is_file()}
        pickup = NOW.replace(hour=12, minute=35)  # 07:35 Chicago, UTC.
        result = weather.public_weather(self.path, now=NOW, targets={"toSchool": pickup})
        self.assertEqual(result["toSchool"]["condition"], "rain")
        self.assertEqual(result["toSchool"]["source"], "forecast")
        self.assertEqual(set(result["toSchool"]), set(weather.PUBLIC_FIELDS))
        self.assertIsNone(result["fromSchool"])
        self.assertNotIn("KDAL", json.dumps(result))
        self.assertNotIn("weather.gov", json.dumps(result))
        self.fetch.assert_not_called()
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.path.iterdir() if path.is_file()})

    def test_current_observation_is_never_substituted_for_future_or_uncovered_clock(self):
        self.provider()
        weather.emit_weather(self.path, now=NOW)
        current = weather.public_weather(self.path, now=NOW, targets={"toSchool": NOW})
        self.assertEqual(current["toSchool"]["source"], "observed")
        self.assertEqual(current["toSchool"]["condition"], "clear")
        missing = weather.public_weather(self.path, now=NOW, targets={"toSchool": NOW+dt.timedelta(minutes=5)})
        self.assertIsNone(missing["toSchool"])
        stale = weather.public_weather(self.path, now=NOW+dt.timedelta(hours=13),
                                       targets={"fromSchool": NOW+dt.timedelta(hours=11, minutes=5)})
        self.assertIsNone(stale["fromSchool"])

    def test_context_stop_clock_and_timetable_fallback_are_local_only(self):
        write_private(self.path/"morning-prediction-context.json", {
            "direction": "toSchool", "verifiedAt": weather._iso(NOW),
            "sample": {"targetStopTime": "07:50", "targetLatitude": 41.123,
                       "targetLongitude": -101.234, "route_label": "synthetic-private"}})
        self.assertEqual(weather._scheduled_target(self.path, "toSchool", NOW).astimezone(ZONE).time(), dt.time(7, 50))
        self.assertEqual(weather._scheduled_target(self.path, "fromSchool", NOW).astimezone(ZONE).time(), dt.time(16, 20))
        self.provider()
        weather.emit_weather(self.path, now=NOW)
        urls = [call.args[0] for call in self.fetch.call_args_list]
        self.assertTrue(all("41.123" not in url and "101.234" not in url and "synthetic-private" not in url for url in urls))
        self.assertEqual(urls[2], "https://api.weather.gov/points/40.0000,-100.0000")

    def test_no_off_window_weekend_no_service_or_arrived_acquisition(self):
        for when in (NOW.replace(hour=6), NOW+dt.timedelta(days=2), NOW.replace(hour=17)):
            with self.subTest(when=when):
                self.assertEqual(weather.emit_weather(self.path, now=when), 0)
        write_private(self.path/"service-calendar.json", {"dates": {"2026-10-01": {"status": "no_service"}}})
        self.assertEqual(weather.emit_weather(self.path, now=NOW), 0)
        (self.path/"service-calendar.json").unlink()
        run = CollectorRunState(self.path/"morning-state.json", now=lambda: weather._iso(NOW))
        run.start(service_date="2026-10-01", direction="toSchool", assignment_target_hash="synthetic")
        run.record_arrival_confirmation()
        self.assertEqual(weather.emit_weather(self.path, now=NOW), 0)
        self.fetch.assert_not_called()

    def test_active_heartbeat_uses_installed_300_second_tolerance(self):
        from stoptime.run_state import CollectorRunState
        path = self.path / "morning-state.json"
        run = CollectorRunState(path, now=lambda: weather._iso(NOW),
            service_date=NOW.astimezone(ZONE).date().isoformat(), direction="toSchool",
            assignment_target_hash="synthetic-assignment")
        run.start(journey_id="synthetic-weather-run")
        run._state["phase"] = "tracking"
        run._state["lastSuccessfulApiAt"] = weather._iso(NOW)
        run._write()
        target = NOW + dt.timedelta(hours=4)
        self.assertTrue(weather._eligible(self.path, "toSchool", NOW + dt.timedelta(seconds=300), target))
        self.assertFalse(weather._eligible(self.path, "toSchool", NOW + dt.timedelta(seconds=301), target))



    def test_failures_backoff_and_partial_observation_never_abort_eta_or_reminders(self):
        self.assertEqual(weather.emit_weather(self.path, now=NOW), 0)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(weather.emit_weather(self.path, now=NOW+dt.timedelta(minutes=1)), 0)
        self.assertEqual(self.fetch.call_count, 2)
        weather.emit_weather(self.path, now=NOW+dt.timedelta(minutes=30))
        self.assertEqual(self.cache()["failureCount"], 2)
        self.assertEqual(self.cache()["nextAttemptAt"], weather._iso(NOW+dt.timedelta(minutes=90)))
        weather.emit_weather(self.path, now=NOW+dt.timedelta(minutes=60))
        self.assertEqual(self.fetch.call_count, 4)
        sequence = []
        with patch("stoptime.reminders.emit_reminders", side_effect=lambda *a, **k: sequence.append("reminder")), \
             patch("stoptime.weather.emit_weather", side_effect=lambda *a, **k: (sequence.append("weather"), (_ for _ in ()).throw(RuntimeError("synthetic failure")))):
            self.assertEqual(emit(self.path, now=NOW), 0)
        self.assertEqual(sequence, ["reminder", "weather"])

    def test_partial_forecast_failure_preserves_observed_context_and_manual_log(self):
        report = self.path/"user_report.jsonl"
        report.write_text('{"reportedWeather":"rain"}\n')
        self.provider(fail_forecast=True)
        self.assertGreater(weather.emit_weather(self.path, now=NOW), 0)
        self.assertEqual(weather.public_weather(self.path, now=NOW, targets={"toSchool": NOW})["toSchool"]["source"], "observed")
        self.assertIsNone(weather.public_weather(self.path, now=NOW)["toSchool"])
        self.assertEqual(report.read_text(), '{"reportedWeather":"rain"}\n')
        self.assertEqual(self.cache()["failureCount"], 1)

    def test_classification_missing_unknown_nulls_and_numeric_units(self):
        for text, condition in (("Clear", "clear"), ("Partly Cloudy", "cloudy"),
                                ("Light Rain", "rain"), ("Snow Showers", "snow"),
                                ("Chance Showers And Thunderstorms", "thunderstorms"),
                                ("Freezing Fog", "fog"), ("Breezy", "wind")):
            with self.subTest(text=text):
                self.assertEqual(weather._condition(text), condition)
        self.assertIsNone(weather._condition(None))
        self.assertIsNone(weather._normalize_observation(observation(description=None), NOW))
        self.assertIsNone(weather._normalize_observation(observation(timestamp=None), NOW))
        self.assertIsNone(weather._normalize_observation(observation(timestamp=weather._iso(NOW-dt.timedelta(hours=2))), NOW))
        self.assertEqual(weather._condition("Clear", wind=12), "wind")
        self.assertAlmostEqual(weather._wind_mps({"value": 36, "unitCode": "wmoUnit:km_h-1"}), 10)
        self.assertIsNone(weather._wind_mps({"value": None, "unitCode": "wmoUnit:km_h-1"}))
        self.assertEqual(weather._temperature_c({"value": 68, "unitCode": "wmoUnit:degF"}), 20)
        self.assertEqual(weather._precipitation_mm({"value": .001, "unitCode": "wmoUnit:m"}), 1)
        normalized = weather._normalize_forecast(forecast(), NOW)[0]
        self.assertAlmostEqual(normalized["temperatureC"], 21.1111111111)
        self.assertEqual(normalized["precipitationProbabilityPercent"], 40)

    def test_untrusted_endpoint_and_bad_station_metadata_fail_closed(self):
        for url in ("http://api.weather.gov/stations/KDAL", "https://api.weather.gov.evil.example/stations/KDAL",
                    "https://api.weather.gov:443/stations/KDAL", "https://api.weather.gov/stations/OTHER",
                    "https://api.weather.gov/stations/KDAL?private=value", "https://user@api.weather.gov/stations/KDAL"):
            self.assertFalse(weather._allowed_url(url))
        self.assertTrue(weather._allowed_url(weather.station_url()))
        self.assertTrue(weather._allowed_url(HOURLY, hourly=True))
        self.fetch.side_effect = [observation(), {"properties": {"stationIdentifier": "OTHER"}, "geometry": STATION["geometry"]}]
        weather.emit_weather(self.path, now=NOW)
        self.assertNotIn("metadata", self.cache())
        self.assertEqual(self.fetch.call_count, 2)
        with self.assertRaises(ValueError):
            weather._NoRedirect().redirect_request(None, None, 302, "redirect", {}, "https://example.com")

    def test_private_cache_permissions_symlink_and_stale_output_fail_closed(self):
        outside = self.path/"outside.json"
        outside.write_text('{"forecast":[]}')
        os.chmod(outside, 0o600)
        (self.path/weather.CACHE_NAME).symlink_to(outside)
        self.assertEqual(weather.emit_weather(self.path, now=NOW), 0)
        self.assertEqual(outside.read_text(), '{"forecast":[]}')
        (self.path/weather.CACHE_NAME).unlink()
        write_private(self.path/weather.CACHE_NAME, {"forecast": []})
        os.chmod(self.path/weather.CACHE_NAME, 0o644)
        self.assertEqual(weather.public_weather(self.path, now=NOW), {"toSchool": None, "fromSchool": None})
        self.fetch.assert_not_called()

    def test_https_requests_have_descriptive_agent_timeouts_and_size_bound(self):
        # Exercise the transport separately without the outer provider mock.
        with patch("urllib.request.build_opener") as factory:
            opener = factory.return_value
            response = MagicMock()
            response.geturl.return_value = weather.observation_url()
            response.read.return_value = b'{"properties": {}}'
            opener.open.return_value.__enter__.return_value = response
            self.network.stop()
            try:
                value = weather._fetch_json(weather.observation_url(), weather.time.monotonic()+5)
                self.assertEqual(value, {"properties": {}})
                request = opener.open.call_args.args[0]
                self.assertIn("StopTimeWeather", request.get_header("User-agent"))
                self.assertLessEqual(opener.open.call_args.kwargs["timeout"], 3.0)
                response.read.assert_called_once_with(weather.MAX_BYTES+1)
                with self.assertRaises(ValueError):
                    weather._fetch_json("https://example.com/anything", weather.time.monotonic()+5)
            finally:
                self.network.start()

    def test_forecast_freshness_12h_and_target_horizon_24h_bounds(self):
        for age, allowed in ((11, True), (12, False)):
            record = {"condition": "rain", "source": "forecast",
                      "issuedAt": weather._iso(NOW-dt.timedelta(hours=age)),
                      "validFrom": weather._iso(NOW+dt.timedelta(minutes=5)),
                      "validUntil": weather._iso(NOW+dt.timedelta(hours=1))}
            self.assertEqual(weather._public_record(record, NOW, NOW+dt.timedelta(minutes=10)) is not None, allowed)
        distant = {"condition": "rain", "source": "forecast", "issuedAt": weather._iso(NOW),
                   "validFrom": weather._iso(NOW+dt.timedelta(hours=25)),
                   "validUntil": weather._iso(NOW+dt.timedelta(hours=26))}
        self.assertIsNone(weather._public_record(distant, NOW, NOW+dt.timedelta(hours=25, minutes=5)))
        expired = {**distant, "validFrom": weather._iso(NOW-dt.timedelta(hours=2)),
                   "validUntil": weather._iso(NOW-dt.timedelta(hours=1))}
        self.assertIsNone(weather._public_record(expired, NOW, NOW-dt.timedelta(hours=1, minutes=30)))

    def test_partial_retry_reuses_completed_pieces_then_returns_to_normal_cadence(self):
        self.provider(fail_forecast=True)
        weather.emit_weather(self.path, now=NOW)
        self.assertEqual(self.cache()["nextAttemptAt"], weather._iso(NOW+dt.timedelta(seconds=60)))
        self.assertEqual(self.cache()["lastErrors"], {"forecast": "network"})
        observation_before = self.cache()["observation"]
        self.fetch.reset_mock()
        self.provider(now=NOW+dt.timedelta(seconds=60))
        self.assertGreater(weather.emit_weather(self.path, now=NOW+dt.timedelta(seconds=60)), 0)
        self.assertEqual([call.args[0] for call in self.fetch.call_args_list], [HOURLY])
        self.assertEqual(self.cache()["observation"], observation_before)
        self.assertEqual(self.cache()["lastErrors"], {})
        self.assertEqual(self.cache()["failureCount"], 0)
        self.assertEqual(self.cache()["nextAttemptAt"], weather._iso(NOW+dt.timedelta(minutes=31)))
        self.fetch.reset_mock()
        weather.emit_weather(self.path, now=NOW+dt.timedelta(minutes=2))
        self.fetch.assert_not_called()

    def test_legacy_partial_cache_recovers_promptly_and_persistent_failure_backs_off(self):
        self.provider(fail_forecast=True)
        weather.emit_weather(self.path, now=NOW)
        cache = self.cache()
        cache.pop("observationFetchedAt")
        cache["nextAttemptAt"] = weather._iso(NOW+dt.timedelta(minutes=30))
        weather._write_private(self.path/weather.CACHE_NAME, cache)
        self.fetch.reset_mock()
        weather.emit_weather(self.path, now=NOW+dt.timedelta(seconds=60))
        self.assertEqual([call.args[0] for call in self.fetch.call_args_list], [HOURLY])
        self.assertEqual(self.cache()["failureCount"], 2)
        self.assertEqual(self.cache()["nextAttemptAt"], weather._iso(NOW+dt.timedelta(minutes=61)))
        self.fetch.reset_mock()
        weather.emit_weather(self.path, now=NOW+dt.timedelta(minutes=2))
        self.fetch.assert_not_called()

    def test_failure_categories_and_cold_budget_are_sanitized(self):
        import urllib.error
        self.assertEqual(weather._failure_category(TimeoutError("private raw detail")), "timeout")
        with urllib.error.HTTPError(HOURLY, 503, "private raw detail", {}, io.BytesIO()) as err:
            self.assertEqual(weather._failure_category(err), "http")
        self.assertEqual(weather._failure_category(ValueError("private raw detail")), "normalization")
        self.assertEqual(weather._failure_category(urllib.error.URLError(TimeoutError())), "timeout")
        budgets = []
        def capture(url, deadline):
            budgets.append(deadline - weather.time.monotonic())
            raise TimeoutError("private raw detail")
        self.fetch.side_effect = capture
        weather.emit_weather(self.path, now=NOW)
        self.assertGreater(budgets[0], 10)
        self.assertLessEqual(budgets[0], weather.COLD_FETCH_SECONDS)
        self.assertEqual(self.cache()["lastErrors"], {"observation": "timeout", "forecast": "timeout"})
        self.assertNotIn("private raw detail", json.dumps(self.cache()))

    def test_response_generated_inflight_uses_receipt_clock_without_rewriting_issue(self):
        generated = weather._iso(NOW+dt.timedelta(seconds=1))
        with patch("stoptime.weather.time.monotonic", return_value=100.) as monotonic:
            self.provider()
            provider = self.fetch.side_effect
            def inflight(url, deadline):
                payload = provider(url, deadline)
                if url == HOURLY:
                    payload["properties"]["generatedAt"] = generated
                    monotonic.return_value = 102.
                return payload
            self.fetch.side_effect = inflight
            self.assertGreater(weather.emit_weather(self.path, now=NOW), 0)
            cache = self.cache()
            self.assertEqual(cache["forecast"][0]["issuedAt"], generated)
            self.assertEqual(cache["forecastFetchedAt"], weather._iso(NOW+dt.timedelta(seconds=2)))
            self.assertEqual(cache["lastErrors"], {})
            self.assertEqual(cache["failureCount"], 0)
            result = weather.public_weather(self.path, now=NOW+dt.timedelta(seconds=2))
            self.assertEqual(result["toSchool"]["source"], "forecast")
            history = [json.loads(line) for line in (self.path/weather.HISTORY_NAME).read_text().splitlines()]
            for row in history:
                self.assertGreaterEqual(weather._stamp(row["capturedAt"]), weather._stamp(row["weather"]["issuedAt"]))
        genuinely_future = forecast()
        genuinely_future["properties"]["generatedAt"] = weather._iso(NOW+dt.timedelta(minutes=5))
        with self.assertRaises(ValueError):
            weather._normalize_forecast(genuinely_future, NOW+dt.timedelta(seconds=2))

    def test_python_39_syntax_is_supported(self):
        ast.parse(Path(weather.__file__).read_text(), feature_version=(3, 9))


if __name__ == "__main__":
    unittest.main()
