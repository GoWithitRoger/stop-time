"""CLI wiring for explicit owner-only credential files."""

import household_support  # noqa: F401
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import stoptime.tracker as tracker
from stoptime.errors import StopTimeError


class CredentialFileCliTests(unittest.TestCase):
    def test_tracker_parser_accepts_both_explicit_file_options(self):
        args = tracker.parse_args([
            "--email", "parent@example.test", "--password-file", "/tmp/synthetic-password",
            "--traffic-eta", "--google-api-key-file", "/tmp/synthetic-google-key",
        ])
        self.assertEqual(args.password_file, Path("/tmp/synthetic-password"))
        self.assertEqual(args.google_api_key_file, Path("/tmp/synthetic-google-key"))

    def test_main_uses_password_file_without_keychain_or_prompt_and_does_not_print_it(self):
        secret = "synthetic-password-value"
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(tracker, "read_password_file", return_value=secret) as reader, \
             patch.object(tracker, "keychain_get_password") as keychain, \
             patch.object(tracker.getpass, "getpass") as prompt, \
             patch.object(tracker, "account_context", return_value=(MagicMock(), {}, [{}])) as context, \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = tracker.main([
                "--preflight", "--email", "parent@example.test", "--student", "Synthetic",
                "--password-file", "/tmp/synthetic-password", "--json",
            ])
        self.assertEqual(result, 0)
        reader.assert_called_once_with(Path("/tmp/synthetic-password"))
        keychain.assert_not_called()
        prompt.assert_not_called()
        self.assertEqual(context.call_args.args[:3], ("parent@example.test", secret, "Synthetic"))
        self.assertNotIn(secret, stdout.getvalue() + stderr.getvalue())

    def test_invalid_password_file_stops_before_keychain_or_authentication(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(tracker, "read_password_file", side_effect=StopTimeError("unsafe password file")), \
             patch.object(tracker, "keychain_get_password") as keychain, \
             patch.object(tracker, "account_context") as context, \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaisesRegex(StopTimeError, "unsafe password file"):
                tracker.main([
                    "--preflight", "--email", "parent@example.test", "--student", "Synthetic",
                    "--password-file", "/tmp/invalid-synthetic-password", "--json",
                ])
        keychain.assert_not_called()
        context.assert_not_called()
        self.assertNotIn("invalid-synthetic-password", stdout.getvalue() + stderr.getvalue())

    def test_google_key_file_is_used_without_keychain_or_provider_startup(self):
        secret = "synthetic-google-key-value"
        with patch.object(tracker, "read_google_api_key_file", return_value=secret) as reader, \
             patch.object(tracker, "keychain_get_google_api_key") as keychain, \
             patch.object(tracker, "build_doctor_report", return_value={"overallState": "ok"}) as doctor, \
             patch.object(tracker, "RouteMonitor") as route_monitor:
            with contextlib.redirect_stdout(io.StringIO()):
                result = tracker.main([
                    "--doctor", "--traffic-eta", "--google-api-key-file", "/tmp/synthetic-google-key", "--json",
                ])
        self.assertEqual(result, 0)
        reader.assert_called_once_with(Path("/tmp/synthetic-google-key"))
        keychain.assert_not_called()
        doctor.assert_called_once()
        self.assertTrue(doctor.call_args.kwargs["google_routes_key_checker"]())
        route_monitor.assert_not_called()

    def test_invalid_google_key_file_stops_before_keychain_or_provider_startup(self):
        with patch.object(tracker, "read_google_api_key_file", side_effect=StopTimeError("unsafe Google key file")), \
             patch.object(tracker, "keychain_get_google_api_key") as keychain, \
             patch.object(tracker, "account_context") as context, \
             patch.object(tracker, "RouteMonitor") as route_monitor:
            with self.assertRaisesRegex(StopTimeError, "unsafe Google key file"):
                tracker.main([
                    "--doctor", "--traffic-eta", "--google-api-key-file", "/tmp/invalid-synthetic-key", "--json",
                ])
        keychain.assert_not_called()
        context.assert_not_called()
        route_monitor.assert_not_called()

    def test_both_files_reach_watch_authentication_without_keychain(self):
        with patch.object(tracker, "read_password_file", return_value="synthetic-password") as password, \
             patch.object(tracker, "read_google_api_key_file", return_value="synthetic-key") as key, \
             patch.object(tracker, "keychain_get_password") as password_keychain, \
             patch.object(tracker, "keychain_get_google_api_key") as key_keychain, \
             patch.object(tracker, "account_context", side_effect=RuntimeError("synthetic auth boundary")) as context, \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "synthetic auth boundary"):
                tracker.main(["--watch", "--trip", "to_school", "--email", "parent@example.test", "--student", "Synthetic",
                    "--password-file", "/tmp/synthetic-password", "--traffic-eta", "--google-api-key-file", "/tmp/synthetic-key", "--json"])
        password.assert_called_once()
        key.assert_called_once()
        password_keychain.assert_not_called()
        key_keychain.assert_not_called()
        self.assertEqual(context.call_args.args[1], "synthetic-password")

    def test_predeparture_cli_forwards_google_key_file_for_install_and_emit(self):
        from stoptime.predeparture_service import main

        with patch.object(sys, "argv", [
            "predeparture_service.py", "--install", "--data-dir", "synthetic-data",
            "--google-api-key-file", "synthetic-key-file",
        ]), patch("stoptime.predeparture_service.install") as install:
            with contextlib.redirect_stdout(io.StringIO()):
                main()
        install.assert_called_once_with(Path("synthetic-data"), google_api_key_file=Path("synthetic-key-file"))

        with patch.object(sys, "argv", [
            "predeparture_service.py", "--data-dir", "synthetic-data",
            "--google-api-key-file", "synthetic-key-file",
        ]), patch("stoptime.predeparture_service.emit", return_value=0) as emit:
            with contextlib.redirect_stdout(io.StringIO()):
                main()
        emit.assert_called_once_with(Path("synthetic-data"), google_api_key_file=Path("synthetic-key-file"))


if __name__ == "__main__":
    unittest.main()
