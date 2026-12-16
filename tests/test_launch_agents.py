import household_support  # noqa: F401
import plistlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import stoptime.launch_agents as launch_agents
import stoptime.tracker as tracker
from stoptime.launch_agents import (
    calibration_label,
    collector_labels,
    DEFAULT_CALIBRATION_SCHEDULE,
    daily_calibration_plist,
    collector_plist,
    existing_collector_identity,
    install_collectors,
    write_daily_calibration_plist,
)


class LaunchAgentTests(unittest.TestCase):
    def test_daily_calibration_artifact_is_disabled_and_preserves_defaults(self) -> None:
        payload = daily_calibration_plist(
            project_dir=Path("/private/project"), data_dir=Path("/private/data")
        )
        self.assertEqual(payload["Label"], calibration_label())
        self.assertEqual(payload["StartCalendarInterval"], {"Hour": DEFAULT_CALIBRATION_SCHEDULE[0], "Minute": DEFAULT_CALIBRATION_SCHEDULE[1]})
        arguments = payload["ProgramArguments"]
        self.assertIn("--calibration-catch-up", arguments)
        self.assertIn("--journal", arguments)
        self.assertNotIn("--data-dir", arguments)
        self.assertNotIn("--traffic-eta", arguments)
        self.assertNotIn("--leg-traffic-profile", arguments)
        self.assertNotIn("launchctl", arguments)
        self.assertEqual(payload["StandardOutPath"], "/dev/null")
        parsed = tracker.parse_args(arguments[3:])
        self.assertTrue(parsed.calibration_catch_up)
        self.assertEqual(parsed.journal, Path("/private/data/observations.sqlite3"))
        self.assertEqual(parsed.calibration_store, Path("/private/data/calibration"))

    def test_daily_calibration_artifact_write_is_idempotent_without_loading(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            destination = root / "daily-calibration.plist"
            first = write_daily_calibration_plist(
                destination, project_dir=root / "project", data_dir=root / "data"
            )
            before = destination.read_bytes()
            second = write_daily_calibration_plist(
                destination, project_dir=root / "project", data_dir=root / "data"
            )
            self.assertTrue(first)
            self.assertFalse(second)
            self.assertEqual(destination.read_bytes(), before)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_plist_is_weekdays_only_and_uses_private_destinations(self) -> None:
        payload = collector_plist(
            name="morning",
            project_dir=Path("/private/project"),
            data_dir=Path("/private/data"),
            email="person@example.test",
            student="Synthetic Student",
            schedule=(6, 20),
        )

        self.assertEqual(
            payload["StartCalendarInterval"],
            [
                {"Weekday": weekday, "Hour": 6, "Minute": 20}
                for weekday in range(1, 6)
            ],
        )
        arguments = payload["ProgramArguments"]
        self.assertEqual(arguments[:2], ["/usr/bin/caffeinate", "-i"])
        self.assertEqual(arguments[2:5], ["/usr/bin/python3", "-m", "stoptime.tracker"])
        self.assertEqual(payload["WorkingDirectory"], "/private/project")
        self.assertIn("--until-arrival", arguments)
        self.assertNotIn("--notify", arguments)
        self.assertNotIn("--notify-before", arguments)
        post_arrival_index = arguments.index("--post-arrival-minutes")
        self.assertEqual(arguments[post_arrival_index + 1], "5")
        self.assertIn("--post-arrival-log", arguments)
        self.assertIn("/private/data/morning-post-arrival.csv", arguments)
        self.assertIn("--state-file", arguments)
        self.assertEqual(payload["StandardOutPath"], "/dev/null")
        self.assertEqual(
            payload["StandardErrorPath"], "/private/data/morning-errors.log"
        )
        self.assertIn("--error-log", arguments)

    def test_installer_writes_owner_only_files_and_loads_both_jobs(self) -> None:
        calls = []

        def runner(command, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(command)
            return subprocess.CompletedProcess(
                command,
                113 if command[:2] == ["launchctl", "print"] else 0,
                stdout="",
                stderr="",
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir()
            (project / "stoptime").mkdir()
            (project / "stoptime" / "tracker.py").write_text("", encoding="utf-8")
            caffeinate = root / "caffeinate"
            caffeinate.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            caffeinate.chmod(0o700)

            with patch.object(launch_agents, "CAFFEINATE_BIN", caffeinate):
                install_collectors(
                    project_dir=project,
                    data_dir=data,
                    launch_agent_dir=agents,
                    uid=501,
                    email="person@example.test",
                    student="Synthetic Student",
                    runner=runner,
                )

            self.assertEqual(data.stat().st_mode & 0o777, 0o700)
            self.assertEqual(
                (data / "morning-errors.log").stat().st_mode & 0o777, 0o600
            )
            self.assertEqual(
                (data / "afternoon-errors.log").stat().st_mode & 0o777, 0o600
            )
            for name, label in collector_labels().items():
                path = agents / f"{label}.plist"
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                payload = plistlib.loads(path.read_bytes())
                self.assertEqual(payload["Label"], label)
                self.assertEqual(payload["ProgramArguments"][:2], [str(caffeinate), "-i"])
                self.assertEqual(
                    existing_collector_identity(agents),
                    ("person@example.test", "Synthetic Student"),
                )

        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0][:2], ["launchctl", "print"])
        self.assertEqual(calls[1][:2], ["launchctl", "bootstrap"])

    def test_collector_plist_carries_optional_leg_profile_and_calibration_store(self) -> None:
        payload = collector_plist(
            name="morning",
            project_dir=Path("/private/project"),
            data_dir=Path("/private/data"),
            email="person@example.test",
            student="Synthetic Student",
            schedule=(6, 20),
            traffic_eta=True,
            leg_traffic_profile="constrained",
            calibration_store=Path("/private/data/calibration"),
        )
        parsed = tracker.parse_args(payload["ProgramArguments"][5:])
        self.assertTrue(parsed.traffic_eta)
        rendered = plistlib.dumps(payload).decode("utf-8")
        self.assertNotIn("google-api-key", rendered)
        self.assertNotIn("GOOGLE_MAPS_API_KEY", rendered)
        self.assertEqual(parsed.leg_traffic_profile, "constrained")
        self.assertEqual(parsed.calibration_store, Path("/private/data/calibration"))
        with self.assertRaises(ValueError):
            collector_plist(
                name="morning",
                project_dir=Path("/private/project"),
                data_dir=Path("/private/data"),
                email="person@example.test",
                student="Synthetic Student",
                schedule=(6, 20),
                leg_traffic_profile="constrained",
            )

    def test_calendar_override_adds_exact_trigger_and_runtime_flags(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            calendar = Path(temp_dir) / "calendar.json"
            calendar.write_text(
                '{"dates":{"2026-09-08":{"status":"normal","starts":{"morning":"06:45"}}}}',
                encoding="utf-8",
            )
            calendar.chmod(0o600)
            payload = collector_plist(
                name="morning", project_dir=Path("/private/project"),
                data_dir=Path("/private/data"), email="p@example.test",
                student="Synthetic", schedule=(6, 20), service_calendar=calendar,
                journal=Path("/private/data/observations.sqlite3"), until_departure=True,
                calendar_year=2026,
            )
        arguments = payload["ProgramArguments"]
        self.assertIn("--until-departure", arguments)
        self.assertIn("--until-arrival", arguments)
        self.assertIn("--service-calendar", arguments)
        self.assertIn("--journal", arguments)
        self.assertIn({"Month": 9, "Day": 8, "Hour": 6, "Minute": 45}, payload["StartCalendarInterval"])

    def test_reinstall_of_loaded_identical_jobs_does_not_interrupt_them(self) -> None:
        calls = []

        def runner(command, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            data = root / "data"
            agents = root / "agents"
            project.mkdir()
            (project / "stoptime").mkdir()
            (project / "stoptime" / "tracker.py").write_text("", encoding="utf-8")
            caffeinate = root / "caffeinate"
            caffeinate.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            caffeinate.chmod(0o700)
            kwargs = {
                "project_dir": project,
                "data_dir": data,
                "launch_agent_dir": agents,
                "uid": 501,
                "email": "person@example.test",
                "student": "Synthetic Student",
                "runner": runner,
            }
            with patch.object(launch_agents, "CAFFEINATE_BIN", caffeinate):
                install_collectors(**kwargs)
                calls.clear()
                install_collectors(**kwargs)

        self.assertEqual(len(calls), 2)
        self.assertTrue(all(command[:2] == ["launchctl", "print"] for command in calls))

    def test_existing_identity_is_read_from_legacy_and_module_plists(self) -> None:
        commands = {
            "legacy script": ["/project/stoptime_tracker.py"],
            "module": ["/usr/bin/python3", "-m", "stoptime.tracker"],
        }
        for name, command in commands.items():
            with self.subTest(form=name), tempfile.TemporaryDirectory() as temp_dir:
                agents = Path(temp_dir)
                for label in collector_labels().values():
                    (agents / f"{label}.plist").write_bytes(plistlib.dumps({
                        "ProgramArguments": ["/usr/bin/caffeinate", "-i", *command,
                                             "--email", "person@example.test",
                                             "--student", "Synthetic Student"]}))
                self.assertEqual(existing_collector_identity(agents),
                                 ("person@example.test", "Synthetic Student"))

    def test_conflicting_existing_identities_are_not_reused(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            agents = Path(temp_dir)
            for index, label in enumerate(collector_labels().values()):
                path = agents / f"{label}.plist"
                path.write_bytes(
                    plistlib.dumps(
                        {
                            "ProgramArguments": [
                                "/project/stoptime_tracker.py",
                                "--email",
                                f"person{index}@example.test",
                                "--student",
                                "Synthetic Student",
                            ]
                        }
                    )
                )

            self.assertIsNone(existing_collector_identity(agents))


if __name__ == "__main__":
    unittest.main()
