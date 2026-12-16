import household_support  # noqa: F401
import datetime as dt
import csv
import concurrent.futures
import contextlib
import io
import itertools
import json
import os
import socket
import stat
import sqlite3
import tempfile
import urllib.error
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import stoptime.tracker as tracker
import stoptime.credentials as credentials
import stoptime.http_json as http_json_module
from stoptime.errors import DataSourceError, is_retryable_source_error
import stoptime.dashboard as dashboard_module
import stoptime.journal as journal_module
from stoptime.journal import Journal
from stoptime.forecasting import IssueDecision, OutlookResult
from stoptime.history import CandidateEvaluation
from stoptime.run_state import CollectorRunState, read_run_state
from stoptime.run_state import CollectorLease
from stoptime.remaining_journey import CurrentProgress
from stoptime.route_traffic import RouteLegEvidence, RouteTrafficEvidence
from stoptime.storage import migrate_history_schema


class RuntimeIntegrationContractTests(unittest.TestCase):


    def test_empty_catch_up_journal_is_no_data_not_completed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            journal = Journal(Path(temp_dir) / "empty.sqlite3")
            try:
                self.assertEqual(
                    tracker._catch_up_lifecycle_status(
                        journal, "2026-09-22", "toSchool"
                    ),
                    "no_data",
                )
            finally:
                journal.close()


    def test_transition_recording_calls_journal_once_across_duplicate_inputs(self) -> None:
        journal = MagicMock()
        journal.record_transition_outcome.return_value = "outcome-1"
        state = {"geofenceRecorded": False}
        kwargs = dict(
            service_date="2026-09-22", direction="fromSchool",
            target_event="geofence", journey_id="journey-synthetic",
            transition_state=state,
        )
        self.assertEqual(tracker.record_transition_outcome_once(journal, "2026-09-22T12:00:00+00:00", **kwargs), "outcome-1")
        self.assertIsNone(tracker.record_transition_outcome_once(journal, "2026-09-22T12:00:15+00:00", **kwargs))
        self.assertEqual(journal.record_transition_outcome.call_count, 1)
        restarted_state = {"geofenceRecorded": True}
        self.assertIsNone(tracker.record_transition_outcome_once(journal, "2026-09-22T12:00:30+00:00", **dict(kwargs, transition_state=restarted_state)))
        self.assertEqual(journal.record_transition_outcome.call_count, 1)


class RawTrafficHistoryTests(unittest.TestCase):
    now = dt.datetime(2026, 9, 22, 12, 20, tzinfo=dt.timezone.utc)
    target = "synthetic-target"

    @classmethod
    def _evidence(cls, *, fixed_origin=False, ordered=False, target=None):
        ids = ("source", "intermediate", "target") if ordered else ("source", "target")
        coordinates = ((40.80, -104.80), (40.81, -104.81), (40.82, -104.82))
        if not ordered:
            coordinates = (coordinates[0], coordinates[-1])
        return RouteTrafficEvidence(
            journey_id="synthetic-journey",
            target_id=tracker.target_identity_hash(target or cls.target),
            route_id="synthetic-route",
            origin_kind="fixed_stop" if fixed_origin else "current_fix",
            observed_gps_at=None if fixed_origin else cls.now - dt.timedelta(seconds=10),
            requested_at=cls.now,
            fetched_at=cls.now + dt.timedelta(seconds=2),
            departure_hypothesis_at=cls.now - dt.timedelta(minutes=5),
            provider_departure_at=cls.now,
            provider_departure_explicit=False,
            waypoint_ids=ids,
            waypoint_coordinates=coordinates,
            legs=tuple(
                RouteLegEvidence(f"{a}->{b}", a, b, 600 / (len(ids) - 1), 3218.688 / (len(ids) - 1))
                for a, b in zip(ids, ids[1:])
            ),
            duration_seconds=600,
            distance_meters=3218.688,
        )

    def test_cached_projected_request_preserves_original_raw_history(self) -> None:
        evidence = self._evidence()
        current_fix = self.now + dt.timedelta(seconds=60)
        progress = CurrentProgress(
            current_fix, 0, evidence.route_id, evidence.journey_id, evidence.target_id,
            provider_leg_index=0, provider_leg_fraction=0.75,
            provider_match_state="validated_projection",
        )
        acquired = tracker.RouteTrafficResult(evidence, progress, False, "cached", None)
        sample = {
            "_targetIdentity": self.target,
            "gpsLastUpdate": current_fix.isoformat(),
            "busLatitude": 40.815, "busLongitude": -104.815,
            "trafficProjectedRemainingSeconds": 150,
            "trafficProjectionAgeSeconds": 70,
        }
        tracker.capture_route_traffic_history(sample, acquired, now=current_fix)
        expected = {
            "trafficDurationSeconds": 600.0,
            "trafficEtaMinutes": 10.0,
            "trafficRoadMiles": 2.0,
            "trafficRequestDepartureAt": evidence.provider_departure_at.isoformat(),
            "trafficFetchedAt": evidence.fetched_at.isoformat(),
            "trafficSourceFixAt": evidence.observed_gps_at.isoformat(),
            "trafficSourceLatitude": 40.80, "trafficSourceLongitude": -104.80,
            "trafficProvider": "google_routes",
            "trafficMethod": "traffic_aware",
            "trafficDestinationIdentity": self.target,
        }
        self.assertEqual({key: sample[key] for key in expected}, expected)
        self.assertEqual(sample["trafficAgeSeconds"], 58)
        self.assertEqual(sample["trafficProjectedRemainingSeconds"], 150)
        self.assertNotEqual(sample["trafficRequestDepartureAt"], evidence.departure_hypothesis_at.isoformat())
        tracker.capture_route_traffic_history(sample, acquired, now=current_fix + dt.timedelta(seconds=30))
        self.assertEqual({key: sample[key] for key in expected}, expected)
        self.assertEqual(sample["trafficAgeSeconds"], 88)
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            tracker.append_csv(path, sample)
            with path.open(newline="", encoding="utf-8") as handle:
                row = next(csv.DictReader(handle))
        self.assertEqual(row["trafficDurationSeconds"], "600.0")
        self.assertEqual(row["trafficSourceFixAt"], evidence.observed_gps_at.isoformat())
        self.assertNotIn("trafficProjectedRemainingSeconds", row)
        self.assertNotIn("trafficProjectionAgeSeconds", row)

    def test_fixed_origin_preserves_provider_clock_without_claiming_gps(self) -> None:
        evidence = self._evidence(fixed_origin=True)
        sample = {
            "_targetIdentity": self.target,
            "gpsLastUpdate": self.now.isoformat(),
            "busLatitude": 40.81, "busLongitude": -104.81,
        }
        tracker.capture_route_traffic_history(
            sample, tracker.RouteTrafficResult(evidence, None, True, "traffic_received", self.now),
            now=self.now + dt.timedelta(seconds=2),
        )
        self.assertEqual(sample["trafficMethod"], "traffic_aware_fixed_origin")
        self.assertIsNone(sample["trafficSourceFixAt"])
        self.assertEqual(sample["trafficSourceLatitude"], 40.80)
        self.assertEqual(sample["trafficSourceLongitude"], -104.80)
        self.assertEqual(sample["trafficRequestDepartureAt"], self.now.isoformat())
        self.assertEqual(sample["trafficFetchedAt"], evidence.fetched_at.isoformat())
        self.assertEqual(sample["trafficRoadMiles"], 2.0)

    def test_ordered_requests_cannot_masquerade_as_direct_history(self) -> None:
        for fixed_origin in (False, True):
            with self.subTest(fixed_origin=fixed_origin):
                evidence = self._evidence(fixed_origin=fixed_origin, ordered=True)
                sample = {"_targetIdentity": self.target}
                tracker.capture_route_traffic_history(
                    sample, tracker.RouteTrafficResult(evidence, None, True, "traffic_received", None),
                    now=evidence.fetched_at,
                )
                self.assertEqual(sample["trafficMethod"], "ordered_route_traffic_aware")
                self.assertEqual(sample["trafficDurationSeconds"], 600)
                self.assertEqual(sample["trafficSourceFixAt"] is None, fixed_origin)

    def test_destination_change_does_not_relabel_old_request(self) -> None:
        evidence = self._evidence()
        sample = {"_targetIdentity": "another-target"}
        tracker.capture_route_traffic_history(
            sample, tracker.RouteTrafficResult(evidence, None, False, "cached", None),
            now=evidence.fetched_at,
        )
        self.assertEqual(sample["trafficDestinationIdentity"], evidence.target_id)
        self.assertNotEqual(sample["trafficDestinationIdentity"], sample["_targetIdentity"])

    def test_missing_traffic_does_not_invent_raw_evidence(self) -> None:
        sample = tracker.build_sample({}, {})
        original = dict(sample)
        tracker.capture_route_traffic_history(
            sample, tracker.RouteTrafficResult(None, None, False, "traffic_unavailable", None),
            now=self.now,
        )
        self.assertEqual(sample, original)

    def test_both_acquisition_paths_capture_before_telemetry_and_live_csv(self) -> None:
        for has_live in (False, True):
            with self.subTest(has_live=has_live), tempfile.TemporaryDirectory() as temp_dir:
                api, student, trips = WatchRetryTests._context()
                if not has_live:
                    api.get_live_bus.side_effect = None
                    api.get_live_bus.return_value = None
                target = tracker.build_sample(trips[0], {})["_targetIdentity"]
                evidence = self._evidence(fixed_origin=not has_live, target=target)
                acquired = tracker.RouteTrafficResult(evidence, None, True, "traffic_received", None)
                checked_samples = []
                canonical_telemetry = tracker.canonical_telemetry

                def check_telemetry(sample, **kwargs):
                    self.assertEqual(sample["trafficDurationSeconds"], evidence.duration_seconds)
                    self.assertEqual(sample["trafficDestinationIdentity"], target)
                    self.assertEqual(sample["trafficFetchedAt"], evidence.fetched_at.isoformat())
                    self.assertEqual(sample["trafficSourceFixAt"] is None, not has_live)
                    checked_samples.append(dict(sample))
                    return canonical_telemetry(sample, **kwargs)

                root = Path(temp_dir)
                with patch.object(
                    tracker, "keychain_get_password", return_value="synthetic-password"
                ), patch.object(
                    tracker, "account_context", return_value=(api, student, trips)
                ), patch.object(
                    tracker.RouteTrafficController, "acquire", return_value=acquired
                ) as acquire, patch.object(
                    tracker, "canonical_telemetry", side_effect=check_telemetry
                ), patch.object(
                    tracker, "evaluate_route_eta", return_value=CandidateEvaluation(
                        status="insufficient_evidence", method="insufficient_evidence",
                        reason="synthetic", evidence_at=None, fix_at=None,
                        evidence_status="unavailable", baseline_applicability=False,
                    ),
                ), redirect_stdout(io.StringIO()):
                    result = tracker.main([
                        "--email", "parent@example.test", "--student", "Synthetic",
                        "--trip", "SYNTHETIC-ROUTE", "--refresh-eta", "--json",
                        "--journal", str(root / "journal.sqlite"),
                        "--log", str(root / "history.csv"),
                    ])
                self.assertEqual(result, 0)
                acquire.assert_called_once()
                self.assertEqual(len(checked_samples), 1)
                if has_live:
                    with (root / "history.csv").open(newline="", encoding="utf-8") as handle:
                        row = next(csv.DictReader(handle))
                    self.assertEqual(row["trafficDurationSeconds"], "600.0")
                    self.assertEqual(row["trafficMethod"], "traffic_aware")


class SourceErrorTests(unittest.TestCase):
    def test_http_timeout_is_sanitized_as_retryable_network_error(self) -> None:
        opener = MagicMock()
        opener.open.side_effect = socket.timeout("read timed out")

        with patch.object(http_json_module, "build_opener", return_value=opener):
            with self.assertRaises(http_json_module.HttpJsonError) as raised:
                http_json_module.http_json("https://source.example.test/api/test")

        self.assertIsNone(raised.exception.status)
        self.assertIn("Network timeout", str(raised.exception))
        self.assertTrue(is_retryable_source_error(raised.exception))

    def test_retryable_source_error_classification(self) -> None:
        for status in (None, 408, 425, 429, 500, 503):
            with self.subTest(status=status):
                self.assertTrue(
                    is_retryable_source_error(DataSourceError("synthetic failure", status))
                )
        for status in (400, 401, 403, 404):
            with self.subTest(status=status):
                self.assertFalse(
                    is_retryable_source_error(DataSourceError("synthetic failure", status))
                )

    def test_payload_message_is_used_without_exposing_the_body(self) -> None:
        error = urllib.error.HTTPError(
            "https://source.example.test/api/test", 503, "unavailable", {},
            io.BytesIO(b'{"message": "Try again later", "token": "must-not-propagate"}'),
        )
        opener = MagicMock()
        opener.open.side_effect = error
        with patch.object(http_json_module, "build_opener", return_value=opener):
            with self.assertRaises(http_json_module.HttpJsonError) as raised:
                http_json_module.http_json("https://source.example.test/api/test")
        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(str(raised.exception), "Try again later")
        self.assertNotIn("must-not-propagate", str(raised.exception))


class WatchRetryTests(unittest.TestCase):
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

    def test_collector_persists_public_geofence_outlook_and_receipt(self) -> None:
        api, student, trips = self._context()
        trips[0]["family_stop"]["latitude"] = 40.90
        trips[0]["family_stop"]["longitude"] = -104.90
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

        def live_fixes():
            while True:
                yield {
                    "latitude": 40.82, "longitude": -104.82,
                    "bus_id": "vehicle-1",
                    "reported_at": now.isoformat(),
                }

        api.get_live_bus.side_effect = live_fixes()
        evaluation_index = []

        def evaluate(_sample, _selection, _acquired, *, now, **_kwargs):
            evaluation_index.append(now)
            return CandidateEvaluation(
                status="point_forecast", method="route_history_current",
                reason="synthetic_current", evidence_at=now, fix_at=now,
                estimate_minutes=10, low_minutes=8, high_minutes=12,
                evidence_status="current", baseline_applicability=True,
            )

        def alert_observation(*_args, **_kwargs):
            return {"alertCodes": "synthetic_alert", "newAlertCodes": "synthetic_alert"}

        observe = MagicMock(side_effect=alert_observation)
        monotonic = itertools.count(0.0, 0.5)
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            journal_path = root / "journal.sqlite"
            output = io.StringIO()
            with patch.object(tracker, "keychain_get_password", return_value="synthetic-password"), \
                    patch.object(tracker, "account_context", return_value=(api, student, trips)), \
                    patch.object(tracker, "evaluate_route_eta", side_effect=evaluate), \
                    patch.object(tracker.RouteMonitor, "observe", new=observe), \
                    patch.object(tracker.Journal, "curb_adjustment",
                                 return_value={"days": 3, "median": 2.0, "low": 2.0, "high": 2.0}), \
                    patch.object(tracker, "watch_deadline_reached",
                                 side_effect=lambda *_args, **_kwargs: observe.call_count >= 3), \
                    patch.object(tracker.time, "monotonic", side_effect=lambda: next(monotonic)), \
                    patch.object(tracker.time, "sleep"), redirect_stdout(output):
                arguments = self._arguments()
                for value in ("--until-arrival", "--post-arrival-minutes", "0"):
                    arguments.remove(value)
                result = tracker.main(arguments + [
                    "--journal", str(journal_path), "--log", str(root / "history.csv"),
                    "--state-file", str(root / "state.json"),
                ])
            state = json.loads((root / "state.json").read_text(encoding="utf-8"))

            database = sqlite3.connect(journal_path)
            try:
                rows = database.execute(
                    "SELECT id, target_event, opportunity_key, trigger_causes_json, provenance_json, source_forecast_id "
                    "FROM forecasts WHERE record_kind='forecast' ORDER BY rowid"
                ).fetchall()
                lifecycle = database.execute(
                    "SELECT metadata_json FROM operational_events WHERE event_type='collection_started' "
                    "ORDER BY rowid LIMIT 1"
                ).fetchone()
            finally:
                database.close()
            evidence_journal = Journal(journal_path, read_only=True)
            try:
                evidence = evidence_journal.prediction_evidence(
                    as_of=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=2)
                )
            finally:
                evidence_journal.close()

        self.assertEqual(result, 0, output.getvalue())
        self.assertEqual(len(evaluation_index), 3)
        self.assertEqual(len(rows), 4)
        self.assertEqual(len(evidence["attempts"]), 6)
        self.assertEqual([attempt["scope"]["targetEvent"] for attempt in evidence["attempts"]],
                         ["geofence", "curb"] * 3)
        self.assertTrue(all(attempt["persistence"]["state"] in {
            "persisted_after_attempt", "suppressed"
        } and attempt["persistence"]["receiptId"] for attempt in evidence["attempts"]))
        forecast_keys = {row[2] for row in rows}
        for geofence_attempt, curb_attempt in zip(evidence["attempts"][::2], evidence["attempts"][1::2]):
            geofence_key = geofence_attempt["outlook"]["trigger"]["opportunityKey"]
            curb_key = curb_attempt["outlook"]["trigger"]["opportunityKey"]
            self.assertEqual(curb_key, geofence_key.replace(":geofence:", ":curb:", 1))
            self.assertIn(geofence_key, forecast_keys)
            self.assertIn(curb_key, forecast_keys)
        self.assertIn("targetIdentityHash", json.loads(lifecycle[0]))
        self.assertEqual({snapshot["kind"] for snapshot in evidence["snapshots"]},
                         {"inputs", "history", "runtime", "config"})
        original_outlook = evidence["attempts"][0]["outlook"]
        self.assertNotIn("distanceMiles", original_outlook["provenance"].get("gps", {}))
        self.assertNotIn("targetClock", original_outlook["provenance"].get("baseline", {}))
        self.assertEqual(len({row[0] for row in rows}), 4)
        self.assertEqual([row[1] for row in rows], ["geofence", "curb", "geofence", "curb"])
        self.assertEqual(rows[1][2], rows[0][2].replace(":geofence:", ":curb:", 1))
        self.assertEqual(rows[3][2], rows[2][2].replace(":geofence:", ":curb:", 1))
        self.assertEqual(rows[3][0], state["issuanceState"]["curbPolicyState"]["issuedOutlookIds"][rows[3][2]])
        self.assertIsNone(rows[1][5])
        self.assertEqual(rows[3][5], rows[1][0])
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(events[-1]["outlookId"], rows[2][0])
        self.assertEqual(events[-1]["targetEvent"], "geofence")
        self.assertIn("synthetic_alert", json.loads(rows[0][3])["causes"])
        self.assertIn("synthetic_alert", events[-1]["trigger"]["causes"])
        for _identifier, target, _key, _causes, raw_provenance, _source_id in rows:
            provenance = json.loads(raw_provenance)
            self.assertNotIn("distanceMiles", provenance.get("gps", {}))
            self.assertNotIn("targetClock", provenance.get("baseline", {}))
            self.assertIn(target, {"geofence", "curb"})

    def test_all_schedule_fallback_paths_use_the_history_service_timezone(self) -> None:
        for fallback_path in ("no_live", "identity_mismatch", "insufficient_evidence"):
            with self.subTest(fallback_path=fallback_path):
                api, student, trips = self._context()
                api.get_live_bus.side_effect = None
                now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
                if fallback_path == "no_live":
                    api.get_live_bus.return_value = None
                else:
                    api.get_live_bus.return_value = {
                        "latitude": 40.81,
                        "longitude": -104.81,
                        "bus_id": "other-vehicle" if fallback_path == "identity_mismatch" else "vehicle-1",
                        "reported_at": now.isoformat(),
                    }

                evaluate_patch = (
                    patch.object(
                        tracker,
                        "evaluate_route_eta",
                        return_value=CandidateEvaluation(
                            status="insufficient_evidence", method="none",
                            reason="synthetic_route_evidence_unavailable",
                        ),
                    )
                    if fallback_path == "insufficient_evidence"
                    else patch.object(tracker, "evaluate_route_eta", wraps=tracker.evaluate_route_eta)
                )
                original_schedule = tracker.schedule_evaluation
                with patch.object(
                    tracker, "keychain_get_password", return_value="synthetic-password"
                ), patch.object(
                    tracker, "account_context", return_value=(api, student, trips)
                ), patch.object(
                    tracker, "schedule_evaluation", wraps=original_schedule
                ) as schedule_call, evaluate_patch, redirect_stdout(io.StringIO()):
                    result = tracker.main([
                        "--email", "parent@example.test", "--student", "Synthetic",
                        "--trip", "SYNTHETIC-ROUTE", "--refresh-eta", "--json",
                    ])

                self.assertEqual(result, 0)
                schedule_call.assert_called_once()
                zone = schedule_call.call_args.kwargs["service_timezone"]
                self.assertIsInstance(zone, ZoneInfo)
                self.assertEqual(zone.key.split("/"), ["America", "Chicago"])

    def test_explicit_evidence_paths_precede_installed_defaults(self) -> None:
        args = tracker.parse_args([
            "--trip", "from_school",
            "--history", "/private/explicit-history.csv",
        ])
        with patch.object(
            tracker,
            "existing_collector_context",
            side_effect=AssertionError("installed defaults must not be consulted"),
        ):
            self.assertFalse(tracker.apply_installed_collector_defaults(args))
        self.assertEqual(args.history, Path("/private/explicit-history.csv"))
        self.assertIsNone(args.journal)
        self.assertIsNone(args.state_file)

    def test_on_demand_does_not_reuse_active_state_for_different_target(self) -> None:
        api, student, trips = self._context()
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state = CollectorRunState(state_path)
            state.start(
                service_date=now.astimezone(ZoneInfo("America/Chicago")).date().isoformat(),
                direction="fromSchool",
                assignment_target_hash=tracker.assignment_target_hash(trips[0]),
                journey_id="collector-journey",
            )
            different = json.loads(json.dumps(trips[0]))
            different["family_stop"]["latitude"] += 0.01
            api.get_live_bus.return_value = None
            output = io.StringIO()
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker, "account_context", return_value=(api, student, [different])
            ), redirect_stdout(output):
                result = tracker.main([
                    "--email", "parent@example.test", "--student", "Synthetic",
                    "--trip", "from_school", "--refresh-eta", "--state-file", str(state_path), "--json",
                ])

        self.assertEqual(result, 0)
        rendered = json.loads(output.getvalue())
        self.assertNotEqual(rendered["scope"]["journeyId"], "collector-journey")
        api.get_live_bus.assert_called_once()

    def test_telemetry_receipt_order_survives_an_older_upstream_fix(self) -> None:
        service_date = "2026-09-15"
        first = {
            "observedAt": "2026-09-15T15:00:00+00:00",
            "gpsLastUpdate": "2026-09-15T14:59:50+00:00",
            "telemetryState": "fresh", "identityEvidenceState": "matched",
        }
        second = {
            "observedAt": "2026-09-15T14:59:00+00:00",
            "gpsLastUpdate": "2026-09-15T14:58:50+00:00",
            "telemetryState": "invalid", "identityEvidenceState": "mismatch",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "journal.sqlite"
            journal = Journal(path)
            try:
                journal.record_telemetry(
                    tracker.canonical_telemetry(
                        first, direction="fromSchool", journey_id="journey",
                        service_date=service_date,
                        received_at=dt.datetime(2026, 9, 15, 15, 0, 1, tzinfo=dt.timezone.utc),
                    ), direction="fromSchool"
                )
                journal.record_telemetry(
                    tracker.canonical_telemetry(
                        second, direction="fromSchool", journey_id="journey",
                        service_date=service_date,
                        received_at=dt.datetime(2026, 9, 15, 15, 0, 2, tzinfo=dt.timezone.utc),
                    ), direction="fromSchool"
                )
                latest = journal.latest_received_observation("fromSchool")
            finally:
                journal.close()

        self.assertEqual(latest["issued_at"], "2026-09-15T15:00:02+00:00")
        self.assertEqual(latest["fix_at"], "2026-09-15T14:58:50+00:00")

    def test_read_only_journal_never_enters_writer_setup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            os.chmod(root, 0o700)
            path = root / "journal.sqlite"
            writer = Journal(path)
            try:
                before_names = {item.name for item in root.iterdir()}
                before_database = (path.stat().st_size, path.stat().st_mtime_ns)

                with patch.object(
                    journal_module, "_private_regular", side_effect=AssertionError("writer validation called")
                ), patch.object(
                    Journal, "_migrate_schema", side_effect=AssertionError("migration called")
                ), patch.object(
                    journal_module.os, "chmod", side_effect=AssertionError("chmod called")
                ):
                    reader = Journal(path, read_only=True)
                    try:
                        self.assertIsNone(
                            reader.latest_current_outlook(
                                "journey", "2026-09-15", "fromSchool", "geofence"
                            )
                        )
                    finally:
                        reader.close()

                self.assertEqual({item.name for item in root.iterdir()}, before_names)
                self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns), before_database)
            finally:
                writer.close()

    def test_read_only_journal_rejects_legacy_schema_without_upgrading_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            os.chmod(root, 0o700)
            path = root / "journal.sqlite"
            database = sqlite3.connect(path)
            database.execute("CREATE TABLE forecasts (id TEXT PRIMARY KEY, issued_at TEXT)")
            database.commit()
            database.close()
            os.chmod(path, 0o600)
            database = sqlite3.connect(path)
            before = [row[1] for row in database.execute("PRAGMA table_info(forecasts)")]
            database.close()

            with self.assertRaisesRegex(OSError, "explicit journal migration"):
                Journal(path, read_only=True)

            database = sqlite3.connect(path)
            after = [row[1] for row in database.execute("PRAGMA table_info(forecasts)")]
            database.close()
            self.assertEqual(after, before)

    def test_bounded_watch_sleep_respects_collection_deadline(self) -> None:
        with patch.object(tracker.time, "monotonic", return_value=59.0), patch.object(
            tracker.time, "sleep"
        ) as sleep:
            tracker.bounded_watch_sleep(
                30.0,
                started_at=0.0,
                max_minutes=1.0,
            )

        sleep.assert_called_once_with(1.0)

    def test_until_arrival_writes_a_separate_post_arrival_tail(self) -> None:
        client, student, trips = self._context()
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        tail_fix = {
            "latitude": 40.83,
            "longitude": -104.82,
            "bus_id": "vehicle-1",
            "reported_at": (now + dt.timedelta(seconds=20)).isoformat(),
        }
        departure_fix = {
            **tail_fix,
            "latitude": 40.84,
            "reported_at": (now + dt.timedelta(seconds=25)).isoformat(),
        }
        client.get_live_bus.side_effect = itertools.chain([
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
            tail_fix,
            departure_fix,
        ], itertools.repeat(None))
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            main_log = root / "history.csv"
            tail_log = root / "tail.csv"
            state_path = root / "state.json"
            clock = itertools.count(0.5, 0.5)
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker, "account_context", return_value=(client, student, trips)
            ), patch.object(
                tracker.time, "monotonic", side_effect=lambda: next(clock)
            ), patch.object(tracker.time, "sleep"), redirect_stdout(output):
                result = tracker.main(
                    self._arguments()
                    + [
                        "--post-arrival-minutes",
                        "0.5",
                        "--log",
                        str(main_log),
                        "--post-arrival-log",
                        str(tail_log),
                        "--state-file",
                        str(state_path),
                    ]
                )
            events = [json.loads(line) for line in output.getvalue().splitlines()]
            with main_log.open(encoding="utf-8") as handle:
                main_rows = list(csv.DictReader(handle))
            with tail_log.open(encoding="utf-8") as handle:
                tail_rows = list(csv.DictReader(handle))
            state = read_run_state(state_path)

        self.assertEqual(result, 0)
        self.assertGreaterEqual(client.get_live_bus.call_count, 5)
        # A missing live response during the tail must retain the terminal
        # arrival latch rather than reopening a schedule/vehicle forecast.
        self.assertEqual(events[-1]["outlookKind"], "observed_arrival")
        self.assertGreaterEqual(len(tail_rows), 1)
        self.assertEqual(tail_rows[0]["collectionPhase"], "post_arrival_tail")
        self.assertTrue(
            any(row["geofenceDepartureObserved"] == "True" for row in tail_rows)
        )
        self.assertEqual(len(main_rows), 2)
        self.assertEqual(
            [row["collectionPhase"] for row in main_rows],
            ["pre_arrival", "arrival_confirmation"],
        )
        self.assertEqual(state["samplesLogged"], len(main_rows) + len(tail_rows))
        self.assertTrue(state["arrivalConfirmed"])

    def test_repeated_arrival_samples_do_not_extend_tail_deadline(self) -> None:
        for until_departure, tail_minutes in ((False, 5), (True, 20)):
            with self.subTest(until_departure=until_departure):
                client, student, trips = self._context()
                now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
                first = {"latitude": 40.82, "longitude": -104.82,
                         "bus_id": "vehicle-1", "reported_at": now.isoformat()}
                second = dict(first, reported_at=(now + dt.timedelta(seconds=15)).isoformat())
                client.get_live_bus.side_effect = itertools.chain((first, second), itertools.repeat(second))
                clock = itertools.count(0.0, 30.0)
                with patch.object(tracker, "keychain_get_password", return_value="synthetic-password"), \
                    patch.object(tracker, "account_context", return_value=(client, student, trips)), \
                    patch.object(tracker.time, "monotonic", side_effect=lambda: next(clock)), \
                    patch.object(tracker.time, "sleep"), redirect_stdout(io.StringIO()):
                    result = tracker.main(self._arguments() + [
                        "--post-arrival-minutes", "5", "--max-minutes", "60",
                        *(["--until-departure"] if until_departure else []),
                    ])
                self.assertEqual(result, 0)
                self.assertLess(client.get_live_bus.call_count, 20 if until_departure else 10)

    def test_resumed_journey_uses_original_maximum_duration(self) -> None:
        client, student, trips = self._context()
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path)
            state.start(service_date=dt.datetime.now(ZoneInfo("America/Chicago")).date().isoformat())
            saved = json.loads(path.read_text(encoding="utf-8"))
            saved["startedAt"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=70)).isoformat(timespec="seconds")
            path.write_text(json.dumps(saved), encoding="utf-8")
            with patch.object(tracker, "keychain_get_password", return_value="synthetic-password"), \
                patch.object(tracker, "account_context", return_value=(client, student, trips)), \
                redirect_stdout(io.StringIO()):
                result = tracker.main(self._arguments() + [
                    "--state-file", str(path), "--max-minutes", "60",
                ])
        self.assertNotEqual(result, 0)
        client.get_live_bus.assert_not_called()

    def test_arrival_state_is_persisted_without_main_history_log(self) -> None:
        client, student, trips = self._context()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state_path = root / "state.json"
            tail_log = root / "tail.csv"
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker, "account_context", return_value=(client, student, trips)
            ), patch.object(tracker.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
                result = tracker.main(
                    self._arguments()
                    + [
                        "--post-arrival-log",
                        str(tail_log),
                        "--state-file",
                        str(state_path),
                    ]
                )
            state = read_run_state(state_path)

        self.assertEqual(result, 0)
        self.assertTrue(state["arrivalConfirmed"])
        self.assertEqual(state["samplesLogged"], 0)

    def test_watch_retries_a_transient_failure_then_collects(self) -> None:
        for label in ("startup 503", "live GPS 503", "live GPS network failure"):
            with self.subTest(label):
                if label == "startup 503":
                    self._assert_startup_failure_retries()
                else:
                    status = 503 if label == "live GPS 503" else None
                    self._assert_live_gps_failure_retries(status)

    def _assert_startup_failure_retries(self) -> None:
        context = self._context()
        transient = DataSourceError("temporary outage", 503)
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            log_path = Path(temp_dir) / "history.csv"
            history_model = MagicMock()
            history_model.route_evidence.return_value = (5, 0.2)
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker, "account_context", side_effect=[transient, context]
            ), patch.object(tracker.time, "sleep"), redirect_stdout(output):
                result = tracker.main(
                    self._arguments()
                    + ["--state-file", str(state_path), "--log", str(log_path)]
                )
            state = read_run_state(state_path)

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(result, 0)
        self.assertEqual(events[0]["event"], "source_retry")
        self.assertEqual(events[0]["stage"], "startup")
        self.assertIn(events[-1]["outlookKind"], {"observed_arrival", "overdue_arrival_unknown"})
        self.assertNotIn("temporary outage", output.getvalue())
        self.assertEqual(state["phase"], "completed")
        self.assertEqual(state["transientFailures"], 1)
        self.assertEqual(state["liveGpsResponses"], 2)
        self.assertEqual(state["samplesLogged"], 2)

    def _assert_live_gps_failure_retries(self, status: Optional[int]) -> None:
        client_obj, student, trips = self._context()
        client_obj.get_live_bus.side_effect = [
            DataSourceError("temporary outage", status),
            *client_obj.get_live_bus.side_effect,
        ]
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker, "account_context", return_value=(client_obj, student, trips)
            ), patch.object(tracker.time, "sleep"), redirect_stdout(output):
                result = tracker.main(self._arguments() + ["--state-file", str(state_path)])
            run_state = read_run_state(state_path)

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(result, 0)
        self.assertIn(events[0]["outlookKind"], {"declared_schedule", "overdue_arrival_unknown"})
        self.assertEqual(events[0]["statusReason"], "source_unavailable")
        self.assertEqual(events[-1]["outlookKind"], "observed_arrival")
        if status == 503:
            self.assertEqual(run_state["transientFailures"], 1)
            self.assertEqual(run_state["apiResponses"], 2)
            self.assertEqual(run_state["noLiveResponses"], 0)

    def test_assignment_refresh_resets_arrival_evidence(self) -> None:
        client, student, trips = self._context()
        initial_trip = trips[0]
        replacement_trip = {
            **initial_trip,
            "bus": {"bus_id": "vehicle-2"},
        }
        client.get_trips.return_value = [replacement_trip]
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        client.get_live_bus.side_effect = [
            {
                "latitude": 40.82,
                "longitude": -104.82,
                "bus_id": "vehicle-1",
                "reported_at": (now - dt.timedelta(seconds=30)).isoformat(),
            },
            {
                "latitude": 40.82,
                "longitude": -104.82,
                "bus_id": "vehicle-2",
                "reported_at": (now - dt.timedelta(seconds=15)).isoformat(),
            },
            {
                "latitude": 40.82,
                "longitude": -104.82,
                "bus_id": "vehicle-2",
                "reported_at": now.isoformat(),
            },
        ]
        monotonic_values = itertools.chain(
            (0, 0, 1, 1, 2, 3, 601, 602, 603, 604),
            itertools.repeat(604),
        )
        output = io.StringIO()
        with patch.object(
            tracker, "keychain_get_password", return_value="synthetic-password"
        ), patch.object(
            tracker,
            "account_context",
            return_value=(client, student, [initial_trip]),
        ), patch.object(
            tracker.time, "monotonic", side_effect=lambda: next(monotonic_values)
        ), patch.object(tracker.time, "sleep"), redirect_stdout(output):
            result = tracker.main(
                self._arguments() + ["--max-minutes", "1000"]
            )

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(result, 0)
        self.assertEqual(
            [event["outlookKind"] == "observed_arrival" for event in events],
            [False, False, True],
        )
        self.assertEqual(client.get_trips.call_count, 1)
        self.assertEqual(
            client.get_live_bus.call_args_list[0].args[1]["bus"]["bus_id"],
            "vehicle-1",
        )
        self.assertEqual(
            client.get_live_bus.call_args_list[1].args[1]["bus"]["bus_id"],
            "vehicle-2",
        )

    def test_stale_status_does_not_count_as_live_gps_or_confirm_arrival(self) -> None:
        client, student, trips = self._context()
        stale_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(
            minutes=5
        )
        client.get_live_bus.side_effect = [
            {
                "latitude": 40.82,
                "longitude": -104.82,
                "bus_id": "vehicle-1",
                "reported_at": stale_at.isoformat(),
            },
            {
                "latitude": 40.82,
                "longitude": -104.82,
                "bus_id": "vehicle-1",
                "reported_at": stale_at.isoformat(),
            },
        ]
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            log_path = Path(temp_dir) / "history.csv"
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker,
                "account_context",
                return_value=(client, student, trips),
            ), patch.object(
                tracker.time, "monotonic", side_effect=lambda: 61 if len(output.getvalue().splitlines()) >= 2 else 0
            ), patch.object(tracker.time, "sleep"), redirect_stdout(output):
                result = tracker.main(
                    self._arguments()
                    + [
                        "--traffic-eta",
                        "--google-api-key",
                        "synthetic-key",
                        "--state-file",
                        str(state_path),
                        "--log",
                        str(log_path),
                    ]
                )
            state = read_run_state(state_path)
            history_created = log_path.exists()

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(result, 3)
        self.assertEqual(len(events), 2)
        self.assertEqual(client.get_live_bus.call_count, 2)
        self.assertTrue(all(event["provenance"]["gps"]["state"] == "stale" for event in events))
        self.assertTrue(all(event["outlookKind"] != "observed_arrival" for event in events))
        self.assertTrue(all(event["estimateMinutes"] is None for event in events))
        self.assertTrue(all(
            event["provenance"]["traffic"]["disposition"] != "used"
            for event in events
        ))
        self.assertEqual(state["liveGpsResponses"], 0)
        self.assertEqual(state["noLiveResponses"], 2)
        self.assertEqual(state["lastTelemetryState"], "stale")
        self.assertEqual(state["lastObservedGpsFixAt"], stale_at.isoformat())
        self.assertEqual(state["samplesLogged"], 0)
        self.assertEqual(state["exitReason"], "no_live_gps")
        self.assertFalse(history_created)

    def test_no_live_gps_alert_records_notification_failure(self) -> None:
        client, student, trips = self._context()
        trips[0]["family_stop"]["time"] = (
            dt.datetime.now().astimezone().strftime("%I:%M%p").lstrip("0")
        )
        client.get_live_bus.side_effect = [None, None, None]
        deadlines = (False, False, False, False, False, False, True)
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker,
                "account_context",
                return_value=(client, student, trips),
            ), patch.object(
                tracker, "watch_deadline_reached", side_effect=deadlines
            ), patch.object(
                tracker, "notify_local_alerts", return_value=False
            ) as notify, patch.object(tracker.time, "sleep"), redirect_stdout(io.StringIO()):
                result = tracker.main(
                    self._arguments()
                    + ["--state-file", str(state_path), "--notify"]
                )
            state = read_run_state(state_path)

        self.assertEqual(result, 3)
        self.assertEqual(state["notificationsAttempted"], 1)
        self.assertEqual(state["notificationsDelivered"], 0)
        notify.assert_called_once_with("no_live_gps_near_schedule", None)

    def test_deadline_before_first_api_attempt_finishes_startup_journal(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker.time, "monotonic", side_effect=(0, 61)
            ), patch.object(tracker, "account_context") as account_context:
                result = tracker.main(
                    self._arguments()
                    + ["--state-file", str(state_path), "--max-minutes", "1"]
                )
            state = read_run_state(state_path)

        self.assertEqual(result, 2)
        self.assertEqual(state["phase"], "timed_out")
        self.assertEqual(state["exitReason"], "startup_timeout")
        account_context.assert_not_called()

    def test_fresh_tracking_without_arrival_has_distinct_bounded_outcome(self) -> None:
        client, student, trips = self._context()
        first_response = next(client.get_live_bus.side_effect)
        client.get_live_bus.side_effect = [first_response]
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            log_path = Path(temp_dir) / "history.csv"
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker,
                "account_context",
                return_value=(client, student, trips),
            ), patch.object(
                tracker, "watch_deadline_reached", side_effect=(False, False, True)
            ), patch.object(tracker.time, "sleep"), redirect_stdout(io.StringIO()):
                result = tracker.main(
                    self._arguments()
                    + ["--state-file", str(state_path), "--log", str(log_path)]
                )
            state = read_run_state(state_path)
            with log_path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))

        self.assertEqual(result, 4)
        self.assertEqual(state["phase"], "timed_out")
        self.assertEqual(state["exitReason"], "arrival_unconfirmed")
        self.assertEqual(state["liveGpsResponses"], 1)
        self.assertEqual(state["samplesLogged"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["arrivalConfirmed"], "False")

    def test_fatal_collector_error_is_recorded_without_error_detail(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker,
                "account_context",
                side_effect=tracker.StopTimeError("private failure detail"),
            ):
                with self.assertRaises(tracker.StopTimeError):
                    tracker.main(
                        self._arguments() + ["--state-file", str(state_path)]
                    )
            state = read_run_state(state_path)

        self.assertEqual(state["phase"], "failed")
        self.assertEqual(state["exitReason"], "fatal_error")
        self.assertNotIn("private failure detail", json.dumps(state))

    def test_overlapping_state_file_run_fails_before_touching_run_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with tracker.CollectorLease(state_path):
                with self.assertRaisesRegex(tracker.StopTimeError, "overlapping run"):
                    tracker.main(
                        self._arguments() + ["--state-file", str(state_path)]
                    )
            self.assertFalse(state_path.exists())

    def test_sigterm_marks_run_interrupted_and_releases_lease(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            previous_handler = tracker.signal.getsignal(tracker.signal.SIGTERM)

            def terminate(args, run_state):  # type: ignore[no-untyped-def]
                _ = args
                run_state.start()
                raise tracker.CollectorTerminationRequested()

            with patch.object(tracker, "_run", side_effect=terminate):
                result = tracker.main(
                    ["--watch", "--state-file", str(state_path)]
                )
            saved = read_run_state(state_path)
            restored_handler = tracker.signal.getsignal(tracker.signal.SIGTERM)
            with tracker.CollectorLease(state_path):
                lease_reacquired = True

        self.assertEqual(result, 128 + tracker.signal.SIGTERM)
        self.assertEqual(saved["phase"], "timed_out")
        self.assertEqual(saved["exitReason"], "interrupted")
        self.assertIs(restored_handler, previous_handler)
        self.assertTrue(lease_reacquired)


class CalculationTests(unittest.TestCase):
    def test_collector_timeout_outcomes_distinguish_failure_modes(self) -> None:
        self.assertEqual(
            tracker.collector_timeout_outcome(
                requires_arrival=True,
                api_responded=False,
                fresh_gps_received=False,
            ),
            ("startup_timeout", 2),
        )
        self.assertEqual(
            tracker.collector_timeout_outcome(
                requires_arrival=True,
                api_responded=True,
                fresh_gps_received=False,
            ),
            ("no_live_gps", 3),
        )
        self.assertEqual(
            tracker.collector_timeout_outcome(
                requires_arrival=True,
                api_responded=True,
                fresh_gps_received=True,
            ),
            ("arrival_unconfirmed", 4),
        )
        self.assertEqual(
            tracker.collector_timeout_outcome(
                requires_arrival=False,
                api_responded=True,
                fresh_gps_received=True,
            ),
            ("time_limit", 0),
        )

    def test_server_time_accepts_epoch_milliseconds(self) -> None:
        parsed = tracker.parse_server_time(1_700_000_000_000)
        self.assertEqual(parsed, dt.datetime.fromtimestamp(1_700_000_000, tz=dt.timezone.utc))


    def test_rejects_nonfinite_and_out_of_range_coordinates(self) -> None:
        self.assertIsNone(tracker.as_coordinate(float("nan"), latitude=True))
        self.assertIsNone(tracker.as_coordinate(91, latitude=True))
        self.assertIsNone(tracker.as_coordinate(-181, latitude=False))

    def test_assignment_fingerprint_changes_with_vehicle_or_target(self) -> None:
        base = {
            "route_label": "SYNTHETIC-ROUTE",
            "run_label": "SYNTHETIC-RUN",
            "direction": "from_school",
            "bus": {"bus_id": "vehicle-1"},
            "family_stop": {"latitude": 40.82, "longitude": -104.82, "scheduled_time": "16:20"},
        }
        replacement_vehicle = {
            **base,
            "bus": {"bus_id": "vehicle-2"},
        }
        moved_target = {
            **base,
            "family_stop": {"latitude": 40.83, "longitude": -104.82, "scheduled_time": "16:20"},
        }

        self.assertNotEqual(
            tracker.trip_assignment_fingerprint(base),
            tracker.trip_assignment_fingerprint(replacement_vehicle),
        )
        self.assertNotEqual(
            tracker.trip_assignment_fingerprint(base),
            tracker.trip_assignment_fingerprint(moved_target),
        )

    def test_arrival_detector_requires_two_distinct_fresh_nearby_fixes(self) -> None:
        detector = tracker.ArrivalDetector()
        base = {
            "observedAt": "2026-09-08T16:19:00-05:00",
            "gpsLastUpdate": "2026-09-08T16:19:00-05:00",
            "gpsAgeSeconds": 0,
            "straightLineMiles": 0.05,
            "targetStopTime": "4:20 PM",
        }

        self.assertFalse(detector.update(base))
        self.assertFalse(detector.update(dict(base)))
        self.assertTrue(
            detector.update(
                {
                    **base,
                    "observedAt": "2026-09-08T16:19:30-05:00",
                    "gpsLastUpdate": "2026-09-08T16:19:30-05:00",
                }
            )
        )

    def test_sample_telemetry_requires_current_valid_coordinates(self) -> None:
        fresh = {
            "observedAt": "2026-09-08T16:20:00-05:00",
            "gpsLastUpdate": "2026-09-08T16:19:30-05:00",
            "gpsAgeSeconds": 30,
            "busLatitude": 40.82,
            "busLongitude": -104.82,
        }
        self.assertEqual(tracker.sample_telemetry_state(fresh), "fresh")
        self.assertEqual(
            tracker.sample_telemetry_state(
                {**fresh, "gpsLastUpdate": "2026-09-08T16:15:00-05:00"}
            ),
            "stale",
        )
        self.assertEqual(
            tracker.sample_telemetry_state({**fresh, "busLatitude": None}),
            "invalid",
        )

    def test_arrival_detector_rejects_stale_nearby_fix(self) -> None:
        detector = tracker.ArrivalDetector()
        self.assertFalse(
            detector.update(
                {
                    "observedAt": "2026-09-08T16:20:00-05:00",
                    "gpsLastUpdate": "2026-09-08T16:15:00-05:00",
                    "gpsAgeSeconds": 300,
                    "straightLineMiles": 0.05,
                }
            )
        )

    def test_arrival_detector_rejects_missing_observation_time(self) -> None:
        detector = tracker.ArrivalDetector()
        sample = {
            "gpsLastUpdate": "2026-09-08T16:19:00-05:00",
            "gpsAgeSeconds": 0,
            "straightLineMiles": 0.05,
            "targetStopTime": "4:20 PM",
        }

        self.assertFalse(detector.update(sample))
        self.assertFalse(
            detector.update(
                {**sample, "gpsLastUpdate": "2026-09-08T16:19:30-05:00"}
            )
        )

    def test_arrival_detector_does_not_confirm_far_before_schedule(self) -> None:
        detector = tracker.ArrivalDetector()
        base = {
            "gpsAgeSeconds": 0,
            "straightLineMiles": 0.05,
            "targetStopTime": "4:20 PM",
        }
        for clock in ("15:19:00", "15:19:30"):
            self.assertFalse(
                detector.update(
                    {
                        **base,
                        "observedAt": f"2026-09-08T{clock}-05:00",
                        "gpsLastUpdate": f"2026-09-08T{clock}-05:00",
                    }
                )
            )

    def test_observed_approach_does_not_bypass_too_early_schedule_guard(self) -> None:
        detector = tracker.ArrivalDetector()

        def sample(clock: str, distance: float) -> dict[str, object]:
            return {
                "observedAt": f"2026-09-08T{clock}-05:00",
                "gpsLastUpdate": f"2026-09-08T{clock}-05:00",
                "gpsAgeSeconds": 0,
                "straightLineMiles": distance,
                "targetStopTime": "4:20 PM",
            }

        self.assertFalse(detector.update(sample("15:18:30", 0.6)))
        self.assertFalse(detector.update(sample("15:19:00", 0.05)))
        self.assertFalse(detector.update(sample("15:19:30", 0.04)))

    def test_arrival_detector_accepts_confirmation_inside_schedule_window(self) -> None:
        detector = tracker.ArrivalDetector()
        base = {
            "gpsAgeSeconds": 0,
            "straightLineMiles": 0.05,
            "targetStopTime": "4:20 PM",
        }
        self.assertFalse(
            detector.update(
                {
                    **base,
                    "observedAt": "2026-09-08T15:50:00-05:00",
                    "gpsLastUpdate": "2026-09-08T15:50:00-05:00",
                }
            )
        )
        self.assertTrue(
            detector.update(
                {
                    **base,
                    "observedAt": "2026-09-08T15:50:30-05:00",
                    "gpsLastUpdate": "2026-09-08T15:50:30-05:00",
                }
            )
        )

    def test_arrival_schedule_window_handles_midnight_boundary(self) -> None:
        detector = tracker.ArrivalDetector()

        def sample(clock: str) -> dict[str, object]:
            return {
                "observedAt": f"2026-09-08T{clock}-05:00",
                "gpsLastUpdate": f"2026-09-08T{clock}-05:00",
                "gpsAgeSeconds": 0,
                "straightLineMiles": 0.05,
                "targetStopTime": "12:10 AM",
            }

        self.assertFalse(detector.update(sample("23:39:00")))
        self.assertFalse(detector.update(sample("23:39:30")))
        self.assertFalse(detector.update(sample("23:40:00")))
        self.assertTrue(detector.update(sample("23:40:30")))

    def test_arrival_without_schedule_requires_an_observed_approach(self) -> None:
        detector = tracker.ArrivalDetector()

        def sample(clock: str, distance: float) -> dict[str, object]:
            return {
                "observedAt": f"2026-09-08T{clock}-05:00",
                "gpsLastUpdate": f"2026-09-08T{clock}-05:00",
                "gpsAgeSeconds": 0,
                "straightLineMiles": distance,
            }

        self.assertFalse(detector.update(sample("16:18:00", 0.05)))
        self.assertFalse(detector.update(sample("16:18:30", 0.05)))
        self.assertFalse(detector.update(sample("16:19:00", 0.6)))
        self.assertFalse(detector.update(sample("16:19:30", 0.05)))
        self.assertTrue(detector.update(sample("16:20:00", 0.04)))

    def test_malformed_arrival_schedule_requires_an_observed_approach(self) -> None:
        detector = tracker.ArrivalDetector()

        def sample(clock: str, distance: float) -> dict[str, object]:
            return {
                "observedAt": f"2026-09-08T{clock}-05:00",
                "gpsLastUpdate": f"2026-09-08T{clock}-05:00",
                "gpsAgeSeconds": 0,
                "straightLineMiles": distance,
                "targetStopTime": "99:20PM",
            }

        self.assertFalse(detector.update(sample("15:19:00", 0.05)))
        self.assertFalse(detector.update(sample("15:19:30", 0.04)))
        self.assertFalse(detector.update(sample("15:20:00", 0.6)))
        self.assertFalse(detector.update(sample("15:20:30", 0.05)))
        self.assertTrue(detector.update(sample("15:21:00", 0.04)))

    def test_arrival_detector_ignores_out_of_order_fix(self) -> None:
        detector = tracker.ArrivalDetector()
        def near(clock: str) -> dict[str, object]:
            return {
                "observedAt": f"2026-09-08T{clock}-05:00",
                "gpsLastUpdate": f"2026-09-08T{clock}-05:00",
                "gpsAgeSeconds": 0,
                "straightLineMiles": 0.05,
                "targetStopTime": "4:20 PM",
            }

        self.assertFalse(detector.update(near("16:10:00")))
        self.assertFalse(detector.update(near("16:09:00")))
        self.assertFalse(detector.update(near("16:09:30")))
        self.assertTrue(detector.update(near("16:10:30")))

class SelectionTests(unittest.TestCase):
    def test_trip_selector_matches_direction_ignoring_case_and_punctuation(self) -> None:
        trips = [
            {"trip_id": "morning", "direction": "to_school"},
            {"trip_id": "afternoon", "direction": "from_school"},
        ]

        selected = tracker.choose_trip(trips, "FromSchool")

        self.assertEqual(selected["trip_id"], "afternoon")


class PrivacyTests(unittest.TestCase):
    def test_bounds_only_relative_window_round_trips_through_journal(self) -> None:
        issued = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        service_date = issued.astimezone(ZoneInfo("America/Chicago")).date().isoformat()
        outlook = tracker.outlook_from_evaluation(
            CandidateEvaluation(
                low_minutes=5.0,
                high_minutes=12.0,
                method="historical_route",
                status="bounds_only",
                reason="route_variant_ambiguous",
                evidence_at=issued,
                evidence_status="current",
            ),
            {"serviceDate": service_date, "telemetryState": "fresh"},
            journey_id="synthetic-journey",
            direction="fromSchool",
            issued_at=issued,
            trigger="scheduled",
            causes=("scheduled",),
            opportunity_key="synthetic-opportunity",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            journal = Journal(root / "observations.sqlite3")
            try:
                journal.record_telemetry(
                    {
                        "schemaVersion": 3,
                        "recordKind": "telemetry",
                        "serviceDate": service_date,
                        "serviceTimezone": "America/Chicago",
                        "direction": "fromSchool",
                        "journeyId": "synthetic-journey",
                        "targetEvent": "geofence",
                        "observedAt": issued.isoformat(),
                        "receivedAt": issued.isoformat(),
                        "fixAt": issued.isoformat(),
                        "telemetryState": "fresh",
                        "collectionPhase": "pre_arrival",
                        "geofenceDepartureObserved": False,
                        "arrivalConfirmed": False,
                        "predictionState": "eligible",
                        "identityEvidenceState": "matched",
                        "busLatitude": 40.1,
                        "busLongitude": -104.1,
                        "provenance": {"gps": {"state": "fresh"}},
                    },
                    direction="fromSchool",
                )
                journal.record_outlook(
                    outlook,
                    IssueDecision(
                        should_issue=True,
                        outlook_eligible=True,
                        opportunity_key="synthetic-opportunity",
                    ),
                )
            finally:
                journal.close()
            dashboard_outlook = dashboard_module.status(root)["fromSchool"]["latestCurrentOutlook"]

        self.assertIsNone(outlook.estimate_minutes)
        self.assertIsNone(outlook.predicted_arrival_at)
        self.assertEqual(outlook.predicted_arrival_low_at, issued + dt.timedelta(minutes=5))
        self.assertEqual(outlook.predicted_arrival_high_at, issued + dt.timedelta(minutes=12))
        self.assertIsNotNone(dashboard_outlook)
        self.assertEqual(dashboard_outlook["outlookKind"], "bounds_only")

    def test_overdue_historical_route_round_trips_without_numeric_estimate(self) -> None:
        issued = dt.datetime(2026, 9, 15, 21, 0, tzinfo=dt.timezone.utc)
        outlook = tracker.outlook_from_evaluation(
            CandidateEvaluation(
                method="historical_route",
                status="overdue_arrival_unknown",
                reason="baseline_overdue",
                evidence_at=issued - dt.timedelta(minutes=1),
                low_at=issued - dt.timedelta(minutes=3),
                high_at=issued - dt.timedelta(minutes=1),
                evidence_status="current",
            ),
            {"serviceDate": "2026-09-15", "telemetryState": "fresh"},
            journey_id="synthetic-journey",
            direction="fromSchool",
            issued_at=issued,
            trigger="scheduled",
            causes=("scheduled",),
            opportunity_key="synthetic-overdue",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            journal = Journal(Path(temp_dir) / "observations.sqlite3")
            try:
                receipt = journal.record_outlook(
                    outlook,
                    IssueDecision(
                        should_issue=True,
                        outlook_eligible=True,
                        opportunity_key="synthetic-overdue",
                    ),
                )
            finally:
                journal.close()

        self.assertIsNotNone(receipt.get("id"))
        self.assertEqual(outlook.method, "historical_route")
        self.assertIsNone(outlook.estimate_minutes)

    def test_overdue_baseline_does_not_publish_partial_historical_window(self) -> None:
        issued = dt.datetime(2026, 9, 15, 22, 0, tzinfo=dt.timezone.utc)
        outlook = tracker.outlook_from_evaluation(
            CandidateEvaluation(
                method="historical_arrival_baseline",
                status="overdue_arrival_unknown",
                reason="baseline_overdue",
                evidence_at=issued,
                low_minutes=None,
                high_minutes=1.0,
                low_at=None,
                high_at=issued - dt.timedelta(minutes=2),
                evidence_status="degraded",
                baseline_applicability=True,
                candidates=({
                    "name": "historical_arrival_baseline",
                    "disposition": "selected",
                    "kind": "bounds_only",
                    "lowMinutes": -3.0,
                    "highMinutes": 1.0,
                    "reasonCodes": [],
                },),
            ),
            {"serviceDate": "2026-09-15", "telemetryState": "no_current_fix"},
            journey_id="synthetic-journey",
            direction="toSchool",
            issued_at=issued,
            trigger="scheduled",
            causes=("scheduled",),
            opportunity_key="synthetic-overdue-baseline",
        )

        self.assertEqual(outlook.outlook_kind, "overdue_arrival_unknown")
        self.assertIsNone(outlook.predicted_arrival_low_at)
        self.assertIsNone(outlook.predicted_arrival_high_at)
        self.assertEqual(outlook.candidate_estimates[0]["lowAt"], None)
        self.assertEqual(outlook.candidate_estimates[0]["highAt"], None)
        self.assertEqual(outlook.candidate_estimates[0]["estimateMinutes"], None)

        malformed_fix = tracker.outlook_from_evaluation(
            CandidateEvaluation(
                method="historical_arrival_baseline",
                status="point_forecast",
                reason="historical_arrival_baseline",
                evidence_at=issued,
                evidence_status="degraded",
                baseline_applicability=True,
                arrival_at=issued + dt.timedelta(minutes=8),
            ),
            {"serviceDate": "2026-09-15", "telemetryState": "fresh", "gpsLastUpdate": "not-a-time"},
            journey_id="synthetic-journey",
            direction="toSchool",
            issued_at=issued,
            trigger="scheduled",
            causes=("scheduled",),
            opportunity_key="synthetic-malformed-fix",
        )
        self.assertIsNone(malformed_fix.provenance["gps"]["fixAt"])

    def test_independent_baseline_keeps_fresh_gps_context_separate_from_model_evidence(self) -> None:
        issued = dt.datetime(2026, 9, 22, 12, 28, 7, tzinfo=dt.timezone.utc)
        current_fix = issued - dt.timedelta(seconds=50)
        model_evidence = issued - dt.timedelta(minutes=5)
        sample = {
            "serviceDate": "2026-09-22",
            "telemetryState": "fresh",
            "observedAt": issued.isoformat(),
            "gpsLastUpdate": current_fix.isoformat(),
            "gpsAgeSeconds": 50,
            "identityEvidenceState": "matched",
        }
        outlook = tracker.outlook_from_evaluation(
            CandidateEvaluation(
                method="historical_arrival_baseline",
                status="point_forecast",
                reason="historical_arrival_baseline",
                evidence_at=model_evidence,
                fix_at=None,
                evidence_status="limited",
                baseline_applicability=True,
                arrival_at=issued + dt.timedelta(minutes=8),
                low_at=issued + dt.timedelta(minutes=7),
                high_at=issued + dt.timedelta(minutes=9),
            ),
            sample,
            journey_id="synthetic-journey",
            direction="toSchool",
            issued_at=issued,
            trigger="scheduled",
            causes=("scheduled",),
            opportunity_key="synthetic-gps-vs-model-evidence",
        )

        self.assertEqual(outlook.provenance["gps"]["fixAt"], current_fix.isoformat())
        self.assertEqual(outlook.evidence_at, model_evidence)
        self.assertNotEqual(outlook.provenance["gps"]["fixAt"], outlook.evidence_at.isoformat())

    def test_notification_wrapper_records_success_and_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state = tracker.CollectorRunState(state_path)
            state.start()
            with patch.object(
                tracker, "notify_local_alerts", side_effect=(True, False)
            ):
                self.assertTrue(
                    tracker.deliver_local_notification("late_departure", run_state=state)
                )
                self.assertFalse(
                    tracker.deliver_local_notification("unusual_dwell", run_state=state)
                )
            saved = read_run_state(state_path)

        self.assertEqual(saved["notificationsAttempted"], 2)
        self.assertEqual(saved["notificationsDelivered"], 1)

    def test_history_append_takes_an_exclusive_file_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(
            tracker.fcntl, "flock"
        ) as flock:
            tracker.append_csv(
                Path(temp_dir) / "history.csv",
                {"observedAt": "synthetic", "busLatitude": 0.0},
            )

        flock.assert_any_call(unittest.mock.ANY, tracker.fcntl.LOCK_EX)

    def test_first_live_log_row_reserves_traffic_snapshot_columns(self) -> None:
        now = dt.datetime(2026, 9, 22, 12, 20, tzinfo=dt.timezone.utc)
        trip = {
            "route_label": "SYNTHETIC-ROUTE",
            "run_label": "SYNTHETIC-RUN",
            "direction": "to_school",
            "bus": {"bus_id": "vehicle-1"},
            "family_stop": {"latitude": 40.82, "longitude": -104.82, "scheduled_time": "07:30"},
            "school_stop": {"latitude": 40.80, "longitude": -104.80, "scheduled_time": "06:40"},
        }
        sample = tracker.build_sample(
            trip,
            {
                "latitude": 40.81,
                "longitude": -104.81,
                "bus_id": "vehicle-1",
                "reported_at": now.isoformat(),
            },
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "live.csv"
            tracker.append_csv(path, sample)
            sample.update({
                "trafficRequestDepartureAt": now.isoformat(),
                "trafficFetchedAt": (now + dt.timedelta(seconds=2)).isoformat(),
                "trafficSourceFixAt": now.isoformat(),
                "trafficSourceLatitude": 40.81,
                "trafficSourceLongitude": -104.81,
                "trafficDurationSeconds": 240.0,
                "trafficProvider": "google_routes",
                "trafficMethod": "traffic_aware",
                "trafficDestinationIdentity": "synthetic-target",
            })
            tracker.append_csv(path, sample)
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))

        self.assertEqual(len(rows), 2)
        self.assertIn("trafficFetchedAt", rows[0])
        self.assertEqual(rows[0]["trafficFetchedAt"], "")
        self.assertEqual(rows[1]["trafficFetchedAt"], (now + dt.timedelta(seconds=2)).isoformat())
        self.assertEqual(rows[1]["trafficDurationSeconds"], "240.0")

    def test_history_log_is_owner_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "private" / "history.csv"
            tracker.append_csv(path, {"observedAt": "synthetic", "busLatitude": 0.0})
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode, 0o600)

    def test_history_append_omits_runtime_only_forecast_objects(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            path.write_text("observedAt\nfirst\n", encoding="utf-8")
            with CollectorLease(Path(temp_dir) / "state.json") as lease:
                migrate_history_schema(path, lease=lease)
            tracker.append_csv(
                path,
                {
                    "observedAt": "second",
                    "serviceDate": "2026-09-15",
                    "direction": "fromSchool",
                    "outlookKind": "declared_schedule",
                    "outlookStatusReason": "telemetry_not_fresh",
                    "_targetIdentity": "private-runtime-identity",
                    "_futureRuntimeMetadata": {"value": object()},
                    "trafficSnapshot": {"provider": "synthetic"},
                },
            )
            with path.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                rows = list(reader)

        self.assertNotIn("_targetIdentity", reader.fieldnames or [])
        self.assertNotIn("_futureRuntimeMetadata", reader.fieldnames or [])
        self.assertNotIn("trafficSnapshot", reader.fieldnames or [])
        self.assertEqual([row["observedAt"] for row in rows], ["first", "second"])
        self.assertEqual(rows[1]["outlookKind"], "declared_schedule")

    def test_new_history_headers_exclude_all_underscore_runtime_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            tracker.append_csv(path, {
                "observedAt": "first", "_newRuntimeEvidence": object(),
                "_newRuntimeClock": dt.datetime.now(dt.timezone.utc),
            })
            tracker.append_csv(path, {"observedAt": "second", "_anotherRuntimeObject": object()})
            with path.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                rows = list(reader)
        self.assertEqual(reader.fieldnames, ["observedAt"])
        self.assertEqual(rows, [{"observedAt": "first"}, {"observedAt": "second"}])

    def test_analysis_reports_invalid_utf8_as_a_controlled_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            path.write_bytes(b"observedAt,busLatitude,busLongitude\n\xff\n")

            with self.assertRaisesRegex(tracker.StopTimeError, "Could not analyze"):
                tracker.main(["--analyze-history", str(path)])

    def test_history_append_rejects_symlink_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "target.csv"
            target.write_text("must remain unchanged\n", encoding="utf-8")
            target.chmod(0o640)
            link = root / "history.csv"
            link.symlink_to(target)

            with self.assertRaisesRegex(tracker.StopTimeError, "safe regular file"):
                tracker.append_csv(link, {"observedAt": "synthetic"})

            self.assertEqual(target.read_text(encoding="utf-8"), "must remain unchanged\n")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)

    def test_history_append_rejects_fifo_without_opening_it_as_a_log(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            fifo = Path(temp_dir) / "history.csv"
            os.mkfifo(fifo, mode=0o600)

            with self.assertRaisesRegex(tracker.StopTimeError, "safe regular file"):
                tracker.append_csv(fifo, {"observedAt": "synthetic"})

            self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))

    def test_concurrent_history_appends_keep_one_header_and_all_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                futures = [
                    executor.submit(
                        tracker.append_csv,
                        path,
                        {"observedAt": f"synthetic-{index}", "busLatitude": float(index)},
                    )
                    for index in range(40)
                ]
                for future in futures:
                    future.result()
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))

        self.assertEqual(len(rows), 40)
        self.assertNotIn(None, rows[0])
        self.assertEqual(len({row["observedAt"] for row in rows}), 40)

    def test_history_append_fails_closed_on_an_existing_older_schema(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            tracker.append_csv(path, {"observedAt": "first", "busLatitude": 1.0})
            with self.assertRaisesRegex(tracker.StopTimeError, "missing fields"):
                tracker.append_csv(
                    path,
                    {
                        "observedAt": "second",
                        "busLatitude": 2.0,
                        "trafficEtaMinutes": 6.0,
                    },
                )
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["observedAt"], "first")

    def test_history_append_keeps_existing_header_with_runtime_traffic_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            tracker.append_csv(path, {"observedAt": "first", "busLatitude": 1.0})
            tracker.append_csv(path, {
                "observedAt": "second", "busLatitude": 2.0,
                "issuedAt": "2026-09-23T11:25:18.123456+00:00",
                "trafficProjectedRemainingSeconds": 480.0,
                "trafficProjectionAgeSeconds": 240.0,
                "trafficProjectionAtStop": False,
            })
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 2)
        self.assertEqual(list(rows[0]), ["observedAt", "busLatitude"])
        self.assertEqual(rows[1]["observedAt"], "second")

    def test_post_arrival_append_rejects_a_schema_without_phase_field(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "tail.csv"
            tracker.append_csv(path, {"observedAt": "first", "busLatitude": 1.0})

            with self.assertRaisesRegex(tracker.StopTimeError, "missing required fields"):
                tracker.append_csv(
                    path,
                    {
                        "observedAt": "second",
                        "busLatitude": 2.0,
                        "collectionPhase": "post_arrival_tail",
                    },
                    required_fields=("collectionPhase",),
                )

            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))

        self.assertEqual([row["observedAt"] for row in rows], ["first"])

    def test_history_append_discards_an_interrupted_final_row(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            tracker.append_csv(path, {"observedAt": "first", "busLatitude": 1.0})
            with path.open("ab") as handle:
                handle.write(b'"unterminated\npartial')

            tracker.append_csv(path, {"observedAt": "second", "busLatitude": 2.0})

            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual([row["observedAt"] for row in rows], ["first", "second"])

    def test_history_tail_repair_rejects_an_incomplete_header(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            path.write_bytes(b"observedAt,busLat")

            with self.assertRaisesRegex(tracker.StopTimeError, "incomplete header"):
                tracker.repair_history_csv_tail(path)

            self.assertEqual(path.read_bytes(), b"observedAt,busLat")

    def test_history_tail_is_repaired_before_the_model_reads_the_log(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            tracker.append_csv(path, {"observedAt": "first", "busLatitude": 1.0})
            with path.open("ab") as handle:
                handle.write(b"\xff")

            with patch.object(
                tracker, "keychain_get_password", return_value="synthetic-password"
            ), patch.object(
                tracker, "account_context", side_effect=tracker.StopTimeError("stop")
            ):
                with self.assertRaisesRegex(tracker.StopTimeError, "stop"):
                    tracker.main(
                        [
                            "--email",
                            "parent@example.com",
                            "--student",
                            "Synthetic",
                            "--trip",
                            "to_school",
                            "--watch",
                            "--json",
                            "--log",
                            str(path),
                        ]
                    )

            self.assertTrue(path.read_bytes().endswith(b"\n"))

    def test_invalid_flag_combinations_are_rejected_before_login(self) -> None:
        cases = [
            ("nonfinite interval", "Refusing --interval", ["--interval", "nan"]),
            ("until-arrival without watch", "requires --watch", ["--until-arrival"]),
            (
                "post-arrival log without until-arrival",
                "requires --until-arrival",
                ["--post-arrival-log", "tail.csv"],
            ),
            (
                "post-arrival minutes 1 without until-arrival",
                "requires --until-arrival",
                ["--post-arrival-minutes", "1"],
            ),
            (
                "post-arrival minutes 5 without until-arrival",
                "requires --until-arrival",
                ["--post-arrival-minutes", "5"],
            ),
            (
                "post-arrival minutes out of bounds",
                "between 0 and",
                ["--watch", "--until-arrival", "--post-arrival-minutes", "31"],
            ),
            (
                "state file with list-trips",
                "list-trips",
                ["--state-file", "synthetic-state.json", "--list-trips"],
            ),
            (
                "error log without tracking watch",
                "tracking --watch",
                ["--error-log", "synthetic-errors.log"],
            ),
            (
                "arrival notice without watch and notifications",
                "requires both",
                ["--notify-before", "10"],
            ),
            (
                "arrival notice threshold not a whole minute",
                "positive whole minutes",
                ["--watch", "--notify", "--notify-before", "2.5"],
            ),
            (
                "nonpositive max duration",
                "positive finite",
                ["--watch", "--max-minutes", "0"],
            ),
        ]
        for label, message, argv in cases:
            with self.subTest(label):
                with self.assertRaisesRegex(tracker.StopTimeError, message):
                    tracker.main(argv)

    def test_main_and_post_arrival_logs_must_be_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.csv"
            with self.assertRaisesRegex(tracker.StopTimeError, "different files"):
                tracker.main(
                    [
                        "--watch",
                        "--until-arrival",
                        "--log",
                        str(path),
                        "--post-arrival-log",
                        str(path),
                    ]
                )

    def test_error_log_is_privately_cleared_for_each_new_run(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "morning-errors.log"
            path.write_text("old failure\n", encoding="utf-8")
            path.chmod(0o644)

            tracker.prepare_error_log(path)

            self.assertEqual(path.read_text(encoding="utf-8"), "")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


    def test_doctor_runs_without_requesting_account_credentials(self) -> None:
        report = {"overallState": "ready_waiting_for_first_run", "issues": []}
        output = io.StringIO()
        with patch.object(tracker, "build_doctor_report", return_value=report), patch.object(
            tracker, "keychain_get_password"
        ) as keychain, redirect_stdout(output):
            result = tracker.main(["--doctor", "--json"])

        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue()), report)
        keychain.assert_not_called()

    def test_preflight_reports_only_sanitized_authenticated_health(self) -> None:
        student = {"display_name": "Synthetic Student"}
        trips = [
            {
                "route_label": "PRIVATE-ROUTE",
                "bus": {"bus_label": "PRIVATE-VEHICLE"},
            },
            {"route_label": "SECOND-PRIVATE-ROUTE"},
        ]
        output = io.StringIO()
        with patch.object(
            tracker, "keychain_get_password", return_value="not-a-real-password"
        ), patch.object(
            tracker,
            "account_context",
            return_value=(MagicMock(), student, trips),
        ) as context, redirect_stdout(output):
            result = tracker.main(
                [
                    "--preflight",
                    "--email",
                    "parent@example.test",
                    "--student",
                    "Synthetic",
                    "--json",
                ]
            )

        self.assertEqual(result, 0)
        self.assertEqual(
            json.loads(output.getvalue()), {"status": "ok", "tripCount": 2}
        )
        self.assertNotIn("Synthetic", output.getvalue())
        self.assertNotIn("PRIVATE", output.getvalue())
        context.assert_called_once_with(
            "parent@example.test",
            "not-a-real-password",
            "Synthetic",
            debug=False,
        )

    def test_preflight_rejects_missing_trips(self) -> None:
        with patch.object(
            tracker, "keychain_get_password", return_value="not-a-real-password"
        ), patch.object(
            tracker,
            "account_context",
            return_value=(MagicMock(), {"display_name": "Synthetic"}, []),
        ):
            with self.assertRaisesRegex(tracker.StopTimeError, "no transportation trips"):
                tracker.main(
                    [
                        "--preflight",
                        "--email",
                        "parent@example.test",
                        "--student",
                        "Synthetic",
                        "--json",
                    ]
                )

    def test_preflight_can_check_live_endpoint_without_exposing_trip_data(self) -> None:
        now = dt.datetime.now().astimezone().isoformat()
        trip = {
            "route_label": "PRIVATE-ROUTE",
            "direction": "to_school",
            "bus": {"bus_id": "PRIVATE-VEHICLE"},
            "family_stop": {"latitude": 40.8, "longitude": -104.8},
        }
        client = MagicMock()
        client.get_live_bus.return_value = {
            "bus_id": "PRIVATE-VEHICLE",
            "latitude": 40.81,
            "longitude": -104.81,
            "reported_at": now,
        }
        output = io.StringIO()
        with patch.object(
            tracker, "keychain_get_password", return_value="not-a-real-password"
        ), patch.object(
            tracker,
            "account_context",
            return_value=(client, {"student_id": "PRIVATE-STUDENT"}, [trip]),
        ), redirect_stdout(output):
            result = tracker.main(
                [
                    "--preflight",
                    "--email",
                    "parent@example.test",
                    "--student",
                    "Synthetic",
                    "--trip",
                    "to_school",
                    "--json",
                ]
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(result, 0)
        self.assertEqual(
            payload,
            {
                "status": "ok",
                "tripCount": 1,
                "liveEndpointChecked": True,
                "liveTelemetryState": "fresh",
            },
        )
        self.assertNotIn("PRIVATE", output.getvalue())
        client.get_live_bus.assert_called_once_with(
            {"student_id": "PRIVATE-STUDENT"}, trip
        )

    def test_preflight_distinguishes_successful_endpoint_without_current_fix(self) -> None:
        client = MagicMock()
        client.get_live_bus.return_value = None
        output = io.StringIO()
        with patch.object(
            tracker, "keychain_get_password", return_value="not-a-real-password"
        ), patch.object(
            tracker,
            "account_context",
            return_value=(client, {"student_id": "synthetic"}, [{"direction": "from_school"}]),
        ), redirect_stdout(output):
            result = tracker.main(
                [
                    "--preflight",
                    "--email",
                    "parent@example.test",
                    "--trip",
                    "from_school",
                    "--json",
                ]
            )

        self.assertEqual(result, 0)
        self.assertEqual(
            json.loads(output.getvalue())["liveTelemetryState"],
            "no_current_fix",
        )

    def test_preflight_rejects_tracking_options_before_login(self) -> None:
        with patch.object(tracker, "keychain_get_password") as keychain:
            with self.assertRaisesRegex(tracker.StopTimeError, "only accepts"):
                tracker.main(["--preflight", "--watch"])
        keychain.assert_not_called()

    def test_preflight_does_not_silently_run_password_deletion(self) -> None:
        with patch.object(tracker, "keychain_delete_password") as delete:
            with self.assertRaisesRegex(tracker.StopTimeError, "only accepts"):
                tracker.main(["--preflight", "--forget-password"])
        delete.assert_not_called()

    def test_local_alert_notification_passes_content_as_argv_not_script(self) -> None:
        with patch.object(tracker.sys, "platform", "darwin"), patch.object(tracker.subprocess, "run") as run:
            run.return_value.returncode = 0
            sent = tracker.notify_local_alerts("late_departure;off_learned_route")

        self.assertTrue(sent)
        command = run.call_args.args[0]
        self.assertEqual(command[0], "osascript")
        self.assertIn("--", command)
        self.assertEqual(command[-2], "Stop Time")
        self.assertNotIn("late_departure", command[2])

    def test_arrival_notice_is_rendered_as_generic_local_message(self) -> None:
        with patch.object(tracker.sys, "platform", "darwin"), patch.object(tracker.subprocess, "run") as run:
            run.return_value.returncode = 0
            sent = tracker.notify_local_alerts("arrival_within_10_minutes")

        self.assertTrue(sent)
        command = run.call_args.args[0]
        self.assertEqual(
            command[-1],
            "Bus arrival is predicted within 10 minutes.",
        )

    def test_arrival_notice_includes_local_prediction_window(self) -> None:
        sample = {
            "predictedArrivalAt": "2026-09-08T16:12:00-05:00",
            "predictedArrivalLowAt": "2026-09-08T16:09:00-05:00",
            "predictedArrivalHighAt": "2026-09-08T16:15:00-05:00",
        }
        with patch.object(tracker.sys, "platform", "darwin"), patch.object(tracker.subprocess, "run") as run, patch.object(
            tracker,
            "local_clock_text",
            side_effect=("4:12 PM", "4:09 PM", "4:15 PM"),
        ):
            run.return_value.returncode = 0
            sent = tracker.notify_local_alerts(
                "arrival_within_10_minutes", sample
            )

        self.assertTrue(sent)
        self.assertEqual(
            run.call_args.args[0][-1],
            "Bus arrival is predicted around 4:12 PM (window 4:09 PM–4:15 PM).",
        )

    def test_delay_notifications_include_identity_free_minutes(self) -> None:
        with patch.object(tracker.sys, "platform", "darwin"), patch.object(tracker.subprocess, "run") as run:
            run.return_value.returncode = 0
            sent = tracker.notify_local_alerts(
                "late_route_progress;arrival_later_than_schedule",
                {
                    "routeProgressDelayMinutes": 7.2,
                    "predictedScheduleVarianceMinutes": 8.4,
                },
            )

        self.assertTrue(sent)
        message = run.call_args.args[0][-1]
        self.assertIn("about 7 minutes later than usual", message)
        self.assertIn("about 8 minutes later than schedule", message)
        for private_word in ("student", "school", "route-", "vehicle-"):
            self.assertNotIn(private_word, message.casefold())

    def test_clock_formatter_converts_utc_parser_result_to_local_time(self) -> None:
        parsed = MagicMock()
        parsed.astimezone.return_value.strftime.return_value = "04:12 PM"
        with patch.object(tracker, "parse_server_time", return_value=parsed):
            rendered = tracker.local_clock_text(
                "2026-09-08T16:12:00-05:00"
            )

        self.assertEqual(rendered, "4:12 PM")
        parsed.astimezone.assert_called_once_with()

    def test_terminal_outlook_uses_canonical_fields(self) -> None:
        outlook = OutlookResult(
            outlook_kind="point_forecast",
            status_reason="historical_route",
        )
        output = io.StringIO()
        with redirect_stdout(output):
            tracker.print_outlook(outlook)

        self.assertIn("outlook point_forecast: historical_route", output.getvalue())

    def test_terminal_marks_waiting_arrival_as_earliest(self) -> None:
        outlook = OutlookResult(
            outlook_kind="point_forecast", status_reason="historical_route",
            predicted_arrival_at=dt.datetime(2026, 9, 8, 21, 12, tzinfo=dt.timezone.utc),
            interval_state="waiting_at_preceding_stop",
        )
        output = io.StringIO()
        with redirect_stdout(output):
            tracker.print_outlook(outlook)

        self.assertIn("at the earliest (waiting at preceding stop)", output.getvalue())

    def test_terminal_marks_stale_gps_as_excluded(self) -> None:
        outlook = OutlookResult(
            outlook_kind="insufficient_evidence",
            status_reason="stale_gps",
            provenance={"gps": {"state": "stale"}},
        )
        output = io.StringIO()
        with redirect_stdout(output):
            tracker.print_outlook(outlook)

        rendered = output.getvalue()
        self.assertIn("GPS stale", rendered)

    def test_terminal_renders_used_traffic_and_fetch_timestamp(self) -> None:
        outlook = OutlookResult(
            outlook_kind="point_forecast",
            status_reason="selected",
            method="traffic_adjusted_route",
            provenance={
                "traffic": {
                    "state": "fresh",
                    "disposition": "used",
                    "reasonCodes": [],
                    "fetchedAt": "2026-09-16T21:00:00+00:00",
                    "sourceFixAt": "2026-09-16T20:59:30+00:00",
                }
            },
        )
        output = io.StringIO()
        with redirect_stdout(output):
            tracker.print_outlook(outlook)

        rendered = output.getvalue()
        self.assertIn("method=traffic_adjusted_route", rendered)
        self.assertIn("traffic=used (selected method; state fresh; fetched ", rendered)
        self.assertIn("source fix ", rendered)

    def test_terminal_renders_fresh_excluded_traffic_reason(self) -> None:
        outlook = OutlookResult(
            outlook_kind="point_forecast",
            status_reason="historical_route",
            method="historical_route",
            provenance={
                "traffic": {
                    "state": "fresh",
                    "disposition": "excluded",
                    "reasonCodes": ["insufficient_compatible_traffic_history"],
                    "fetchedAt": "2026-09-16T21:00:00+00:00",
                }
            },
        )
        output = io.StringIO()
        with redirect_stdout(output):
            tracker.print_outlook(outlook)

        rendered = output.getvalue()
        self.assertIn("method=historical_route", rendered)
        self.assertIn("traffic=excluded (insufficient_compatible_traffic_history; state fresh; fetched ", rendered)
        self.assertNotIn("adjust", rendered.casefold())

    def test_terminal_renders_unavailable_traffic_reason_and_last_attempt(self) -> None:
        outlook = OutlookResult(
            outlook_kind="insufficient_evidence",
            status_reason="no_live_gps",
            method="none",
            provenance={
                "traffic": {
                    "state": "unavailable",
                    "disposition": "unavailable",
                    "reasonCodes": ["traffic_not_configured"],
                    "lastAttemptAt": "2026-09-16T21:00:00+00:00",
                }
            },
        )
        output = io.StringIO()
        with redirect_stdout(output):
            tracker.print_outlook(outlook)

        rendered = output.getvalue()
        self.assertIn("method=none", rendered)
        self.assertIn("traffic=unavailable (traffic_not_configured; state unavailable; last attempt ", rendered)

    def test_current_eta_non_json_uses_complete_terminal_rendering(self) -> None:
        outlook = OutlookResult(
            outlook_kind="point_forecast",
            status_reason="historical_route",
            method="historical_route",
            provenance={
                "traffic": {
                    "state": "fresh",
                    "disposition": "excluded",
                    "reasonCodes": ["traffic_not_selected"],
                    "fetchedAt": "2026-09-16T21:00:00+00:00",
                }
            },
        )
        output = io.StringIO()
        with patch.object(
            tracker, "installed_current_eta", return_value={"scope": {}, "currentOutlook": outlook.to_dict(), "lastKnownGoogleEstimate": None}
        ), redirect_stdout(output):
            result = tracker.main(["--current-eta", "from_school"])

        rendered = output.getvalue()
        self.assertEqual(result, 0)
        self.assertIn("method=historical_route", rendered)
        self.assertIn("traffic=excluded (traffic_not_selected; state fresh; fetched ", rendered)

    def test_current_eta_non_json_shows_last_known_before_nontraffic_current(self) -> None:
        current = OutlookResult(
            outlook_kind="declared_schedule", status_reason="schedule_only",
            method="declared_schedule", predicted_arrival_at=dt.datetime(2026, 9, 16, 21, 20, tzinfo=dt.timezone.utc),
        ).to_dict()
        envelope = {
            "scope": {}, "currentOutlook": current,
            "lastKnownGoogleEstimate": {
                "method": "google_traffic", "arrivalAt": "2026-09-16T21:15:00+00:00",
                "state": "traffic_stale", "reason": "traffic_stale", "evidenceAgeSeconds": 240,
            },
        }
        output = io.StringIO()
        with patch.object(tracker, "installed_current_eta", return_value=envelope), redirect_stdout(output):
            self.assertEqual(tracker.main(["--current-eta", "from_school"]), 0)
        rendered = output.getvalue()
        self.assertLess(rendered.index("last-known Google"), rendered.index("outlook declared_schedule"))
        self.assertIn("21:15", rendered)
        self.assertIn("traffic_stale", rendered)

    def test_one_shot_envelope_keeps_older_current_traffic_precedence(self) -> None:
        traffic = OutlookResult(
            outlook_kind="point_forecast", status_reason="google_driving_time",
            method="google_traffic", journey_id="journey-1", direction="fromSchool",
            predicted_arrival_at=dt.datetime(2026, 9, 16, 21, 15, tzinfo=dt.timezone.utc),
            provenance={"traffic": {"state": "fresh", "disposition": "used", "reasonCodes": [], "provider": "synthetic", "method": "traffic_aware", "requestDepartureAt": "2026-09-16T21:05:00+00:00", "fetchedAt": "2026-09-16T21:05:01+00:00", "sourceFixAt": "2026-09-16T21:05:00+00:00", "durationSeconds": 600}},
        )
        fresh = OutlookResult(
            outlook_kind="declared_schedule", status_reason="schedule_only",
            method="declared_schedule", journey_id="journey-1", direction="fromSchool",
            predicted_arrival_at=dt.datetime(2026, 9, 16, 21, 20, tzinfo=dt.timezone.utc),
        )
        journal = MagicMock()
        journal.current_eta_result.return_value = {"scope": {}, "currentOutlook": traffic.to_dict(), "lastKnownGoogleEstimate": None}
        journal.__enter__.return_value = journal
        journal.__exit__.return_value = False
        with patch.object(tracker, "Journal", return_value=journal):
            envelope = tracker.persisted_or_fresh_envelope(fresh, type("Args", (), {"journal": Path("synthetic.sqlite")})())
        self.assertEqual(envelope["currentOutlook"]["method"], "google_traffic")
        self.assertEqual(set(envelope), {"scope", "currentOutlook", "lastKnownGoogleEstimate"})

    def test_persisted_envelope_returns_selector_unchanged_for_nontraffic_and_rejected_fresh(self) -> None:
        canonical = OutlookResult(
            outlook_id="canonical-a", outlook_kind="declared_schedule", status_reason="schedule_only",
            method="declared_schedule", journey_id="journey-a", direction="fromSchool",
            predicted_arrival_at=dt.datetime(2026, 9, 16, 21, 20, tzinfo=dt.timezone.utc),
        ).to_dict()
        fresh = OutlookResult(
            outlook_id="fresh-b", outlook_kind="point_forecast", status_reason="on_demand",
            method="historical_route", journey_id="journey-a", direction="fromSchool",
            issued_at=dt.datetime(2026, 9, 16, 21, 21, tzinfo=dt.timezone.utc),
            predicted_arrival_at=dt.datetime(2026, 9, 16, 21, 30, tzinfo=dt.timezone.utc),
            trigger={"primary": "on_demand", "causes": ["on_demand"], "opportunityKey": "fresh-b"},
        )
        selector = {"scope": {"journeyId": "journey-a"}, "currentOutlook": canonical, "lastKnownGoogleEstimate": None}
        rejected = {"scope": {"journeyId": "journey-a"}, "currentOutlook": None, "lastKnownGoogleEstimate": {"method": "google_traffic", "reason": "traffic_stale"}}
        journal = MagicMock()
        journal.current_eta_result.side_effect = [selector, rejected]
        with patch.object(tracker, "Journal", return_value=journal):
            args = type("Args", (), {"journal": Path("synthetic.sqlite")})()
            result = tracker.persisted_or_fresh_envelope(fresh, args, now=dt.datetime(2026, 9, 16, 21, 22, tzinfo=dt.timezone.utc))
            self.assertIs(result, selector)
            self.assertEqual(result, selector)
            self.assertEqual(result["currentOutlook"], canonical)
            result_rejected = tracker.persisted_or_fresh_envelope(fresh, args, now=dt.datetime(2026, 9, 16, 21, 22, tzinfo=dt.timezone.utc))
            self.assertIs(result_rejected, rejected)
            self.assertIsNone(result_rejected["currentOutlook"])
            self.assertEqual(result_rejected["lastKnownGoogleEstimate"]["reason"], "traffic_stale")

    def test_persisted_one_shot_stale_google_plus_newer_history_keeps_last_known(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite"
            issued = dt.datetime(2026, 9, 16, 21, 0, tzinfo=dt.timezone.utc)
            traffic = OutlookResult(
                outlook_kind="point_forecast", status_reason="google_driving_time", method="google_traffic",
                service_date="2026-09-16", journey_id="journey-1", direction="fromSchool",
                issued_at=issued, evidence_at=issued, estimate_minutes=10,
                predicted_arrival_at=issued + dt.timedelta(minutes=10),
                provenance={"traffic": {"state": "fresh", "disposition": "used", "reasonCodes": [], "provider": "synthetic", "method": "traffic_aware", "requestDepartureAt": issued.isoformat(), "fetchedAt": issued.isoformat(), "sourceFixAt": issued.isoformat(), "durationSeconds": 600}},
            )
            history = OutlookResult(
                outlook_kind="point_forecast", status_reason="historical_route", method="historical_route",
                service_date="2026-09-16", journey_id="journey-1", direction="fromSchool",
                issued_at=issued + dt.timedelta(minutes=1), evidence_at=issued + dt.timedelta(minutes=1), estimate_minutes=12,
                predicted_arrival_at=issued + dt.timedelta(minutes=13),
                provenance={"traffic": {"state": "unavailable", "disposition": "unavailable", "reasonCodes": ["traffic_not_collected"]}},
            )
            journal = Journal(path)
            journal.record_outlook(traffic, IssueDecision(True, True, opportunity_key="traffic"))
            journal.record_outlook(history, IssueDecision(True, True, opportunity_key="history"))
            journal.close()
            args = type("Args", (), {"journal": path})()
            envelope = tracker.persisted_or_fresh_envelope(history, args, now=issued + dt.timedelta(minutes=4))
            self.assertEqual(envelope["currentOutlook"]["method"], "historical_route")
            self.assertEqual(envelope["lastKnownGoogleEstimate"]["arrivalAt"], "2026-09-16T21:10:00+00:00")
            self.assertEqual(envelope["lastKnownGoogleEstimate"]["reason"], "traffic_stale")

    def test_persisted_one_shot_hard_identity_invalidation_does_not_resurrect_google(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite"
            issued = dt.datetime(2026, 9, 16, 21, 0, tzinfo=dt.timezone.utc)
            traffic = OutlookResult(
                outlook_kind="point_forecast", status_reason="google_driving_time", method="google_traffic",
                service_date="2026-09-16", journey_id="journey-1", direction="fromSchool", issued_at=issued, evidence_at=issued,
                estimate_minutes=10, predicted_arrival_at=issued + dt.timedelta(minutes=10),
                provenance={"traffic": {"state": "fresh", "disposition": "used", "reasonCodes": [], "provider": "synthetic", "method": "traffic_aware", "requestDepartureAt": issued.isoformat(), "fetchedAt": issued.isoformat(), "sourceFixAt": issued.isoformat(), "durationSeconds": 600}},
            )
            journal = Journal(path)
            journal.record_outlook(traffic, IssueDecision(True, True, opportunity_key="traffic"))
            journal.record_telemetry({"observedAt": "2026-09-16T21:01:00Z", "receivedAt": "2026-09-16T21:01:00Z", "fixAt": "2026-09-16T21:01:00Z", "serviceDate": "2026-09-16", "direction": "fromSchool", "journeyId": "journey-1", "targetEvent": "geofence", "telemetryState": "fresh", "identityEvidenceState": "mismatched", "predictionState": "blocked"}, direction="fromSchool")
            journal.close()
            args = type("Args", (), {"journal": path})()
            envelope = tracker.persisted_or_fresh_envelope(traffic, args, now=issued + dt.timedelta(minutes=2))
            self.assertEqual(envelope["currentOutlook"]["currentState"], "expired")
            self.assertEqual(envelope["currentOutlook"]["statusReason"], "identity_invalidated")
            self.assertIsNone(envelope["lastKnownGoogleEstimate"])

    def test_persisted_one_shot_uses_injected_clock_at_exact_traffic_age_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite"
            issued = dt.datetime(2026, 9, 16, 21, 0, tzinfo=dt.timezone.utc)
            traffic = OutlookResult(
                outlook_kind="point_forecast", status_reason="google_driving_time", method="google_traffic",
                service_date="2026-09-16", journey_id="journey-1", direction="fromSchool", issued_at=issued, evidence_at=issued,
                estimate_minutes=10, predicted_arrival_at=issued + dt.timedelta(minutes=10),
                provenance={"traffic": {"state": "fresh", "disposition": "used", "reasonCodes": [], "provider": "synthetic", "method": "traffic_aware", "requestDepartureAt": issued.isoformat(), "fetchedAt": issued.isoformat(), "sourceFixAt": issued.isoformat(), "durationSeconds": 600}},
            )
            journal = Journal(path); journal.record_outlook(traffic, IssueDecision(True, True, opportunity_key="traffic")); journal.close()
            args = type("Args", (), {"journal": path})()
            current = tracker.persisted_or_fresh_envelope(traffic, args, now=issued + dt.timedelta(seconds=179))
            stale = tracker.persisted_or_fresh_envelope(traffic, args, now=issued + dt.timedelta(seconds=181))
            self.assertEqual(current["currentOutlook"]["method"], "google_traffic")
            self.assertIsNone(current["lastKnownGoogleEstimate"])
            self.assertEqual(stale["currentOutlook"]["currentState"], "expired")
            self.assertEqual(stale["lastKnownGoogleEstimate"]["reason"], "traffic_stale")


class KeychainTests(unittest.TestCase):
    def test_first_password_prompt_respects_keychain_availability_and_save_choice(self) -> None:
        for platform, answer, should_save in (
            ("darwin", "yes", True),
            ("darwin", "no", False),
            ("linux", None, False),
        ):
            with self.subTest(platform=platform, answer=answer):
                output = io.StringIO()
                with patch.object(credentials.sys, "platform", platform), patch.object(
                    credentials, "SECURITY_BIN", str(Path(__file__))
                ), patch.object(tracker.sys.stdin, "isatty", return_value=True), patch.object(
                    tracker, "keychain_get_password", return_value=None
                ), patch.object(
                    tracker.getpass, "getpass", return_value="synthetic-first-password"
                ) as password_prompt, patch(
                    "builtins.input", return_value=answer
                ) as save_prompt, patch.object(
                    tracker, "keychain_save_password"
                ) as save, patch.object(
                    tracker, "account_context", return_value=(MagicMock(), {}, [{}])
                ) as context, redirect_stdout(output):
                    result = tracker.main([
                        "--preflight", "--email", "parent@example.test",
                        "--student", "Synthetic", "--json",
                    ])

                self.assertEqual(result, 0)
                self.assertEqual(json.loads(output.getvalue()), {"status": "ok", "tripCount": 1})
                password_prompt.assert_called_once_with("Portal password: ")
                context.assert_called_once_with(
                    "parent@example.test", "synthetic-first-password", "Synthetic", debug=False
                )
                if answer is None:
                    save_prompt.assert_not_called()
                else:
                    save_prompt.assert_called_once()
                if should_save:
                    save.assert_called_once_with("parent@example.test", "synthetic-first-password")
                else:
                    save.assert_not_called()
                self.assertNotIn("synthetic-first-password", output.getvalue())

    def test_reads_password_without_exposing_it_in_arguments(self) -> None:
        completed = credentials.subprocess.CompletedProcess([], 0, stdout="stored-password\n", stderr="")
        with patch.object(credentials, "keychain_available", return_value=True), patch.object(
            credentials, "_keychain_run", return_value=completed
        ) as command:
            password = credentials.keychain_get_password("parent@example.com")

        self.assertEqual(password, "stored-password")
        self.assertNotIn("stored-password", command.call_args.args[0])

    def test_saves_password_through_prompt_input_not_process_arguments(self) -> None:
        completed = credentials.subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch.object(credentials, "keychain_available", return_value=True), patch.object(
            credentials, "_keychain_run", return_value=completed
        ) as command:
            credentials.keychain_save_password("parent@example.com", "new-password")

        arguments = command.call_args.args[0]
        self.assertEqual(arguments[-1], "-w")
        self.assertNotIn("new-password", arguments)
        self.assertEqual(command.call_args.kwargs["input_text"], "new-password\nnew-password\n")

    def test_missing_password_returns_none(self) -> None:
        completed = credentials.subprocess.CompletedProcess(
            [], 44, stdout="", stderr="The specified item could not be found in the keychain."
        )
        with patch.object(credentials, "keychain_available", return_value=True), patch.object(
            credentials, "_keychain_run", return_value=completed
        ):
            self.assertIsNone(credentials.keychain_get_password("parent@example.com"))

    def test_deletes_only_matching_service_and_account(self) -> None:
        completed = credentials.subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch.object(credentials, "keychain_available", return_value=True), patch.object(
            credentials, "_keychain_run", return_value=completed
        ) as command:
            self.assertTrue(credentials.keychain_delete_password("parent@example.com"))

        self.assertEqual(
            command.call_args.args[0],
            [
                "delete-generic-password",
                "-a",
                "parent@example.com",
                "-s",
                credentials.KEYCHAIN_SERVICE,
            ],
        )

    def test_google_api_key_round_trips_without_appearing_in_arguments(self) -> None:
        read_result = credentials.subprocess.CompletedProcess(
            [], 0, stdout="synthetic-google-key\n", stderr=""
        )
        with patch.object(credentials, "keychain_available", return_value=True), patch.object(
            credentials, "_keychain_run", return_value=read_result
        ) as command:
            api_key = credentials.keychain_get_google_api_key()

        self.assertEqual(api_key, "synthetic-google-key")
        self.assertNotIn("synthetic-google-key", command.call_args.args[0])

        save_result = credentials.subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch.object(credentials, "keychain_available", return_value=True), patch.object(
            credentials, "_keychain_run", return_value=save_result
        ) as command:
            credentials.keychain_save_google_api_key("synthetic-google-key")

        self.assertNotIn("synthetic-google-key", command.call_args.args[0])
        self.assertEqual(
            command.call_args.kwargs["input_text"],
            "synthetic-google-key\nsynthetic-google-key\n",
        )

    def test_google_api_key_management_does_not_prompt_for_portal_email(self) -> None:
        output = io.StringIO()
        with patch.object(
            tracker.getpass, "getpass", return_value="synthetic-google-key"
        ), patch.object(tracker, "keychain_save_google_api_key") as save, patch(
            "builtins.input"
        ) as prompt, redirect_stdout(output):
            result = tracker.main(["--save-google-api-key"])

        self.assertEqual(result, 0)
        save.assert_called_once_with("synthetic-google-key")
        prompt.assert_not_called()
        self.assertNotIn("synthetic-google-key", output.getvalue())

    def test_traffic_opt_in_without_any_key_fails_before_account_prompt(self) -> None:
        with self.assertRaisesRegex(tracker.StopTimeError, "requires a Google Routes API key"):
            tracker.main(["--traffic-eta", "--no-keychain"])

    def test_traffic_enabled_collector_install_requires_saved_key(self) -> None:
        with patch.object(
            tracker, "keychain_get_google_api_key", return_value=None
        ), patch.object(tracker, "install_collectors") as install:
            with self.assertRaisesRegex(tracker.StopTimeError, "save-google-api-key"):
                tracker.main(
                    [
                        "--install-collectors",
                        "--traffic-eta",
                        "--email",
                        "parent@example.test",
                        "--student",
                        "Synthetic",
                    ]
                )
        install.assert_not_called()

    def test_traffic_enabled_collector_install_uses_keychain_without_forwarding_key(self) -> None:
        with patch.object(
            tracker,
            "keychain_get_google_api_key",
            return_value="synthetic-secret-key",
        ), patch.object(tracker, "install_collectors") as install, redirect_stdout(
            io.StringIO()
        ):
            result = tracker.main(
                [
                    "--install-collectors",
                    "--traffic-eta",
                    "--email",
                    "parent@example.test",
                    "--student",
                    "Synthetic",
                ]
            )

        self.assertEqual(result, 0)
        self.assertTrue(install.call_args.kwargs["traffic_eta"])
        self.assertNotIn(
            "synthetic-secret-key", repr(install.call_args.args) + repr(install.call_args.kwargs)
        )


if __name__ == "__main__":
    unittest.main()
