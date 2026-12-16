import household_support  # noqa: F401
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from contextlib import redirect_stdout
import stoptime.tracker as tracker
from stoptime.run_state import read_run_state

class EmptyStartupTripsTests(unittest.TestCase):
    @staticmethod
    def _context():  # type: ignore[no-untyped-def]
        client = MagicMock()
        local_now = dt.datetime.now().astimezone().replace(microsecond=0)
        student = {
            "display_name": "Synthetic",
            "student_id": "student-1",
            "access": "granted",
        }
        trip = {
            "route_label": "SYNTHETIC-ROUTE",
            "run_label": "SYNTHETIC-RUN",
            "direction": "from_school",
            "bus": {"bus_id": "vehicle-1"},
            "family_stop": {
                "latitude": 40.82,
                "longitude": -104.82,
                "scheduled_time": local_now.strftime("%H:%M"),
            },
        }
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        client.get_live_bus.side_effect = [
            {
                "latitude": 40.82,
                "longitude": -104.82,
                "bus_id": "vehicle-1",
                "reported_at": now.isoformat(),
            },
            {
                "latitude": 40.82,
                "longitude": -104.82,
                "bus_id": "vehicle-1",
                "reported_at": (now + dt.timedelta(seconds=15)).isoformat(),
            },
        ]
        return client, student, [trip]


    @staticmethod
    def _arguments() -> list[str]:
        return [
            "--email",
            "parent@example.test",
            "--student",
            "Synthetic",
            "--trip",
            "SYNTHETIC-ROUTE",
            "--watch",
            "--until-arrival",
            "--post-arrival-minutes",
            "0",
            "--max-minutes",
            "1",
            "--interval",
            "10",
            "--json",
        ]


    def test_watch_retries_empty_startup_trips_then_collects(self) -> None:
        context = self._context()
        empty = (context[0], context[1], [])
        context[0].get_trips.return_value = context[2]
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            log_path = Path(temp_dir) / "history.csv"
            history_model = MagicMock()
            history_model.route_evidence.return_value = (5, 0.2)
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker, "account_context", return_value=empty
            ), patch.object(tracker.time, "sleep"), redirect_stdout(output):
                result = tracker.main(
                    self._arguments()
                    + ["--state-file", str(state_path), "--log", str(log_path)]
                )
            state = read_run_state(state_path)

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(result, 0)
        self.assertEqual(events[0]["event"], "source_retry")
        self.assertEqual(events[0]["stage"], "startup_trips")
        self.assertIn(events[-1]["outlookKind"], {"observed_arrival", "overdue_arrival_unknown"})
        self.assertNotIn("temporary outage", output.getvalue())
        self.assertEqual(state["phase"], "completed")
        self.assertEqual(state["transientFailures"], 1)
        self.assertEqual(state["liveGpsResponses"], 2)
        self.assertEqual(state["samplesLogged"], 2)


    def test_empty_startup_trips_timeout_without_live_health_or_history(self) -> None:
        api, student, _ = self._context()
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            log_path = Path(directory) / "history.csv"
            with patch.object(tracker, "keychain_get_password", return_value="synthetic-password"), \
                    patch.object(tracker, "account_context", return_value=(api, student, [])) as context, \
                    patch.object(tracker, "watch_deadline_reached", side_effect=[False, True]), \
                    patch.object(tracker, "bounded_watch_sleep") as sleep, redirect_stdout(io.StringIO()):
                result = tracker.main(self._arguments() + ["--state-file", str(state_path), "--log", str(log_path)])
            state = read_run_state(state_path)
            self.assertFalse(log_path.exists())
        self.assertEqual(result, 2)
        self.assertEqual(state["exitReason"], "startup_timeout")
        self.assertEqual(state["apiResponses"], 0)
        self.assertEqual(state["liveGpsResponses"], 0)
        self.assertEqual(state["transientFailures"], 1)
        api.get_live_bus.assert_not_called()
        context.assert_called_once()
        self.assertGreaterEqual(sleep.call_args.args[0], 30)
