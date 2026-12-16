"""The scheduled collector must keep collecting through awkward live sequences.

Each test runs the collector entry point against a temporary journal with
synthetic API data. The estimator is replaced at the tracker boundary so a
test can state exactly what evidence each poll cycle sees.
"""
import household_support  # noqa: F401
import contextlib
import datetime as dt
import io
import itertools
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import stoptime.tracker as tracker
from stoptime.history import CandidateEvaluation
from stoptime.journal import Journal
from stoptime.run_state import read_run_state
from tests import test_tracker as fixtures

UTC = dt.timezone.utc
CURB = {"days": 3, "median": 2.0, "low": 2.0, "high": 2.0}


def fix(at: dt.datetime) -> dict:
    return {"latitude": 40.82, "longitude": -104.82, "bus_id": "vehicle-1",
            "reported_at": at.isoformat()}


def aged_planning_traffic(now: dt.datetime) -> dict:
    """Road traffic fetched before departure that is now past its 180 s limit."""
    departure = (now + dt.timedelta(minutes=6)).isoformat()
    fetched = (now - dt.timedelta(seconds=200)).isoformat()
    return {
        "state": "conditional", "disposition": "used", "reasonCodes": [],
        "provider": "synthetic", "method": "traffic_aware",
        "phase": "predeparture_forecast", "sourceKind": "fixed_stop",
        "requestedAt": fetched, "fetchedAt": fetched,
        "providerDepartureAt": departure, "departureHypothesisAt": departure,
        "refresh": {"maxAgeSeconds": 180},
    }


class CollectorKeepsRunningTests(unittest.TestCase):
    def run_collector(self, root: Path, live, evaluate, *, cycles: int, entry=None, extra_patches=()):
        """Run the watch collector for ``cycles`` estimator calls; return (exit code, stderr)."""
        api, student, trips = fixtures.WatchRetryTests._context()
        trips[0]["family_stop"]["latitude"] = 40.90   # keep the bus away from the stop
        trips[0]["family_stop"]["longitude"] = -104.90
        api.get_live_bus.side_effect = live
        api.get_trips.return_value = trips
        calls = []

        def counted(sample, selection, acquired, *, now, **kwargs):
            calls.append(now)
            return evaluate(sample, now, len(calls))

        arguments = fixtures.WatchRetryTests._arguments()
        for value in ("--until-arrival", "--post-arrival-minutes", "0"):
            arguments.remove(value)
        # A named direction lets a restarted run recognise its own journey.
        arguments += ["--trip", "from_school", "--journal", str(root / "journal.sqlite"), "--log", str(root / "history.csv"),
                      "--state-file", str(root / "state.json")]
        monotonic = itertools.count(0.0, 0.5)
        stderr = io.StringIO()
        with contextlib.ExitStack() as stack:
            for item in (
                patch.object(tracker, "keychain_get_password", return_value="synthetic"),
                patch.object(tracker, "account_context", return_value=(api, student, trips)),
                patch.object(tracker, "evaluate_route_eta", side_effect=counted),
                patch.object(tracker.Journal, "curb_adjustment", return_value=CURB),
                patch.object(tracker, "watch_deadline_reached",
                             side_effect=lambda *_a, **_k: len(calls) >= cycles),
                patch.object(tracker.time, "monotonic", side_effect=lambda: next(monotonic)),
                patch.object(tracker.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(stderr),
                *extra_patches,
            ):
                stack.enter_context(item)
            result = (entry or tracker.main)(arguments)
        return result, stderr.getvalue()

    def forecasts(self, root: Path):
        database = sqlite3.connect(root / "journal.sqlite")
        try:
            return database.execute(
                "SELECT target_event, prediction_method FROM forecasts "
                "WHERE record_kind='forecast' ORDER BY rowid").fetchall()
        finally:
            database.close()

    def test_fix_after_a_gap_in_the_same_minute_with_aged_traffic_keeps_collecting(self):
        # 2026-11-12 afternoon: a no-fix cycle saved a geofence outlook, then
        # a fix arrived in the same schedule minute after the traffic reading
        # aged. The duplicate geofence outlook was re-read as "limited" and
        # the first curb outlook for that minute stopped the collector.
        now = dt.datetime.now(UTC).replace(microsecond=0)

        def evaluate(sample, at, _call):
            sample["trafficDisposition"] = aged_planning_traffic(at)
            return CandidateEvaluation(
                status="point_forecast", method="route_traffic_conditional",
                reason="history_with_current_road_traffic", evidence_at=at,
                estimate_minutes=10, low_minutes=8, high_minutes=12,
                evidence_status="conditional",
            )

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result, _ = self.run_collector(
                root, [None, fix(now), fix(now + dt.timedelta(seconds=15))], evaluate, cycles=3)
            self.assertEqual(result, 0)
            self.assertNotEqual(read_run_state(root / "state.json").get("exitReason"), "fatal_error")
            self.assertIn(("curb", "route_traffic_conditional"), self.forecasts(root))

    def test_rejected_curb_record_is_logged_and_collection_continues(self):
        now = dt.datetime.now(UTC).replace(microsecond=0)
        real_record = Journal.record_outlook

        def record(journal, outlook, decision):
            if outlook.target_event == "curb":
                raise ValueError("synthetic curb rejection")
            return real_record(journal, outlook, decision)

        def evaluate(_sample, at, _call):
            return CandidateEvaluation(
                status="point_forecast", method="route_history_current", reason="synthetic_current",
                evidence_at=at, fix_at=at, estimate_minutes=10, low_minutes=8, high_minutes=12,
                evidence_status="current", baseline_applicability=True,
            )

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result, stderr = self.run_collector(
                root, itertools.repeat(fix(now)), evaluate, cycles=3,
                extra_patches=(patch.object(Journal, "record_outlook", new=record),))
            self.assertEqual(result, 0)
            self.assertIn("curb outlook not recorded: synthetic curb rejection", stderr)
            self.assertEqual({target for target, _ in self.forecasts(root)}, {"geofence"})
            self.assertEqual(read_run_state(root / "state.json")["samplesLogged"], 3)

    def test_unexpected_error_restarts_the_collector_on_the_same_journey(self):
        now = dt.datetime.now(UTC).replace(microsecond=0)
        journeys = []

        def evaluate(sample, at, call):
            journeys.append(sample.get("journeyId"))
            if call == 2:
                raise RuntimeError("synthetic estimator failure")
            return CandidateEvaluation(
                status="point_forecast", method="route_history_current", reason="synthetic_current",
                evidence_at=at, fix_at=at, estimate_minutes=10, low_minutes=8, high_minutes=12,
                evidence_status="current", baseline_applicability=True,
            )

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result, stderr = self.run_collector(
                root, itertools.repeat(fix(now)), evaluate, cycles=4,
                entry=tracker.main_with_crash_restarts)
            self.assertEqual(result, 0)
            self.assertIn("synthetic estimator failure", stderr)
            self.assertIn("restart 1 of", stderr)
            self.assertEqual(len(journeys), 4)
            self.assertEqual(len(set(journeys)), 1)
            self.assertNotEqual(read_run_state(root / "state.json").get("exitReason"), "fatal_error")

    def test_error_on_every_start_stops_after_the_restart_limit(self):
        now = dt.datetime.now(UTC).replace(microsecond=0)
        starts = []

        def evaluate(_sample, _at, _call):
            starts.append(1)
            raise RuntimeError("synthetic repeated failure")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaisesRegex(RuntimeError, "synthetic repeated failure"):
                self.run_collector(root, itertools.repeat(fix(now)), evaluate, cycles=99,
                                   entry=tracker.main_with_crash_restarts)
            self.assertEqual(len(starts), tracker.CRASH_RESTART_LIMIT + 1)
            self.assertEqual(read_run_state(root / "state.json")["exitReason"], "fatal_error")


if __name__ == "__main__":
    unittest.main()
