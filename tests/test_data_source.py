import household_support  # noqa: F401
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import stoptime.credentials as credentials
import stoptime.data_source as data_source
from stoptime.errors import StopTimeError


class FakeSource:
    """A minimal source: the shape every adapter has to provide."""

    def __init__(self, email="", password="", *, debug=False):
        self.live = {}

    def sign_in(self):
        pass

    def get_students(self):
        return []

    def get_trips(self, student):
        return []

    def get_live_bus(self, student, trip):
        return self.live


class LiveBusIdentityContractTests(unittest.TestCase):
    def setUp(self):
        self.inner = FakeSource()
        self.source = data_source.IdentityCheckedSource(self.inner)
        self.student = {"student_id": "student-synthetic"}
        self.trip = {"bus": {"bus_id": "assigned-synthetic"}}

    def _fetch(self, live):
        self.inner.live = live
        return self.source.get_live_bus(self.student, self.trip)

    def test_matched_identity_returns_fix_and_private_evidence(self):
        result = self._fetch({"bus_id": "assigned-synthetic", "latitude": 40.8})
        evidence = result["_vehicle_identity"]
        self.assertEqual(result["latitude"], 40.8)
        self.assertEqual(evidence["state"], "matched")
        self.assertTrue(evidence["assigned_id_present"])
        self.assertTrue(evidence["observed_id_present"])
        self.assertEqual(evidence["assigned_vehicle_id"], "assigned-synthetic")
        self.assertEqual(evidence["observed_vehicle_id"], "assigned-synthetic")

    def test_missing_identity_is_not_treated_as_matched(self):
        evidence = self._fetch({"latitude": 40.8})["_vehicle_identity"]
        self.assertEqual(evidence["state"], "missing")
        self.assertTrue(evidence["assigned_id_present"])
        self.assertFalse(evidence["observed_id_present"])
        self.assertIsNone(evidence["observed_vehicle_id"])

    def test_mismatch_preserves_coordinates_and_identity_evidence(self):
        result = self._fetch({"bus_id": "other-synthetic", "latitude": 40.8, "longitude": -104.8})
        evidence = result["_vehicle_identity"]
        self.assertEqual((result["latitude"], result["longitude"]), (40.8, -104.8))
        self.assertEqual(evidence["state"], "mismatch")
        self.assertEqual(evidence["observed_vehicle_id"], "other-synthetic")

    def test_identity_comparison_ignores_case(self):
        result = self._fetch({"bus_id": "ASSIGNED-synthetic", "latitude": 40.8})
        self.assertEqual(result["_vehicle_identity"]["state"], "matched")

    def test_no_fix_still_returns_none(self):
        self.assertIsNone(self._fetch(None))

    def test_source_result_is_not_mutated(self):
        original = {"bus_id": "assigned-synthetic", "latitude": 40.8}
        self._fetch(original)
        self.assertNotIn("_vehicle_identity", original)


class SourceSelectionTests(unittest.TestCase):
    def test_nothing_configured_explains_how_to_choose_a_source(self):
        with patch.dict(os.environ, {}, clear=False), patch.object(
            data_source, "local_config", return_value={}
        ):
            os.environ.pop(data_source.DATA_SOURCE_ENV, None)
            self.assertEqual(data_source.configured_data_source_name(), "")
            with self.assertRaisesRegex(StopTimeError, "No data source is configured"):
                data_source.source_factory("")

    def test_precedence_is_argument_then_environment_then_config(self):
        with patch.dict(os.environ, {data_source.DATA_SOURCE_ENV: "env_mod:Env"}), patch.object(
            data_source, "local_config", return_value={"dataSource": "cfg_mod:Cfg"}
        ):
            self.assertEqual(data_source.configured_data_source_name("arg_mod:Arg"), "arg_mod:Arg")
            self.assertEqual(data_source.configured_data_source_name(), "env_mod:Env")
            os.environ.pop(data_source.DATA_SOURCE_ENV)
            self.assertEqual(data_source.configured_data_source_name(), "cfg_mod:Cfg")

    def test_malformed_names_are_rejected_without_importing(self):
        for name in ("os.path", "../evil:Thing", "mod:Class;rm", "mod:"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(StopTimeError, "module:ClassName"):
                    data_source.source_factory(name)

    def test_adapter_module_next_to_the_project_is_loaded_and_wrapped(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "synthetic_adapter.py").write_text(
                "class Source:\n"
                "    def __init__(self, email, password, *, debug=False):\n"
                "        self.email = email\n"
                "    def sign_in(self): pass\n"
                "    def get_students(self): return [{'student_id': 's1', 'access': 'granted'}]\n"
                "    def get_trips(self, student): return []\n"
                "    def get_live_bus(self, student, trip): return None\n",
                encoding="utf-8",
            )
            with patch("sys.path", [folder] + list(__import__("sys").path)):
                loaded = data_source.load_data_source(
                    "synthetic_adapter:Source", "a@example.test", "pw"
                )
            self.assertIsInstance(loaded, data_source.IdentityCheckedSource)
            self.assertEqual(loaded.get_students()[0]["student_id"], "s1")
            self.assertEqual(loaded.inner.email, "a@example.test")

    def test_missing_module_gives_a_helpful_error(self):
        with self.assertRaisesRegex(StopTimeError, "Could not import data source module"):
            data_source.source_factory("no_such_adapter_module:Source")

    def test_demo_source_needs_no_login_and_unknown_sources_default_to_login(self):
        self.assertFalse(data_source.source_needs_login("demo"))
        self.assertTrue(data_source.source_needs_login(""))


class PollingFloorTests(unittest.TestCase):
    def _run(self, source, interval):
        import stoptime.tracker as tracker
        args = tracker.parse_args(["--data-source", source, "--interval", str(interval), "--list-trips"])
        return tracker._run(args, None)

    def test_real_sources_cannot_be_polled_faster_than_thirty_seconds(self):
        with self.assertRaisesRegex(StopTimeError, "below 30 seconds for a real data source"):
            self._run("some_adapter:Source", 15)

    def test_the_simulated_source_may_go_faster(self):
        with patch("stoptime.tracker.account_context", side_effect=StopTimeError("reached")):
            with self.assertRaisesRegex(StopTimeError, "reached"):
                self._run("demo", 15)


class CredentialFileTests(unittest.TestCase):
    def test_owner_only_password_and_google_key_file_readers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic-secret.txt"
            path.write_text("synthetic-secret\n", encoding="utf-8")
            path.chmod(0o600)
            self.assertEqual(credentials.read_password_file(path), "synthetic-secret")
            self.assertEqual(credentials.read_google_api_key_file(path), "synthetic-secret")
            path.chmod(0o644)
            with self.assertRaises(StopTimeError):
                credentials.read_password_file(path)


if __name__ == "__main__":
    unittest.main()
