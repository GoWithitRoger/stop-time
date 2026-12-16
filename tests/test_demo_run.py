import household_support  # noqa: F401
import contextlib
import datetime as dt
import io
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stoptime import demo_run, demo_source
from stoptime.demo_clock import virtual_time
from stoptime.demo_source import DayProfile


class VirtualClockTests(unittest.TestCase):
    def test_sleep_moves_the_clock_without_waiting_and_everything_is_restored(self):
        start = dt.datetime(2026, 3, 4, 15, 30, tzinfo=dt.timezone.utc)
        real_sleep = time.sleep
        before = time.monotonic()
        with virtual_time(start):
            time.sleep(90)
            self.assertEqual(dt.datetime.now(dt.timezone.utc), start + dt.timedelta(seconds=90))
            self.assertEqual(time.time(), (start + dt.timedelta(seconds=90)).timestamp())
            # Code that checks types must still accept ordinary datetimes.
            self.assertIsInstance(dt.datetime.now(dt.timezone.utc), dt.datetime)
            self.assertIsInstance(start, dt.datetime)
        self.assertIs(time.sleep, real_sleep)
        self.assertLess(time.monotonic() - before, 5)
        self.assertGreater(dt.datetime.now(dt.timezone.utc).year, 2025)


class DayProfileTests(unittest.TestCase):
    def test_nominal_day_reaches_the_stop_after_fourteen_minutes(self):
        nominal = DayProfile()
        self.assertEqual(demo_source.progress_at(0, nominal), 0.0)
        self.assertLess(demo_source.progress_at(13.9, nominal), 1.0)
        self.assertEqual(demo_source.progress_at(14.0, nominal), 1.0)

    def test_a_longer_dwell_holds_the_bus_in_place_then_delays_arrival(self):
        slow = DayProfile(dwell_seconds=(240.0, 60.0))
        first_stop = demo_source._stop_fractions()[0]
        at_stop = [demo_source.progress_at(minute, slow) for minute in (4.0, 5.0, 6.0, 7.0)]
        self.assertIn(first_stop, at_stop)
        self.assertLess(demo_source.progress_at(14.0, slow), 1.0)
        self.assertEqual(demo_source.progress_at(17.0, slow), 1.0)

    def test_progress_never_goes_backwards(self):
        profile = DayProfile(departure_delay_minutes=2.0, dwell_seconds=(80.0, 45.0), drive_factor=1.1)
        values = [demo_source.progress_at(minute / 4.0, profile) for minute in range(0, 100)]
        self.assertEqual(values, sorted(values))


class ProfileGenerationTests(unittest.TestCase):
    def test_same_seed_gives_the_same_days_and_one_past_outlier(self):
        first = demo_run.make_profiles(9, seed=7)
        self.assertEqual(first, demo_run.make_profiles(9, seed=7))
        self.assertNotEqual(first, demo_run.make_profiles(9, seed=8))
        self.assertEqual(len(first), 10)  # nine past days and today
        outliers = [p for p in first[:-1] if p.drive_factor == 1.15]
        self.assertEqual(len(outliers), 1)
        self.assertLess(first[-1].drive_factor, 1.15)  # today is an ordinary day


class ScoreEstimatesTests(unittest.TestCase):
    def _journal(self, directory):
        path = Path(directory) / "j.sqlite3"
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.executescript(
                "create table outcomes (service_date text, actual_at text);"
                "create table forecasts (service_date text, record_kind text, issued_at text,"
                " estimate_minutes real, lower_minutes real, upper_minutes real,"
                " predicted_arrival_at text, interval_state text);"
            )
            db.execute("insert into outcomes values ('2026-03-04', '2026-03-04T21:45:00+00:00')")
            # Issued 16, 15.5, 14 and 10.5 minutes before the 21:45:00 arrival.
            for issued, minutes, predicted in (
                ("21:29:00", 16.0, "21:45:00"), ("21:29:30", 15.5, "21:45:30"),
                ("21:31:00", 14.0, "21:45:00"), ("21:34:30", 10.0, "21:45:30"),
            ):
                db.execute(
                    "insert into forecasts values ('2026-03-04', 'forecast', ?, ?, ?, ?, ?, 'provisional')",
                    (f"2026-03-04T{issued}+00:00", minutes, minutes - 1, minutes + 1,
                     f"2026-03-04T{predicted}+00:00"),
                )
        return path

    def test_picks_the_last_estimate_at_or_before_each_lead_and_scores_it(self):
        with tempfile.TemporaryDirectory() as directory:
            result = demo_run.score_estimates(self._journal(directory), "2026-03-04")
        leads = result["leads"]
        # 15 minutes before 21:45:00 is 21:30:00: the 21:29:30 estimate, half a minute late.
        self.assertEqual(leads[15]["estimated_arrival"].isoformat(), "2026-03-04T21:45:30+00:00")
        self.assertAlmostEqual(leads[15]["error_minutes"], 0.5)
        self.assertTrue(leads[15]["covered"])
        self.assertAlmostEqual(leads[10]["error_minutes"], 0.5)
        self.assertNotIn(5, leads)  # no estimate was issued near five minutes out

    def test_a_day_without_a_confirmed_arrival_has_no_score(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(demo_run.score_estimates(self._journal(directory), "2026-03-05"))


class DemoReplayTests(unittest.TestCase):
    def test_replay_learns_past_days_then_issues_and_scores_an_estimate_today(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ), \
                contextlib.redirect_stdout(output):
            code = demo_run.main(["--days", "4", "--seed", "3", "--directory", directory])
            journal = Path(directory) / "observations.sqlite3"
            with contextlib.closing(sqlite3.connect(journal)) as db:
                outcomes = db.execute("select count(*) from outcomes").fetchone()[0]
                dates = db.execute(
                    "select count(distinct service_date) from forecasts "
                    "where estimate_minutes is not null"
                ).fetchone()[0]
        text = output.getvalue()
        self.assertEqual(code, 0, text)
        self.assertEqual(outcomes, 5)  # four past days and today, each with a confirmed arrival
        self.assertGreaterEqual(dates, 4)  # estimates start once there is something to learn from
        self.assertIn("Days learned before today: 4", text)
        for lead in (15, 10, 5):
            self.assertRegex(text, rf"\n\s*{lead} minutes\s+\d+:\d\d:\d\d [AP]M")
        self.assertIn("Actual arrival:", text)
        self.assertIn("Family page state after arrival: arrived", text)

    def test_replay_days_are_weekdays_and_two_runs_print_identical_output(self):
        for day in demo_run.school_days_before(demo_run.DEMO_TODAY, 9) + [demo_run.DEMO_TODAY]:
            self.assertLess(day.weekday(), 5, day)
        texts = []
        for _ in range(2):
            output = io.StringIO()
            with mock.patch.dict(os.environ), contextlib.redirect_stdout(output):
                self.assertEqual(demo_run.main(["--days", "4"]), 0)
            texts.append(output.getvalue())
        self.assertEqual(texts[0].encode(), texts[1].encode())
        self.assertIn("2026-10-23", texts[0])  # the Friday before the weekend
        self.assertNotIn("2026-10-24", texts[0])
        self.assertNotIn("2026-10-25", texts[0])

    def test_the_demo_does_not_write_to_the_users_home_folder(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(demo_run.main(["--days", "2"]), 0)
            self.assertEqual(list(Path(home).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
