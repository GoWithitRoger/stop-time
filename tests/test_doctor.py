import household_support  # noqa: F401
import datetime as dt
import json
import os
import plistlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from stoptime.doctor import (
    _collector_configuration,
    _collector_liveness_status,
    _history_status,
    build_doctor_report,
    parse_launchctl_status,
)
from stoptime.launch_agents import collector_plist
from stoptime.run_state import CollectorRunState
from stoptime.parent import _empty_publisher_state, _write_publisher_state


class DoctorTests(unittest.TestCase):
    @staticmethod
    def _runner(*args, **kwargs):  # type: ignore[no-untyped-def]
        return subprocess.CompletedProcess(
            args[0],
            0,
            stdout="state = not running\nruns = 0\nlast exit code = (never exited)\n",
            stderr="",
        )

    @staticmethod
    def _write_plist(
        path: Path, *, direction: str, history: Path, traffic_eta: bool = False,
        notifications: bool = False,
    ) -> None:
        script = path.parent.parent / "project" / "stoptime_tracker.py"
        hour, minute = (6, 20) if direction == "to_school" else (15, 15)
        arguments = [
            "/usr/bin/caffeinate",
            "-i",
            str(script),
            "--email",
            "private@example.test",
            "--student",
            "Private Student",
            "--trip",
            direction,
            "--watch",
            "--until-arrival",
            "--post-arrival-minutes",
            "5",
            "--max-minutes",
            "120",
            *( ["--notify", "--notify-before", "10"] if notifications else [] ),
            "--json",
            "--log",
            str(history),
            "--post-arrival-log",
            str(history.with_name(f"{history.stem}-post-arrival.csv")),
            "--state-file",
            str(history.with_name(f"{history.stem}-state.json")),
            "--error-log",
            str(history.with_name(f"{history.stem}-errors.log")),
        ]
        if traffic_eta:
            arguments.append("--traffic-eta")
        with path.open("wb") as handle:
            plistlib.dump(
                {
                    "ProgramArguments": arguments,
                    "StandardOutPath": "/dev/null",
                    "StandardErrorPath": str(
                        history.with_name(f"{history.stem}-errors.log")
                    ),
                    "WorkingDirectory": str(script.parent),
                    "ProcessType": "Background",
                    "LowPriorityIO": True,
                    "StartCalendarInterval": [
                        {"Weekday": weekday, "Hour": hour, "Minute": minute}
                        for weekday in range(1, 6)
                    ],
                },
                handle,
            )
        path.chmod(0o600)

    def test_reports_ready_without_exposing_launch_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            config = project / "config.local.json"
            config.write_text(
                json.dumps(
                    {
                        "dataSource": "synthetic_adapter:Source",
                        "adapterSetting": "private-api-key",
                    }
                ),
                encoding="utf-8",
            )
            config.chmod(0o600)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                self._write_plist(
                    agents / f"com.example.bus-arrival.{name}.plist",
                    direction=direction,
                    history=data / f"{name}.csv",
                )

            report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=501,
                runner=self._runner,
            )

        rendered = json.dumps(report)
        self.assertEqual(report["overallState"], "ready_waiting_for_first_run")
        self.assertTrue(report["collectors"]["morning"]["loaded"])
        self.assertTrue(report["collectors"]["morning"]["scheduleVerified"])
        self.assertTrue(report["collectors"]["morning"]["destinationsVerified"])
        self.assertTrue(
            report["collectors"]["morning"]["postArrivalDestinationVerified"]
        )
        self.assertTrue(report["collectors"]["morning"]["errorDestinationVerified"])
        self.assertTrue(report["collectors"]["morning"]["scriptVerified"])
        self.assertTrue(report["collectors"]["morning"]["sleepProtectionVerified"])
        self.assertTrue(report["collectors"]["morning"]["directionVerified"])
        self.assertTrue(report["collectors"]["morning"]["stdoutPrivacyVerified"])
        self.assertTrue(report["collectors"]["morning"]["workingDirectoryVerified"])
        self.assertTrue(report["collectors"]["morning"]["credentialIsolationVerified"])
        self.assertTrue(report["collectors"]["morning"]["backgroundPolicyVerified"])
        self.assertTrue(report["collectors"]["morning"]["notificationsDisabledVerified"])
        self.assertFalse(report["collectors"]["morning"]["legacyNotificationsDetected"])
        self.assertEqual(
            report["collectors"]["morning"]["runState"]["state"],
            "not_created",
        )
        self.assertEqual(report["histories"]["afternoon"]["state"], "awaiting_first_run")
        self.assertNotIn("private@example.test", rendered)
        self.assertNotIn("Private Student", rendered)
        self.assertNotIn("private-api-key", rendered)
        self.assertEqual(report["traffic"]["state"], "disabled")

    def test_history_status_reports_timing_profile_maturity_without_details(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            path.write_text("synthetic\n", encoding="utf-8")
            path.chmod(0o600)
            history = MagicMock()
            history.completed_runs = 4
            history.training_points = 40
            history.learning.learned_stops.return_value = []
            history.learning.departure_profiles.return_value = []
            history.route_timing_profiles.return_value = [
                {
                    "evidenceState": "provisional",
                    "route_label": "PRIVATE-ROUTE",
                    "typicalArrivalTime": "07:30",
                }
            ]
            with patch("stoptime.doctor.HistoryModel.from_csv", return_value=history):
                status = _history_status(path)

        self.assertEqual(status["routeTimingProfiles"], 1)
        self.assertEqual(status["provisionalRouteTimingProfiles"], 1)
        self.assertEqual(status["confirmedRouteTimingProfiles"], 0)
        self.assertEqual(status["state"], "history_available")
        self.assertIsNone(status["backtest"])
        history.learning.learned_stops.assert_called_once_with()
        history.learning.departure_profiles.assert_called_once_with()
        rendered = json.dumps(status)
        self.assertNotIn("PRIVATE-ROUTE", rendered)
        self.assertNotIn("07:30", rendered)

    def test_history_status_flags_missing_traffic_provenance_columns(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            path.write_text("observedAt,busLatitude\n", encoding="utf-8")
            path.chmod(0o600)
            history = MagicMock()
            history.completed_runs = 0
            history.training_points = 0
            history.learning.learned_stops.return_value = []
            history.learning.departure_profiles.return_value = []
            history.route_timing_profiles.return_value = []
            with patch("stoptime.doctor.HistoryModel.from_csv", return_value=history):
                status = _history_status(path)

        self.assertTrue(status["provenanceUpgradeRequired"])
        self.assertIn("history_traffic_provenance_upgrade_required", status["issues"])

    def test_tampered_launchd_privacy_boundary_is_rejected_without_leaking_secret(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            path = agents / "collector.plist"
            payload = collector_plist(
                name="morning",
                project_dir=project,
                data_dir=data,
                email="private@example.test",
                student="Private Student",
                schedule=(6, 20),
            )
            payload["StandardOutPath"] = str(root / "coordinate-output.log")
            payload["WorkingDirectory"] = str(root / "wrong-directory")
            payload["ProcessType"] = "Interactive"
            payload["LowPriorityIO"] = False
            payload["EnvironmentVariables"] = {
                "GOOGLE_MAPS_API_KEY": "synthetic-secret-key"
            }
            payload["ProgramArguments"].extend(  # type: ignore[union-attr]
                ["--google-api-key", "synthetic-secret-key"]
            )
            path.write_bytes(plistlib.dumps(payload))
            path.chmod(0o600)

            result = _collector_configuration(
                path,
                expected_script=project / "stoptime_tracker.py",
                expected_log=data / "morning.csv",
                expected_state=data / "morning-state.json",
                expected_error=data / "morning-errors.log",
                expected_trip="to_school",
                expected_hour=6,
                expected_minute=20,
            )

        self.assertFalse(result["configured"])
        self.assertFalse(result["stdoutPrivacyVerified"])
        self.assertFalse(result["workingDirectoryVerified"])
        self.assertFalse(result["credentialIsolationVerified"])
        self.assertFalse(result["backgroundPolicyVerified"])
        self.assertNotIn("synthetic-secret-key", json.dumps(result))

    def _verify_collector_arguments(self, command: list) -> dict:  # type: ignore[type-arg]
        """Verify a generated morning plist after replacing its tracker command."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            project = root / "project"
            data = root / "data"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            path = root / "collector.plist"
            payload = collector_plist(
                name="morning", project_dir=project, data_dir=data,
                email="private@example.test", student="Private Student", schedule=(6, 20),
            )
            arguments = payload["ProgramArguments"]
            payload["ProgramArguments"] = arguments[:2] + [
                str(part).replace("<project>", str(project)) for part in command
            ] + arguments[5:]
            path.write_bytes(plistlib.dumps(payload))
            path.chmod(0o600)
            return _collector_configuration(
                path,
                expected_script=project / "stoptime_tracker.py",
                expected_log=data / "morning.csv",
                expected_post_arrival_log=data / "morning-post-arrival.csv",
                expected_state=data / "morning-state.json",
                expected_error=data / "morning-errors.log",
                expected_trip="to_school",
                expected_hour=6,
                expected_minute=20,
            )

    def test_new_module_form_and_legacy_script_forms_both_verify(self) -> None:
        forms = {
            "module": ["/usr/bin/python3", "-m", "stoptime.tracker"],
            "legacy_script": ["<project>/stoptime_tracker.py"],
            "legacy_interpreter_script": ["/usr/bin/python3", "<project>/stoptime_tracker.py"],
        }
        for name, command in forms.items():
            with self.subTest(form=name):
                result = self._verify_collector_arguments(command)
                self.assertTrue(result["scriptVerified"])
                self.assertTrue(result["sleepProtectionVerified"])
                self.assertTrue(result["workingDirectoryVerified"])
                self.assertTrue(result["configured"])

    def test_module_form_with_other_module_or_relative_interpreter_is_rejected(self) -> None:
        for command in (["/usr/bin/python3", "-m", "stoptime.parent"],
                        ["python3", "-m", "stoptime.tracker"]):
            with self.subTest(command=command):
                result = self._verify_collector_arguments(command)
                self.assertFalse(result["scriptVerified"])
                self.assertFalse(result["sleepProtectionVerified"])
                self.assertFalse(result["configured"])

    def test_old_tuesday_through_saturday_schedule_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            path = root / "collector.plist"
            payload = collector_plist(
                name="morning",
                project_dir=project,
                data_dir=data,
                email="private@example.test",
                student="Private Student",
                schedule=(6, 20),
            )
            payload["StartCalendarInterval"] = [
                {"Weekday": weekday, "Hour": 6, "Minute": 20}
                for weekday in range(2, 7)
            ]
            path.write_bytes(plistlib.dumps(payload))
            path.chmod(0o600)

            result = _collector_configuration(
                path,
                expected_script=project / "stoptime_tracker.py",
                expected_log=data / "morning.csv",
                expected_state=data / "morning-state.json",
                expected_error=data / "morning-errors.log",
                expected_trip="to_school",
                expected_hour=6,
                expected_minute=20,
            )

        self.assertFalse(result["scheduleVerified"])
        self.assertFalse(result["configured"])

    def test_missing_key_for_scheduled_traffic_needs_attention(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            config = project / "config.local.json"
            config.write_text(
                json.dumps({key: "synthetic" for key in ("dataSource",)}),
                encoding="utf-8",
            )
            config.chmod(0o600)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                self._write_plist(
                    agents / f"com.example.bus-arrival.{name}.plist",
                    direction=direction,
                    history=data / f"{name}.csv",
                    traffic_eta=True,
                )

            report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=501,
                runner=self._runner,
                google_routes_key_checker=lambda: False,
            )

        self.assertEqual(report["overallState"], "attention_needed")
        self.assertEqual(report["traffic"]["state"], "missing_key")
        self.assertIn("scheduled_traffic_key_missing", report["issues"])

    def test_all_failed_scheduled_traffic_requests_need_attention(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            config = project / "config.local.json"
            config.write_text(
                json.dumps({key: "synthetic" for key in ("dataSource",)}),
                encoding="utf-8",
            )
            config.chmod(0o600)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                self._write_plist(
                    agents / f"com.example.bus-arrival.{name}.plist",
                    direction=direction,
                    history=data / f"{name}.csv",
                    traffic_eta=True,
                )
            state = CollectorRunState(data / "morning-state.json")
            state.start()
            state.record_traffic_request(succeeded=False)
            state.finish("time_limit")

            report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=501,
                runner=self._runner,
                google_routes_key_checker=lambda: True,
            )

        self.assertEqual(report["overallState"], "attention_needed")
        self.assertEqual(report["traffic"]["state"], "degraded")
        self.assertEqual(report["traffic"]["unavailableCollectors"], ["morning"])
        self.assertIn("morning_traffic_eta_unavailable", report["issues"])

    def test_insecure_config_and_nonzero_collector_exit_need_attention(self) -> None:
        def failed_runner(*args, **kwargs):  # type: ignore[no-untyped-def]
            return subprocess.CompletedProcess(
                args[0],
                0,
                stdout="state = not running\nruns = 2\nlast exit code = 1\n",
                stderr="",
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir()
            data.mkdir()
            agents.mkdir()
            config = project / "config.local.json"
            config.write_text("{}", encoding="utf-8")
            config.chmod(0o644)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                self._write_plist(
                    agents / f"com.example.bus-arrival.{name}.plist",
                    direction=direction,
                    history=data / f"{name}.csv",
                )

            report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=os.getuid(),
                runner=failed_runner,
            )

        self.assertEqual(report["overallState"], "attention_needed")
        self.assertFalse(report["projectConfig"]["ownerOnly"])
        self.assertEqual(report["collectors"]["morning"]["lastExitCode"], 1)
        self.assertGreater(len(report["issues"]), 0)

    def test_timed_out_run_with_no_live_gps_is_distinct_from_never_run(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            config = project / "config.local.json"
            config.write_text(
                json.dumps({key: "synthetic" for key in ("dataSource",)}),
                encoding="utf-8",
            )
            config.chmod(0o600)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                self._write_plist(
                    agents / f"com.example.bus-arrival.{name}.plist",
                    direction=direction,
                    history=data / f"{name}.csv",
                )
            state = CollectorRunState(data / "morning-state.json")
            state.start()
            state.record_api_response(has_live=False)
            state.finish("time_limit")

            report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=501,
                runner=self._runner,
            )

        self.assertEqual(report["overallState"], "attention_needed")
        self.assertIn("morning_last_run_no_live_gps", report["issues"])
        self.assertEqual(
            report["collectors"]["afternoon"]["runState"]["state"],
            "not_created",
        )

    def test_fresh_tracking_without_arrival_needs_attention(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            config = project / "config.local.json"
            config.write_text(
                json.dumps({key: "synthetic" for key in ("dataSource",)}),
                encoding="utf-8",
            )
            config.chmod(0o600)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                self._write_plist(
                    agents / f"com.example.bus-arrival.{name}.plist",
                    direction=direction,
                    history=data / f"{name}.csv",
                )
            state = CollectorRunState(data / "morning-state.json")
            state.start()
            state.record_api_response(has_live=True)
            state.record_sample(arrival_confirmed=False)
            state.finish("arrival_unconfirmed")

            report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=501,
                runner=self._runner,
            )

        self.assertEqual(report["overallState"], "attention_needed")
        self.assertIn("morning_last_run_arrival_unconfirmed", report["issues"])
        self.assertEqual(
            report["collectors"]["morning"]["runState"]["exitReason"],
            "arrival_unconfirmed",
        )

    def test_failed_notification_delivery_needs_attention(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            config = project / "config.local.json"
            config.write_text(
                json.dumps({key: "synthetic" for key in ("dataSource",)}),
                encoding="utf-8",
            )
            config.chmod(0o600)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                self._write_plist(
                    agents / f"com.example.bus-arrival.{name}.plist",
                    direction=direction,
                    history=data / f"{name}.csv",
                    notifications=name == "morning",
                )
            state = CollectorRunState(data / "morning-state.json")
            state.start()
            state.record_notification(delivered=False)
            state.finish("time_limit")

            report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=501,
                runner=self._runner,
            )

        self.assertEqual(report["overallState"], "attention_needed")
        self.assertIn("morning_notification_delivery_failed", report["issues"])
        self.assertIn("morning_collector_notifications_legacy", report["issues"])
        self.assertEqual(
            report["collectors"]["morning"]["runState"]["notificationsAttempted"],
            1,
        )
        self.assertEqual(
            report["collectors"]["morning"]["runState"]["notificationsDelivered"],
            0,
        )

    def test_silent_collector_ignores_historical_notification_delivery_counts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            config = project / "config.local.json"
            config.write_text(
                json.dumps({key: "synthetic" for key in ("dataSource",)}),
                encoding="utf-8",
            )
            config.chmod(0o600)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                self._write_plist(
                    agents / f"com.example.bus-arrival.{name}.plist",
                    direction=direction,
                    history=data / f"{name}.csv",
                )
            state = CollectorRunState(data / "morning-state.json")
            state.start()
            state.record_notification(delivered=False)
            state.finish("time_limit")

            report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=501,
                runner=self._runner,
            )

        self.assertNotIn("morning_notification_delivery_failed", report["issues"])
        self.assertTrue(report["collectors"]["morning"]["notificationsDisabledVerified"])

    def test_previous_schedule_keeps_its_own_offset_across_a_dst_change(self) -> None:
        # Monday after DST ends, with "now" in a fixed offset as the live doctor
        # builds it: Friday's 3:15 PM run was due at 3:15 CDT, not 3:15 CST.
        from stoptime.doctor import _latest_weekday_schedule

        monday = dt.datetime(2026, 11, 2, 11, 50, tzinfo=dt.timezone(dt.timedelta(hours=-6)))
        due = _latest_weekday_schedule(monday, hour=15, minute=15)
        self.assertEqual(due, dt.datetime(2026, 10, 30, 20, 15, tzinfo=dt.timezone.utc))

    def test_morning_schedule_without_a_run_is_overdue_only_after_grace(self) -> None:
        timezone = dt.timezone(dt.timedelta(hours=-5))
        # (now, afternoon agent installed hour, overall state, morning state, overdue issue)
        cases = (
            (dt.datetime(2030, 9, 5, 7, 0, tzinfo=timezone), 12,
             "attention_needed", "overdue", True),
            (dt.datetime(2030, 9, 5, 6, 30, tzinfo=timezone), 16,
             "ready_waiting_for_first_run", "within_grace", False),
        )
        for now, afternoon_hour, overall, morning_state, overdue in cases:
            with self.subTest(now=now.isoformat()), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                project = root / "project"
                data = root / "data"
                agents = root / "agents"
                project.mkdir(mode=0o700)
                data.mkdir(mode=0o700)
                agents.mkdir(mode=0o700)
                config = project / "config.local.json"
                config.write_text(
                    json.dumps({key: "synthetic" for key in ("dataSource",)}),
                    encoding="utf-8",
                )
                config.chmod(0o600)
                for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                    path = agents / f"com.example.bus-arrival.{name}.plist"
                    self._write_plist(
                        path,
                        direction=direction,
                        history=data / f"{name}.csv",
                    )
                    installed_at = dt.datetime(
                        2030, 9, 4, 12 if name == "morning" else afternoon_hour, 0,
                        tzinfo=timezone,
                    )
                    os.utime(path, (installed_at.timestamp(), installed_at.timestamp()))

                report = build_doctor_report(
                    project_dir=project,
                    data_dir=data,
                    launch_agent_dir=agents,
                    uid=501,
                    runner=self._runner,
                    now=now,
                )

                self.assertEqual(report["overallState"], overall)
                self.assertEqual(
                    report["collectors"]["morning"]["scheduleRun"]["state"],
                    morning_state,
                )
                if overdue:
                    self.assertIn("morning_scheduled_run_overdue", report["issues"])
                else:
                    self.assertNotIn("morning_scheduled_run_overdue", report["issues"])

    def test_schedule_check_distinguishes_on_time_and_late_run(self) -> None:
        timezone = dt.timezone(dt.timedelta(hours=-5))
        now = dt.datetime(2030, 9, 5, 8, 30, tzinfo=timezone)
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            config = project / "config.local.json"
            config.write_text(
                json.dumps({key: "synthetic" for key in ("dataSource",)}),
                encoding="utf-8",
            )
            config.chmod(0o600)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                path = agents / f"com.example.bus-arrival.{name}.plist"
                self._write_plist(
                    path,
                    direction=direction,
                    history=data / f"{name}.csv",
                )
                installed_at = dt.datetime(2030, 9, 4, 12, 0, tzinfo=timezone)
                os.utime(path, (installed_at.timestamp(), installed_at.timestamp()))
            state = CollectorRunState(
                data / "morning-state.json",
                now=lambda: "2030-09-05T06:20:05-05:00",
            )
            state.start(service_date="2030-09-05", direction="toSchool")
            state.record_api_response(has_live=False)
            state.finish("time_limit")

            on_time_report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=501,
                runner=self._runner,
                now=now,
            )

            late_state = CollectorRunState(
                data / "morning-state.json",
                now=lambda: "2030-09-05T07:00:00-05:00",
            )
            late_state.start(service_date="2030-09-05", direction="toSchool")
            late_state.record_api_response(has_live=False)
            late_state.finish("time_limit")
            late_report = build_doctor_report(
                project_dir=project,
                data_dir=data,
                launch_agent_dir=agents,
                uid=501,
                runner=self._runner,
                now=now,
            )

        self.assertEqual(
            on_time_report["collectors"]["morning"]["scheduleRun"]["state"],
            "observed_on_time",
        )
        self.assertEqual(
            on_time_report["collectors"]["morning"]["scheduleRun"]["startDelayMinutes"],
            0.1,
        )
        self.assertNotIn("morning_scheduled_run_overdue", on_time_report["issues"])
        self.assertNotIn(
            "morning_scheduled_run_started_late", on_time_report["issues"]
        )
        self.assertEqual(
            late_report["collectors"]["morning"]["scheduleRun"]["state"],
            "observed_late",
        )
        self.assertEqual(
            late_report["collectors"]["morning"]["scheduleRun"]["startDelayMinutes"],
            40.0,
        )
        self.assertIn(
            "morning_scheduled_run_started_late", late_report["issues"]
        )

    def test_publisher_health_uses_bounded_owner_only_receipt(self) -> None:
        from stoptime.doctor import _publisher_status

        now=dt.datetime.now(dt.timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            root=Path(temp_dir)
            data=root/"data"
            agents=root/"agents"
            data.mkdir(mode=0o700)
            agents.mkdir(mode=0o700)
            receipt={**_empty_publisher_state(now),"outcome":"failed","errorCode":"upload_failed"}
            _write_publisher_state(data,receipt)
            status=_publisher_status(data,agents,now)
        self.assertEqual(status["state"],"failed")
        self.assertEqual(status["errorCode"],"upload_failed")
        self.assertNotIn("publisherSecret",status)

    def test_launchctl_parser_handles_loaded_and_missing_jobs(self) -> None:
        loaded = parse_launchctl_status(
            subprocess.CompletedProcess(
                [],
                0,
                stdout="state = running\nruns = 3\nlast exit code = 0\n",
                stderr="",
            )
        )
        missing = parse_launchctl_status(
            subprocess.CompletedProcess([], 113, stdout="", stderr="Could not find service")
        )

        self.assertEqual(
            loaded,
            {"loaded": True, "state": "running", "runs": 3, "lastExitCode": 0},
        )
        self.assertEqual(
            missing,
            {"loaded": False, "state": "not_loaded", "runs": 0, "lastExitCode": None},
        )

    def test_active_run_liveness_detects_stall_and_overrun(self) -> None:
        timezone = dt.timezone(dt.timedelta(hours=-5))
        base = {
            "state": "tracking",
            "startedAt": "2030-09-05T06:20:00-05:00",
            "updatedAt": "2030-09-05T06:59:30-05:00",
        }
        healthy = _collector_liveness_status(
            now=dt.datetime(2030, 9, 5, 7, 0, tzinfo=timezone),
            runtime_state="running",
            run_state=base,
            interval_seconds=30.0,
            max_minutes=120.0,
        )
        stalled = _collector_liveness_status(
            now=dt.datetime(2030, 9, 5, 7, 5, tzinfo=timezone),
            runtime_state="running",
            run_state=base,
            interval_seconds=30.0,
            max_minutes=120.0,
        )
        overrun = _collector_liveness_status(
            now=dt.datetime(2030, 9, 5, 8, 30, tzinfo=timezone),
            runtime_state="running",
            run_state={**base, "updatedAt": "2030-09-05T08:29:30-05:00"},
            interval_seconds=30.0,
            max_minutes=120.0,
        )

        self.assertEqual(healthy["state"], "healthy")
        self.assertEqual(healthy["heartbeatAgeSeconds"], 30.0)
        self.assertEqual(stalled["state"], "stalled")
        self.assertEqual(overrun["state"], "overrun")

    def test_running_collector_reports_stale_source_fix_and_clears_on_recovery(self) -> None:
        timezone = dt.timezone(dt.timedelta(hours=-5))
        current = [dt.datetime(2030, 9, 5, 6, 20, tzinfo=timezone)]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project, data, agents = (root / name for name in ("project", "data", "agents"))
            for path in (project, data, agents):
                path.mkdir(mode=0o700)
            config = project / "config.local.json"
            config.write_text(json.dumps({key: "synthetic" for key in ("dataSource",)}), encoding="utf-8")
            config.chmod(0o600)
            for name, direction in (("morning", "to_school"), ("afternoon", "from_school")):
                path = agents / f"com.example.bus-arrival.{name}.plist"
                self._write_plist(path, direction=direction, history=data / f"{name}.csv")
                installed = current[0] - dt.timedelta(days=1)
                os.utime(path, (installed.timestamp(), installed.timestamp()))
            state = CollectorRunState(
                data / "morning-state.json",
                now=lambda: current[0].astimezone(dt.timezone.utc).isoformat(),
            )
            state.start(service_date="2030-09-05", direction="toSchool")
            current[0] = dt.datetime(2030, 9, 5, 7, 26, tzinfo=timezone)
            state.record_api_response(
                has_live=False,
                observed_fix_at=(current[0] - dt.timedelta(minutes=27)).isoformat(),
                telemetry_state="stale",
            )
            running = lambda *args, **kwargs: subprocess.CompletedProcess(
                args[0], 0, stdout="state = running\nruns = 1\nlast exit code = 0\n", stderr=""
            ) if "morning" in args[0][-1] else self._runner(*args, **kwargs)
            stale = build_doctor_report(
                project_dir=project, data_dir=data, launch_agent_dir=agents,
                uid=501, runner=running, now=current[0],
            )
            current[0] += dt.timedelta(seconds=30)
            state.record_api_response(
                has_live=True,
                observed_fix_at=(current[0] - dt.timedelta(seconds=20)).isoformat(),
                telemetry_state="fresh",
            )
            recovered = build_doctor_report(
                project_dir=project, data_dir=data, launch_agent_dir=agents,
                uid=501, runner=running, now=current[0],
            )
        self.assertEqual(stale["collectors"]["morning"]["liveness"]["state"], "healthy")
        self.assertEqual(stale["collectors"]["morning"]["telemetryHealth"]["state"], "stale_gps")
        self.assertGreater(stale["collectors"]["morning"]["telemetryHealth"]["observedFixAgeSeconds"], 1500)
        self.assertIn("morning_stale_gps", stale["issues"])
        self.assertEqual(recovered["collectors"]["morning"]["telemetryHealth"]["state"], "fresh")
        self.assertNotIn("morning_stale_gps", recovered["issues"])

    def test_active_run_liveness_requires_a_current_active_journal(self) -> None:
        timezone = dt.timezone(dt.timedelta(hours=-5))
        missing = _collector_liveness_status(
            now=dt.datetime(2030, 9, 5, 7, 0, tzinfo=timezone),
            runtime_state="running",
            run_state={"state": "not_created"},
            interval_seconds=30.0,
            max_minutes=120.0,
        )
        invalid = _collector_liveness_status(
            now=dt.datetime(2030, 9, 5, 7, 0, tzinfo=timezone),
            runtime_state="running",
            run_state={
                "state": "tracking",
                "startedAt": "not-a-time",
                "updatedAt": "2030-09-05T07:00:00-05:00",
            },
            interval_seconds=30.0,
            max_minutes=120.0,
        )

        self.assertEqual(missing["state"], "running_without_active_journal")
        self.assertEqual(invalid["state"], "invalid_journal_time")


if __name__ == "__main__":
    unittest.main()
