"""Recovery is exercised through the collector entry point, with synthetic API data."""
import household_support  # noqa: F401
import contextlib
import copy
import datetime as dt
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import stoptime.tracker as tracker
import stoptime.vehicle_recovery as recovery
from stoptime.errors import DataSourceError
from stoptime.run_state import CollectorRunState, read_run_state
from tests import test_tracker as fixtures


class CollectorRecoveryIntegrationTests(unittest.TestCase):
    def test_calendar_restart_keeps_forty_minutes_remaining_and_standard_window_stays_120(self):
        class StopAtSleep(Exception):
            pass

        real_datetime = dt.datetime
        zone = ZoneInfo("America/Chicago")
        now = real_datetime(2026, 10, 16, 8, 20, tzinfo=zone)

        class Clock(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state_path = root / "state.json"
            started = now.replace(hour=6, minute=20, second=7)
            state = CollectorRunState(state_path, now=lambda: started.isoformat())
            state.start(service_date="2026-10-16", direction="toSchool")
            state.finish("startup_timeout")
            calendar = root / "calendar.json"
            calendar.write_text('{"dates":{"2026-10-16":{"status":"normal"}}}')
            calendar.chmod(0o600)
            api, student, _ = fixtures.WatchRetryTests._context()
            args = ["--watch", "--trip", "to_school", "--until-arrival", "--max-minutes", "160",
                    "--observe-through-school", "--service-calendar", str(calendar),
                    "--state-file", str(state_path), "--journal", str(root / "journal.sqlite"),
                    "--email", "parent@example.test", "--student", "Synthetic", "--json"]

            def sleep(seconds, *, started_at, max_minutes, **kwargs):
                remaining = started_at + max_minutes * 60 - tracker.time.monotonic()
                self.assertAlmostEqual(remaining, 40 * 60, delta=1)
                self.assertEqual(dt.datetime.fromisoformat(read_run_state(state_path)["startedAt"]), started)
                self.assertEqual(read_run_state(state_path)["apiResponses"], 0)
                raise StopAtSleep

            with patch.object(tracker.dt, "datetime", Clock), \
                    patch.object(tracker, "keychain_get_password", return_value="synthetic"), \
                    patch.object(tracker, "account_context", return_value=(api, student, [])), \
                    patch.object(tracker, "bounded_watch_sleep", side_effect=sleep), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(StopAtSleep):
                    tracker.main(args)
            api.get_live_bus.assert_not_called()
            args[args.index("--max-minutes") + 1] = "120"
            args.remove("--observe-through-school")
            before = state_path.read_bytes()
            with patch.object(tracker.dt, "datetime", Clock), \
                    patch.object(tracker, "keychain_get_password") as credentials, \
                    patch.object(tracker, "account_context") as account, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(tracker.main(args), 0)
            credentials.assert_not_called()
            account.assert_not_called()
            self.assertEqual(before, state_path.read_bytes())

    def test_calendar_retry_honors_original_160_minute_window_and_ignores_skip_receipt(self):
        class ReachedAuthentication(Exception):
            pass

        real_datetime = dt.datetime
        zone = ZoneInfo("America/Chicago")
        for reason in ("fatal_error", "startup_timeout", "schedule_skip"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                now = real_datetime(2026, 10, 16, 8, 20, tzinfo=zone)
                started = now.replace(hour=6, minute=20, second=7)
                state_path = root / "state.json"
                state = CollectorRunState(state_path, now=lambda: started.isoformat())
                state.start(service_date="2026-10-16", direction="toSchool")
                state.finish(reason)
                calendar = root / "calendar.json"
                calendar.write_text('{"dates":{"2026-10-16":{"status":"normal"}}}')
                calendar.chmod(0o600)

                class Clock(real_datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

                arguments = ["--watch", "--trip", "to_school", "--until-arrival",
                             "--observe-through-school", "--max-minutes", "160",
                             "--service-calendar", str(calendar), "--state-file", str(state_path),
                             "--journal", str(root / "journal.sqlite"), "--email", "parent@example.test",
                             "--student", "Synthetic", "--json"]
                with patch.object(tracker.dt, "datetime", Clock), \
                        patch.object(tracker, "keychain_get_password", return_value="synthetic"), \
                        patch.object(tracker, "account_context", side_effect=ReachedAuthentication), \
                        contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(ReachedAuthentication):
                        tracker.main(arguments)
                if reason != "schedule_skip":
                    self.assertEqual(dt.datetime.fromisoformat(read_run_state(state_path)["startedAt"]), started)

                before = state_path.read_bytes()
                now = now.replace(hour=9, minute=0, second=0)
                with patch.object(tracker.dt, "datetime", Clock), \
                        patch.object(tracker, "keychain_get_password") as credentials, \
                        patch.object(tracker, "account_context") as account, \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(tracker.main(arguments), 0)
                account.assert_not_called()
                credentials.assert_not_called()
                self.assertEqual(state_path.read_bytes(), before)

    def test_restart_during_discovery_keeps_original_collection_deadline(self):
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "state.json"
            now = dt.datetime.now(dt.timezone.utc)
            old = now - dt.timedelta(minutes=2)
            state = CollectorRunState(state_path, now=lambda: old.isoformat())
            state.start(service_date=now.astimezone(ZoneInfo("America/Chicago")).date().isoformat(),
                        direction="fromSchool")
            with patch.object(tracker, "keychain_get_password", return_value="synthetic"), \
                    patch.object(tracker, "account_context") as account, \
                    contextlib.redirect_stdout(io.StringIO()):
                result = tracker.main(fixtures.WatchRetryTests._arguments() + [
                    "--trip", "from_school", "--state-file", str(state_path)])
            self.assertEqual(result, 2)
            account.assert_not_called()
            self.assertEqual(read_run_state(state_path)["exitReason"], "startup_timeout")

    def test_normal_matched_collection_seeds_provenance_used_after_restart(self):
        api, student, trips = fixtures.WatchRetryTests._context()
        api.get_students.return_value = [student]
        api.get_students.return_value = [student]
        first, second = api.get_live_bus(), api.get_live_bus()
        for live in (first, second):
            live["_vehicle_identity"] = {"state": "matched", "assigned_vehicle_id": "vehicle-1",
                                         "observed_vehicle_id": "vehicle-1"}
        api.get_live_bus.side_effect = [copy.deepcopy(first), copy.deepcopy(second)]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            history = root / "history.csv"
            arguments = fixtures.WatchRetryTests._arguments() + ["--trip", "from_school", "--log", str(history)]
            with patch.object(tracker, "keychain_get_password", return_value="synthetic"), \
                    patch.object(tracker, "account_context", return_value=(api, student, trips)), \
                    patch.object(tracker.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(tracker.main(arguments + ["--state-file", str(root / "first-state.json")]), 0)
            saved_history = history.read_bytes()
            self.assertIsNotNone(recovery.load_verified_provenance(
                root, "fromSchool", student, account_email="parent@example.test", student_selector="Synthetic"))
            api.get_live_bus.side_effect = [copy.deepcopy(first), copy.deepcopy(first), copy.deepcopy(second)]
            api.get_trips.return_value = trips
            state = root / "restart-state.json"
            sleeps = []

            def sleep(seconds, **kwargs):
                sleeps.append(seconds)
                if len(sleeps) > 3:
                    self.fail("restarted collector did not recover")
                if len(sleeps) == 1:
                    projection = recovery.read_projection(root / "afternoon-vehicle-recovery.json")
                    self.assertFalse(projection["assignmentConfirmed"])
                    self.assertEqual(history.read_bytes(), saved_history)
                    self.assertEqual(read_run_state(state)["apiResponses"], 0)

            with patch.object(tracker, "keychain_get_password", return_value="synthetic"), \
                    patch.object(tracker, "account_context", return_value=(api, student, [])), \
                    patch.object(tracker, "bounded_watch_sleep", side_effect=sleep), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(tracker.main(arguments + ["--state-file", str(state)]), 0)
            self.assertFalse((root / "afternoon-vehicle-recovery.json").exists())
            self.assertEqual(read_run_state(state)["samplesLogged"], 2)

    def test_midrun_empty_or_retryable_discovery_pauses_canonical_collection_then_resumes(self):
        for unavailable in ([], DataSourceError("temporary", 503)):
            with self.subTest(unavailable=type(unavailable).__name__), tempfile.TemporaryDirectory() as folder:
                api, student, trips = fixtures.WatchRetryTests._context()
                api.get_trips.side_effect = [unavailable, trips]
                root = Path(folder)
                state, history = root / "state.json", root / "history.csv"
                clock = [0.0]
                sleeps = []

                def sleep(seconds, **kwargs):
                    sleeps.append(seconds)
                    if len(sleeps) > 4:
                        self.fail("normal collector did not resume")
                    if len(sleeps) == 2:
                        self.assertGreaterEqual(seconds, 30)
                        saved = read_run_state(state)
                        self.assertEqual(saved["apiResponses"], 1)
                        self.assertEqual(saved["samplesLogged"], 1)
                        self.assertEqual(api.get_live_bus.call_count, 1)
                    clock[0] += 605 if len(sleeps) == 1 else 30

                with patch.object(tracker, "keychain_get_password", return_value="synthetic"), \
                        patch.object(tracker, "account_context", return_value=(api, student, trips)), \
                        patch.object(recovery, "mark_assignment_pending", create=True), \
                        patch.object(recovery, "observe_prior_vehicle", create=True) as observe, \
                        patch.object(recovery, "retire_projection", create=True) as retire, \
                        patch.object(tracker.time, "monotonic", side_effect=lambda: clock[0]), \
                        patch.object(tracker, "bounded_watch_sleep", side_effect=sleep), \
                        contextlib.redirect_stdout(io.StringIO()):
                    result = tracker.main(fixtures.WatchRetryTests._arguments() + [
                        "--trip", "from_school", "--max-minutes", "30",
                        "--state-file", str(state), "--log", str(history)])
                self.assertEqual(result, 0)
                self.assertEqual(observe.call_count, 1)
                self.assertEqual(retire.call_count, 2)
                self.assertEqual(read_run_state(state)["samplesLogged"], 2)

    def test_startup_empty_recovers_without_canonical_samples_then_returns_to_current_trip(self):
        api, student, trips = fixtures.WatchRetryTests._context()
        api.get_trips.return_value = trips
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / "state.json"
            history = root / "history.csv"
            sleeps = []

            def sleep(seconds, **kwargs):
                sleeps.append(seconds)
                if len(sleeps) > 3:
                    self.fail("collector did not retry discovery using authenticated context")
                if len(sleeps) == 1:
                    current = read_run_state(state)
                    self.assertEqual(current["apiResponses"], 0)
                    self.assertEqual(current["samplesLogged"], 0)
                    self.assertIsNone(current["assignmentTargetHash"])
                    self.assertFalse(history.exists())

            with patch.object(tracker, "keychain_get_password", return_value="synthetic"), \
                    patch.object(tracker, "account_context", return_value=(api, student, [])) as account, \
                    patch.object(recovery, "observe_prior_vehicle", return_value={"state": "fresh"}, create=True) as observe, \
                    patch.object(recovery, "mark_assignment_pending", create=True), \
                    patch.object(recovery, "retire_projection", create=True) as retire, \
                    patch.object(tracker, "bounded_watch_sleep", side_effect=sleep), \
                    contextlib.redirect_stdout(io.StringIO()):
                result = tracker.main(fixtures.WatchRetryTests._arguments() + [
                    "--trip", "from_school", "--state-file", str(state), "--log", str(history)])
            self.assertEqual(result, 0)
            self.assertEqual(account.call_count, 1)
            observe.assert_called_once()
            retire.assert_called()
            self.assertGreaterEqual(sleeps[0], 30)
            self.assertEqual(read_run_state(state)["samplesLogged"], 2)

    def test_retryable_trip_discovery_preserves_authenticated_context(self):
        api, student, _ = fixtures.WatchRetryTests._context()
        api.get_trips.side_effect = DataSourceError("temporary", 503)
        with patch.object(tracker, "approved_account_context", return_value=(api, student), create=True):
            result = tracker.account_context("parent@example.test", "secret", "Synthetic",
                                             debug=False, allow_unavailable_trips=True)
        self.assertEqual(result, (api, student, []))

    def test_nonretryable_discovery_does_not_enable_recovery(self):
        api, student, _ = fixtures.WatchRetryTests._context()
        api.get_trips.side_effect = DataSourceError("forbidden", 403)
        with patch.object(tracker, "approved_account_context", return_value=(api, student), create=True):
            with self.assertRaises(DataSourceError):
                tracker.account_context("parent@example.test", "secret", "Synthetic",
                                        debug=False, allow_unavailable_trips=True)
