import household_support  # noqa: F401
import csv
import datetime as dt
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import stoptime.history as history_module
from stoptime.history import HistoryModel, HistoryPoint
from stoptime.route_learning import RouteLearner


class HistoryModelTests(unittest.TestCase):
    @staticmethod
    def _point(
        service_date: str,
        when: dt.datetime,
        *,
        remaining: float,
        run_code: str = "RUN",
        latitude: float = 40.8,
    ) -> HistoryPoint:
        session_id = (service_date, "ROUTE", "fromschool", run_code, "target", f"journey-{service_date}")
        return HistoryPoint(
            session_id=session_id,
            observed_at=when,
            fix_at=when,
            route_code="ROUTE",
            trip_type="fromschool",
            latitude=latitude,
            longitude=-104.8,
            remaining_minutes=remaining,
            traffic_eta_minutes=None,
            trend_eta_minutes=None,
            origin_latitude=None,
            origin_longitude=None,
        )

    @staticmethod
    def _write_rows(path: Path, rows: list[dict[str, str]]) -> None:
        fieldnames = list(dict.fromkeys(key for row in rows for key in row))
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    def test_csv_load_preserves_completed_observation_data_and_constructs_learner(self) -> None:
        rows = []
        for clock, latitude, remaining in (
            ("07:00:00", "40.8000", "20"),
            ("07:10:00", "40.8100", "10"),
            ("07:20:00", "40.8200", "0"),
        ):
            stamp = f"2026-09-10T{clock}-05:00"
            rows.append(
                {
                    "observedAt": stamp,
                    "gpsLastUpdate": stamp,
                    "gpsAgeSeconds": "0",
                    "route_label": "SYNTHETIC-ROUTE",
                    "run_label": "SYNTHETIC-RUN",
                    "tripType": "from_school",
                    "journeyId": "synthetic-journey",
                    "busLatitude": latitude,
                    "busLongitude": "-104.8000",
                    "straightLineMiles": "0" if remaining == "0" else "1.0",
                    "targetLatitude": "40.8200",
                    "targetLongitude": "-104.8000",
                    "targetStopTime": "07:20",
                    "arrivalConfirmed": "true" if remaining == "0" else "false",
                    "trafficEtaMinutes": remaining,
                    "trafficDurationSeconds": "300" if remaining == "10" else "",
                    "trafficProvider": "synthetic-provider" if remaining == "10" else "",
                    "routeStage": "upstream" if remaining != "0" else "arrived",
                    "routeProgressMiles": remaining,
                }
            )
        # A repeated poll shares the last GPS fix; first nonempty provenance is retained.
        duplicate = dict(rows[-1])
        duplicate["observedAt"] = "2026-09-10T07:20:15-05:00"
        duplicate["trafficEtaMinutes"] = ""
        duplicate["trafficProvider"] = ""
        rows.append(duplicate)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.csv"
            self._write_rows(path, rows)
            model = HistoryModel.from_csv(path, history_horizon_days=45)

        self.assertEqual(model.completed_runs, 1)
        self.assertEqual(model.training_points, 3)
        self.assertIsInstance(model.learning, RouteLearner)
        self.assertEqual(model.learning.history_horizon_days, 45)
        self.assertEqual(len(model.learning.points), 3)
        by_remaining = {point.remaining_minutes: point for point in model._points}
        self.assertEqual(set(by_remaining), {0.0, 10.0, 20.0})
        preserved = by_remaining[10.0]
        self.assertEqual(preserved.traffic_duration_seconds, 300.0)
        self.assertEqual(preserved.traffic_provider, "synthetic-provider")
        self.assertEqual(preserved.route_stage, "upstream")
        self.assertEqual(preserved.route_progress_miles, 10.0)

    def test_history_summaries_are_coordinate_free_and_timing_uses_local_clock(self) -> None:
        points = []
        for day, arrival in (
            ("2026-09-01", dt.datetime(2026, 9, 1, 23, 55, tzinfo=dt.timezone.utc)),
            ("2026-09-02", dt.datetime(2026, 9, 2, 0, 5, tzinfo=dt.timezone.utc)),
        ):
            points.extend(
                [
                    self._point(day, arrival - dt.timedelta(minutes=10), remaining=10),
                    self._point(day, arrival, remaining=0),
                    self._point(day, arrival, remaining=0, latitude=40.81),
                ]
            )
        model = HistoryModel(points, completed_runs=2)

        summaries = model.journey_summaries()
        self.assertEqual(len(summaries), 2)
        self.assertEqual(summaries[0]["distinctGpsFixes"], 2)
        self.assertEqual(summaries[0]["observedDurationMinutes"], 10.0)
        self.assertNotIn("latitude", summaries[0])
        self.assertNotIn("longitude", summaries[0])
        profile = model.route_timing_profiles(local_timezone=ZoneInfo("America/Chicago"))[0]
        self.assertEqual(profile["journeys"], 2)
        self.assertEqual(profile["typicalArrivalTime"], "19:00")
        self.assertEqual(profile["evidenceState"], "insufficient")

    def test_history_load_rejects_symlink_and_fifo_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target.csv"
            target.write_text("observedAt,busLatitude,busLongitude\n", encoding="utf-8")
            link = root / "history-link.csv"
            link.symlink_to(target)
            with self.assertRaisesRegex(OSError, "safe regular file"):
                HistoryModel.from_csv(link)

            fifo = root / "history-fifo.csv"
            os.mkfifo(fifo, mode=0o600)
            with self.assertRaisesRegex(OSError, "safe regular file"):
                HistoryModel.from_csv(fifo)
            self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))

    def test_history_load_takes_a_shared_file_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.csv"
            path.write_text("observedAt,busLatitude,busLongitude\n", encoding="utf-8")
            with patch.object(history_module.fcntl, "flock") as flock:
                HistoryModel.from_csv(path)
        flock.assert_called_once_with(unittest.mock.ANY, history_module.fcntl.LOCK_SH)

    def test_post_arrival_tail_rows_are_excluded(self) -> None:
        rows = [
            {
                "observedAt": f"2026-09-10T07:20:{second:02d}+00:00",
                "gpsLastUpdate": f"2026-09-10T07:20:{second:02d}+00:00",
                "gpsAgeSeconds": "0",
                "route_label": "ROUTE",
                "run_label": "RUN",
                "tripType": "from_school",
                "busLatitude": "40.8200",
                "busLongitude": "-104.8200",
                "straightLineMiles": "0.05",
                "targetLatitude": "40.8200",
                "targetLongitude": "-104.8200",
                "targetStopTime": "07:00",
                "arrivalConfirmed": "false",
                "collectionPhase": "post_arrival_tail",
            }
            for second in (0, 15)
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tail.csv"
            self._write_rows(path, rows)
            model = HistoryModel.from_csv(path)
        self.assertEqual(model.completed_runs, 0)
        self.assertEqual(model.training_points, 0)

    @staticmethod
    def _completed_journey_rows(*, modern: bool = True) -> list[dict[str, str]]:
        rows = []
        for clock, latitude, remaining in (
            ("07:00:00", "40.8000", "20"),
            ("07:10:00", "40.8100", "10"),
            ("07:20:00", "40.8200", "0"),
        ):
            stamp = f"2026-09-10T{clock}-05:00"
            row = {
                "observedAt": stamp,
                "gpsLastUpdate": stamp,
                "gpsAgeSeconds": "0",
                "route_label": "SYNTHETIC-ROUTE",
                "run_label": "SYNTHETIC-RUN",
                "tripType": "from_school",
                "journeyId": "synthetic-journey",
                "busLatitude": latitude,
                "busLongitude": "-104.8000",
                "straightLineMiles": "0" if remaining == "0" else "1.0",
                "targetLatitude": "40.8200",
                "targetLongitude": "-104.8000",
                "targetStopTime": "07:20",
                "arrivalConfirmed": "true" if remaining == "0" else "false",
            }
            if modern:
                row["identityEvidenceState"] = "matched"
            rows.append(row)
        return rows

    def test_modern_identity_and_lifecycle_failures_exclude_entire_journey(self) -> None:
        cases = (
            ("mismatch", {"identityEvidenceState": "mismatch"}),
            ("missing", {"identityEvidenceState": "missing"}),
            ("blank", {"identityEvidenceState": ""}),
            ("quarantined", {"quarantined": "true"}),
            ("assignment changed", {"assignmentChanged": "true"}),
            ("target changed", {"targetChanged": "true"}),
            ("invalid telemetry", {"invalidTelemetry": "true"}),
        )
        for label, failure in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                rows = self._completed_journey_rows()
                rows[1].update(failure)
                path = Path(directory) / "history.csv"
                self._write_rows(path, rows)
                model = HistoryModel.from_csv(path)

                self.assertEqual(model.completed_runs, 0)
                self.assertEqual(model.training_points, 0)

    def test_legacy_rows_without_identity_or_lifecycle_columns_remain_eligible(self) -> None:
        # Compatibility eligibility for old CSVs does not verify their identity.
        rows = self._completed_journey_rows(modern=False)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-history.csv"
            self._write_rows(path, rows)
            model = HistoryModel.from_csv(path)

        self.assertEqual(model.completed_runs, 1)
        self.assertEqual(model.training_points, 3)

    def test_blank_legacy_shaped_row_cannot_bridge_matched_rows(self) -> None:
        rows = self._completed_journey_rows()
        for row in rows:
            row["journeyId"] = ""
            row["predictionState"] = ""
        rows[1]["identityEvidenceState"] = ""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mixed-history.csv"
            self._write_rows(path, rows)
            model = HistoryModel.from_csv(path)

        self.assertEqual(model.completed_runs, 0)
        self.assertEqual(model.training_points, 0)

    def test_identity_failure_blocks_same_journey_across_target_change(self) -> None:
        rows = self._completed_journey_rows()
        rows[1].update(identityEvidenceState="mismatch", targetLatitude="41.0000")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "changed-target-history.csv"
            self._write_rows(path, rows)
            model = HistoryModel.from_csv(path)

        self.assertEqual(model.completed_runs, 0)
        self.assertEqual(model.training_points, 0)

    def test_migrated_header_blank_legacy_identity_and_modern_identity_fail_closed(self) -> None:
        # A migrated header may contain modern columns whose values are blank
        # in old records; those records remain eligible only as unverified legacy evidence.
        with self.subTest(kind="legacy blank columns"), tempfile.TemporaryDirectory() as directory:
            rows = self._completed_journey_rows(modern=False)
            for row in rows:
                row.update(identityEvidenceState="", journeyId="", predictionState="")
            path = Path(directory) / "migrated-history.csv"
            self._write_rows(path, rows)
            model = HistoryModel.from_csv(path)
            self.assertEqual(model.completed_runs, 1)
            self.assertEqual(model.training_points, 3)

        for label, modern_field in (
            ("journey id", "journeyId"),
            ("prediction state", "predictionState"),
        ):
            with self.subTest(kind=label), tempfile.TemporaryDirectory() as directory:
                rows = self._completed_journey_rows(modern=False)
                for row in rows:
                    row.update(identityEvidenceState="", journeyId="", predictionState="")
                for row in rows:
                    row[modern_field] = "synthetic-modern-evidence"
                path = Path(directory) / "migrated-history.csv"
                self._write_rows(path, rows)
                model = HistoryModel.from_csv(path)
                self.assertEqual(model.completed_runs, 0)
                self.assertEqual(model.training_points, 0)

    def test_dwell_geometry_requires_separate_entry_fixes_and_advancing_exit_fixes(self) -> None:
        model = HistoryModel([], 0)
        stop = {"latitude": 40.8000, "longitude": -104.8000}
        first = "2026-09-08T16:00:00+00:00"
        single_entry = model.dwell_geometry(
            [{"observedAt": first, "gpsLastUpdate": first,
              "busLatitude": 40.8000, "busLongitude": -104.8000, "gpsAgeSeconds": 0}],
            stop,
        )
        self.assertEqual(single_entry.state, "candidate")
        confirmed = model.dwell_geometry(
            [
                {"observedAt": first, "gpsLastUpdate": first,
                 "busLatitude": 40.8000, "busLongitude": -104.8000, "gpsAgeSeconds": 0},
                {"observedAt": "2026-09-08T16:00:30+00:00",
                 "gpsLastUpdate": "2026-09-08T16:00:30+00:00",
                 "busLatitude": 40.8001, "busLongitude": -104.8000, "gpsAgeSeconds": 0},
            ],
            stop,
        )
        self.assertEqual(confirmed.state, "inside")

        prior = {
            "state": "inside",
            "episodeCenterLatitude": 40.8000,
            "episodeCenterLongitude": -104.8000,
        }
        one_exit = model.dwell_geometry(
            [{"observedAt": "2026-09-08T16:02:00+00:00",
              "gpsLastUpdate": "2026-09-08T16:02:00+00:00",
              "busLatitude": 40.8020, "busLongitude": -104.8000,
              "routeProgressMiles": 1.0, "gpsAgeSeconds": 0}],
            stop,
            previous_state=prior,
        )
        self.assertEqual(one_exit.state, "inside")
        self.assertFalse(one_exit.departure_confirmed)
        two_exits = model.dwell_geometry(
            [
                {"observedAt": "2026-09-08T16:02:00+00:00",
                 "gpsLastUpdate": "2026-09-08T16:02:00+00:00",
                 "busLatitude": 40.8020, "busLongitude": -104.8000,
                 "routeProgressMiles": 1.0, "gpsAgeSeconds": 0},
                {"observedAt": "2026-09-08T16:02:30+00:00",
                 "gpsLastUpdate": "2026-09-08T16:02:30+00:00",
                 "busLatitude": 40.8025, "busLongitude": -104.8000,
                 "routeProgressMiles": 1.03, "gpsAgeSeconds": 0},
            ],
            stop,
            previous_state=prior,
        )
        self.assertEqual(two_exits.state, "outside")
        self.assertTrue(two_exits.departure_confirmed)
        self.assertEqual(two_exits.reason, "two_advancing_outside_fixes")

    def test_dwell_geometry_does_not_confirm_departure_on_route_mismatch(self) -> None:
        model = HistoryModel([], 0)
        prior = {
            "state": "inside",
            "episodeCenterLatitude": 40.8000,
            "episodeCenterLongitude": -104.8000,
        }
        base = dt.datetime(2026, 9, 8, 16, 2, tzinfo=dt.timezone.utc)
        observations = []
        for seconds, progress, compatible in (
            (0, 1.0, True),
            (30, None, False),
            (60, 1.03, True),
        ):
            stamp = base + dt.timedelta(seconds=seconds)
            observations.append(
                {
                    "observedAt": stamp.isoformat(),
                    "gpsLastUpdate": stamp.isoformat(),
                    "busLatitude": 40.8020 + seconds / 100000,
                    "busLongitude": -104.8000,
                    "gpsAgeSeconds": 0,
                    "routeProgressMiles": progress,
                    "routeProgressCompatible": compatible,
                }
            )
        result = model.dwell_geometry(
            observations,
            {"latitude": 40.8000, "longitude": -104.8000},
            previous_state=prior,
        )
        self.assertFalse(result.departure_confirmed)
        self.assertEqual(result.reason, "route_progress_incompatible")


    def test_dwell_geometry_holds_a_stop_episode_in_the_annulus(self) -> None:
        model = HistoryModel([], 0)
        stop = {"latitude": 40.8000, "longitude": -104.8000}
        observations = []
        for seconds, latitude in ((0, 40.8000), (30, 40.8001), (60, 40.8007)):
            stamp = dt.datetime(2026, 9, 8, 16, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)
            observations.append({
                "observedAt": stamp.isoformat(), "gpsLastUpdate": stamp.isoformat(),
                "busLatitude": latitude, "busLongitude": -104.8000, "gpsAgeSeconds": 0,
            })
        result = model.dwell_geometry(observations, stop)
        self.assertEqual(result.state, "inside")
        self.assertFalse(result.departure_confirmed)
        self.assertEqual(result.reason, "annulus_hold")

    def test_dwell_geometry_releases_unresolved_motion_without_confirming_departure(self) -> None:
        model = HistoryModel([], 0)
        base = dt.datetime(2026, 9, 8, 16, 2, tzinfo=dt.timezone.utc)
        prior = {"state": "inside", "episodeCenterLatitude": 40.8000,
                 "episodeCenterLongitude": -104.8000}
        def fixes(second_latitude: float):
            return [
                {"observedAt": (base + dt.timedelta(seconds=second)).isoformat(),
                 "gpsLastUpdate": (base + dt.timedelta(seconds=second)).isoformat(),
                 "busLatitude": latitude, "busLongitude": -104.8000, "gpsAgeSeconds": 0}
                for second, latitude in ((0, 40.8020), (30, second_latitude))
            ]
        stop = {"latitude": 40.8000, "longitude": -104.8000}
        stationary = model.dwell_geometry(fixes(40.80201), stop, previous_state=prior)
        moving = model.dwell_geometry(fixes(40.8025), stop, previous_state=prior)
        self.assertEqual(stationary.state, "inside")
        self.assertFalse(stationary.departure_confirmed)
        self.assertEqual(moving.state, "outside")
        self.assertFalse(moving.departure_confirmed)
        self.assertEqual(moving.reason, "outside_direction_unresolved")

    def test_dwell_geometry_tolerates_neutral_progress_but_resets_on_annulus_return(self) -> None:
        model = HistoryModel([], 0)
        base = dt.datetime(2026, 9, 8, 16, 2, tzinfo=dt.timezone.utc)
        prior = {"state": "inside", "episodeCenterLatitude": 40.8000,
                 "episodeCenterLongitude": -104.8000}
        def fix(second: int, latitude: float, progress):
            stamp = base + dt.timedelta(seconds=second)
            return {"observedAt": stamp.isoformat(), "gpsLastUpdate": stamp.isoformat(),
                    "busLatitude": latitude, "busLongitude": -104.8000, "gpsAgeSeconds": 0,
                    "routeProgressMiles": progress}
        stop = {"latitude": 40.8000, "longitude": -104.8000}
        neutral = model.dwell_geometry(
            [fix(0, 40.8020, 1.0), fix(30, 40.8022, None), fix(60, 40.8025, 1.03)],
            stop, previous_state=prior,
        )
        annulus_return = model.dwell_geometry(
            [fix(0, 40.8020, 1.0), fix(30, 40.8007, None), fix(60, 40.8025, 1.03)],
            stop, previous_state=prior,
        )
        self.assertTrue(neutral.departure_confirmed)
        self.assertFalse(annulus_return.departure_confirmed)
        self.assertEqual(annulus_return.reason, "annulus_hold")

    def test_dwell_geometry_rejects_reversed_progress_and_stale_gaps(self) -> None:
        model = HistoryModel([], 0)
        base = dt.datetime(2026, 9, 8, 16, 2, tzinfo=dt.timezone.utc)
        prior = {"state": "inside", "episodeCenterLatitude": 40.8000,
                 "episodeCenterLongitude": -104.8000}
        def fix(second: int, progress, *, age: int = 0, compatible=None):
            observed = base + dt.timedelta(seconds=second)
            fixed = observed - dt.timedelta(seconds=age)
            return {"observedAt": observed.isoformat(), "gpsLastUpdate": fixed.isoformat(),
                    "busLatitude": 40.8020 + second / 100000, "busLongitude": -104.8000,
                    "gpsAgeSeconds": age, "routeProgressMiles": progress,
                    "routeProgressCompatible": compatible}
        stop = {"latitude": 40.8000, "longitude": -104.8000}
        reversed_pair = model.dwell_geometry(
            [fix(0, 1.03), fix(30, 1.0)], stop, previous_state=prior,
        )
        stale_gap = model.dwell_geometry(
            [fix(0, 1.0), fix(150, None, age=130), fix(160, 1.03)],
            stop, previous_state=prior,
        )
        incompatible = model.dwell_geometry(
            [fix(0, 1.0), fix(30, None, compatible=False), fix(60, 1.03)],
            stop, previous_state=prior,
        )
        self.assertFalse(reversed_pair.departure_confirmed)
        self.assertEqual(reversed_pair.reason, "route_progress_reversal")
        self.assertFalse(stale_gap.departure_confirmed)
        self.assertFalse(incompatible.departure_confirmed)
        self.assertEqual(incompatible.reason, "route_progress_incompatible")


if __name__ == "__main__":
    unittest.main()
