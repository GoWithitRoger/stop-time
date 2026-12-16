"""Synthetic observed PM progress, persistence and public projection tests."""
import household_support  # noqa: F401
import datetime as dt
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from stoptime.anchor_events import AnchorEventStore
from stoptime.history import HistoryPoint
from stoptime.journal import Journal
from stoptime.parent import snapshot
from stoptime.route_matching import afternoon_progress_bucket, match_current_route


UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 1, 21, 0, tzinfo=UTC)
DAY = NOW.date().isoformat()
ORIGIN = (40., -90.)
TARGET = (40.1, -90.)
TARGET_ID = "geo:40.1000,-90.0000"
SESSION = ("2026-09-30", "private-route", "fromschool", "private-run", TARGET_ID)


def stamp(at):
    return at.isoformat().replace("+00:00", "Z")


def fixture(index=10, *, now=NOW, coordinates=None):
    coordinates = coordinates or [(40. + i * .005, -90.) for i in range(21)]
    points = tuple(HistoryPoint(
        session_id=SESSION, observed_at=NOW - dt.timedelta(days=1) + dt.timedelta(seconds=i * 30),
        fix_at=NOW - dt.timedelta(days=1) + dt.timedelta(seconds=i * 30),
        route_code=SESSION[1], trip_type="fromschool", latitude=lat, longitude=lon,
        remaining_minutes=(len(coordinates) - 1 - i) / 2,
        traffic_eta_minutes=None, trend_eta_minutes=None,
        origin_latitude=ORIGIN[0], origin_longitude=ORIGIN[1], target_identity=TARGET_ID,
    ) for i, (lat, lon) in enumerate(coordinates))
    sample = {
        "observedAt": stamp(now), "gpsLastUpdate": stamp(now), "gpsAgeSeconds": 0,
        "busLatitude": coordinates[index][0], "busLongitude": coordinates[index][1],
        "originLatitude": ORIGIN[0], "originLongitude": ORIGIN[1],
        "targetLatitude": coordinates[-1][0], "targetLongitude": coordinates[-1][1],
        "_targetIdentity": f"geo:{coordinates[-1][0]:.4f},{coordinates[-1][1]:.4f}",
        "route_label": SESSION[1], "run_label": SESSION[3], "tripType": "fromSchool",
        "telemetryState": "fresh", "identityEvidenceState": "matched",
    }
    target_id = sample["_targetIdentity"]
    session = (*SESSION[:4], target_id)
    points = tuple(replace(point, session_id=session, target_identity=target_id) for point in points)
    match = match_current_route(sample, {session: points}, local_timezone=UTC)
    return sample, match


class RouteProgressBucketTests(unittest.TestCase):
    def test_five_observed_distance_buckets(self):
        for index, bucket in ((2, 0), (6, 1), (10, 2), (14, 3), (18, 4)):
            with self.subTest(index=index):
                sample, match = fixture(index)
                self.assertTrue(match.usable)
                self.assertEqual(afternoon_progress_bucket(sample, match), bucket)

    def test_uses_accepted_index_on_curved_revisiting_route(self):
        coordinates = [ORIGIN, (40., -89.95), (40.05, -89.95), (40.05, -90.),
                       (40.05, -89.95), (40.1, -89.95)]
        sample, match = fixture(4, coordinates=coordinates)
        position = match.positions[0]
        # Both accepted positions have exactly the same physical coordinate.
        # The helper must retain the matcher's ordered occurrence selection.
        early = replace(position, point=position.points[2], index=2)
        late = replace(position, point=position.points[4], index=4)
        earlier = afternoon_progress_bucket(sample, replace(match, positions=(early,)))
        later = afternoon_progress_bucket(sample, replace(match, positions=(late,)))
        self.assertLess(earlier, later)
        self.assertEqual(later, 3)

    def test_route_match_source_fix_keeps_installed_180_second_limit(self):
        from stoptime.route_matching import _fresh_fix
        sample, _ = fixture()
        for age, accepted in ((180, True), (181, False)):
            sample["gpsLastUpdate"] = stamp(NOW - dt.timedelta(seconds=age))
            sample["gpsAgeSeconds"] = age
            parsed, reason = _fresh_fix(sample)
            with self.subTest(age=age):
                self.assertEqual(parsed is not None, accepted)
                self.assertEqual(reason is None, accepted)



    def test_missing_school_prefix_does_not_assume_first_point_is_school(self):
        sample, match = fixture()
        position = match.positions[0]
        position = replace(position, points=position.points[3:], index=position.index - 3)
        self.assertIsNone(afternoon_progress_bucket(sample, replace(match, positions=(position,))))

    def test_school_dwell_is_trimmed_and_endpoints_are_not_lifecycle_claims(self):
        coordinates = [ORIGIN, ORIGIN, ORIGIN] + [(40. + i * .005, -90.) for i in range(1, 21)]
        sample, match = fixture(12, coordinates=coordinates)
        self.assertEqual(afternoon_progress_bucket(sample, match), 2)
        sample, match = fixture(0)
        self.assertIsNone(afternoon_progress_bucket(sample, match))
        sample, match = fixture(20)
        self.assertEqual(afternoon_progress_bucket(sample, match), 4)

    def test_fresh_matching_scope_and_source_fix_are_required(self):
        sample, match = fixture()
        for change in ({"telemetryState": "stale"}, {"identityEvidenceState": "mismatch"},
                       {"assignmentChanged": True}, {"targetChanged": True},
                       {"quarantined": True}, {"invalidTelemetry": True},
                       {"arrivalConfirmed": True}, {"tripType": "toSchool"},
                       {"originLatitude": None}, {"gpsLastUpdate": stamp(NOW - dt.timedelta(seconds=1))}):
            with self.subTest(change=change):
                self.assertIsNone(afternoon_progress_bucket({**sample, **change}, match))
        self.assertIsNone(afternoon_progress_bucket(sample, replace(match, scope=("other", *match.scope[1:]))))

    def test_aged_usable_route_match_cannot_create_new_position(self):
        sample, _ = fixture()
        sample.update(observedAt=stamp(NOW + dt.timedelta(minutes=10)), gpsAgeSeconds=600,
                      telemetryState="stale")
        _, original = fixture()
        match = match_current_route(sample, {SESSION: original.positions[0].points}, local_timezone=UTC)
        self.assertTrue(match.usable)
        self.assertIsNone(afternoon_progress_bucket(sample, match))


class RouteProgressStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = AnchorEventStore(self.root / "observations.sqlite3", initialize=True)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def record(self, sample, match=None, **changes):
        args = dict(service_date=DAY, direction="fromSchool", journey_id="private-journey",
                    assignment_hash="private-assignment", now=dt.datetime.fromisoformat(sample["observedAt"].replace("Z", "+00:00")))
        args.update(changes)
        return self.store.record_sample(sample, current_match=match, **args)

    def read(self, **changes):
        args = dict(service_date=DAY, journey_id="private-journey", assignment_hash="private-assignment", now=NOW)
        args.update(changes)
        return self.store.route_progress(**args)

    def test_original_clock_survives_missing_aged_duplicate_and_older_fixes(self):
        sample, match = fixture(6)
        self.record(sample, match)
        expected = {"bucket": 1, "updatedAt": stamp(NOW)}
        for changes in (
            {"telemetryState": "no_current_fix", "gpsLastUpdate": None},
            {"telemetryState": "stale"},
            {"gpsLastUpdate": stamp(NOW)},
            {"gpsLastUpdate": stamp(NOW - dt.timedelta(seconds=30))},
        ):
            changed, other = fixture(18)
            changed.update(observedAt=stamp(NOW + dt.timedelta(minutes=10)), **changes)
            self.record(changed, other)
            self.assertEqual(self.read(now=NOW + dt.timedelta(minutes=10)), expected)

    def test_unchanged_fresh_fix_cannot_move_after_history_changes(self):
        sample, match = fixture(6)
        self.record(sample, match)
        changed, later = fixture(18)
        self.record(changed, later)
        self.assertEqual(self.read(), {"bucket": 1, "updatedAt": stamp(NOW)})

    def test_unmatched_fix_retains_previous_and_cannot_be_replayed(self):
        sample, match = fixture(6)
        self.record(sample, match)
        changed, later = fixture(18, now=NOW + dt.timedelta(seconds=30))
        self.record(changed)
        self.record(changed, later)
        self.assertEqual(self.read(now=NOW + dt.timedelta(seconds=30)), {"bucket": 1, "updatedAt": stamp(NOW)})
        newest, newest_match = fixture(18, now=NOW + dt.timedelta(seconds=60))
        self.record(newest, newest_match)
        self.assertEqual(self.read(now=NOW + dt.timedelta(seconds=60)), {"bucket": 4, "updatedAt": stamp(NOW + dt.timedelta(seconds=60))})

    def test_newer_fix_in_same_bucket_refreshes_only_its_observation_clock(self):
        sample, match = fixture(6)
        self.record(sample, match)
        later = NOW + dt.timedelta(seconds=30)
        sample, match = fixture(7, now=later)
        self.record(sample, match)
        self.assertEqual(self.read(now=later), {"bucket": 1, "updatedAt": stamp(later)})

    def test_restart_and_elapsed_time_retain_last_observation(self):
        sample, match = fixture(10)
        self.record(sample, match)
        self.store.close()
        self.store = AnchorEventStore(self.root / "observations.sqlite3")
        self.assertEqual(self.read(now=NOW + dt.timedelta(hours=3)), {"bucket": 2, "updatedAt": stamp(NOW)})

    def test_scope_changes_reset_progress_and_other_scope_reads_cannot_see_it(self):
        for changes in ({"journey_id": "new-journey"}, {"assignment_hash": "new-assignment"},
                        {"service_date": "2026-10-02"}):
            with self.subTest(changes=changes):
                sample, match = fixture()
                self.record(sample, match)
                self.assertIsNone(self.read(**changes))
                self.record(sample, None, **changes)
                self.assertIsNone(self.read())
                self.assertIsNone(self.read(**changes))

    def test_explicit_invalidation_clears_prior_progress(self):
        for changes in ({"identityEvidenceState": "mismatch"}, {"telemetryState": "invalid"},
                        {"quarantined": True}, {"assignmentChanged": True}, {"targetChanged": True},
                        {"invalidTelemetry": True}, {"arrivalConfirmed": True}):
            with self.subTest(changes=changes):
                # A fresh scope avoids treating the next setup as a replay.
                self.store.db.execute("DELETE FROM anchor_states")
                sample, match = fixture()
                self.record(sample, match)
                self.record({**sample, **changes})
                self.assertIsNone(self.read())
                self.record(sample, match)
                self.assertIsNone(self.read())

    def test_adjudicated_progress_is_not_projected(self):
        from stoptime.adjudication import JourneyAdjudicationLedger
        sample, match = fixture()
        self.record(sample, match)
        JourneyAdjudicationLedger(self.root / "adjudications.jsonl").append(
            status="invalid", reason="user_confirmed_identity_anomaly", journey_id="private-journey")
        self.assertIsNone(self.read())

    def test_accessor_rejects_invalid_or_extra_public_fields(self):
        sample, match = fixture()
        self.record(sample, match)
        for progress in ({"bucket": True, "updatedAt": stamp(NOW)},
                         {"bucket": 5, "updatedAt": stamp(NOW)},
                         {"bucket": 2.5, "updatedAt": stamp(NOW)},
                         {"bucket": 2, "updatedAt": stamp(NOW), "latitude": 40.},
                         {"bucket": 2, "updatedAt": stamp(NOW + dt.timedelta(seconds=1))},
                         {"bucket": 2, "updatedAt": "2026-09-30T21:00:00Z"}):
            row = self.store.db.execute("SELECT state_json FROM anchor_states").fetchone()
            state = json.loads(row[0])
            state["routeProgress"] = progress
            self.store.db.execute("UPDATE anchor_states SET state_json=?", (json.dumps(state),))
            self.assertIsNone(self.read())

    def test_parent_projects_only_coarse_fields_and_terminal_arrival_wins(self):
        sample, match = fixture()
        self.record(sample, match)
        journal = Journal(self.root / "observations.sqlite3")
        self.addCleanup(journal.close)
        run = dict(direction="fromSchool", serviceDate=DAY, journeyId="private-journey",
                   assignmentTargetHash="private-assignment", arrivalConfirmed=False,
                   phase="tracking", updatedAt=stamp(NOW), lastSuccessfulApiAt=stamp(NOW))
        with patch("stoptime.parent.read_run_state", return_value=run), \
                patch("stoptime.route_acquisition.compute_route_traffic") as traffic, \
                patch("stoptime.demo_source.DemoSource.get_live_bus") as live_read:
            current = snapshot(self.root, NOW)
            self.assertEqual(current["trips"]["fromSchool"]["routeProgress"],
                             {"bucket": 2, "updatedAt": stamp(NOW)})
            self.assertNotIn("routeProgress", current["trips"]["toSchool"])
            public = json.dumps(current)
            for private in ("private-route", "private-run", "private-journey", "private-assignment", "40.1", "-90."):
                self.assertNotIn(private, public)
            aged = snapshot(self.root, NOW + dt.timedelta(minutes=10))
            self.assertEqual(aged["trips"]["fromSchool"]["routeProgress"],
                             current["trips"]["fromSchool"]["routeProgress"])
            run["exitReason"] = "no_service"
            self.assertNotIn("routeProgress", snapshot(self.root, NOW)["trips"]["fromSchool"])
            run.pop("exitReason")
            run["lastTelemetryState"] = "invalid"
            self.assertNotIn("routeProgress", snapshot(self.root, NOW)["trips"]["fromSchool"])
            run.pop("lastTelemetryState")
            journal.record_outcome(NOW, service_date=DAY, direction="fromSchool", journey_id="private-journey",
                                   target_event="geofence", source="gps", identity_evidence_state="matched")
            run["arrivalConfirmed"] = True
            self.assertNotIn("routeProgress", snapshot(self.root, NOW)["trips"]["fromSchool"])
            traffic.assert_not_called()
            live_read.assert_not_called()

    def test_tracker_wrapper_passes_the_existing_match(self):
        from stoptime.tracker import record_anchor_sample
        sample, match = fixture()
        with patch("stoptime.tracker.AnchorEventStore") as store:
            record_anchor_sample(self.root / "observations.sqlite3", sample, service_date=DAY,
                                 direction="fromSchool", journey_id="private-journey",
                                 assignment_hash="private-assignment", current_match=match)
            self.assertIs(store.return_value.record_sample.call_args.kwargs["current_match"], match)


if __name__ == "__main__":
    unittest.main()
