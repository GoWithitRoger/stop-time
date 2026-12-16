import household_support  # noqa: F401
import datetime as dt
import hashlib
import json
import tempfile
import unittest
from zoneinfo import ZoneInfo
from pathlib import Path
from unittest.mock import patch

from stoptime.forecasting import ForecastIssuancePolicy, IssueDecision, OutlookResult
from stoptime.journal import Journal
from stoptime.evidence import capture_history
import stoptime.evidence as evidence_module
from stoptime.eta_policy import evaluate_route_eta
from stoptime.history import HistoryModel, HistoryPoint
import stoptime.attempts as attempts_module
import stoptime.tracker as tracker_module
from stoptime.attempts import AttemptConfig


UTC = dt.timezone.utc


class PredictionEvidenceTests(unittest.TestCase):
    def test_malformed_release_records_are_reported_without_aborting_runtime_capture(self):
        malformed_records = ("[]", '{"sourceFiles":{"stoptime_tracker.py":[]}}')
        for record_text in malformed_records:
            with self.subTest(record=record_text), tempfile.TemporaryDirectory() as folder:
                base = Path(folder)
                source_root = base / "source"
                home = base / "home"
                release_dir = home / ".local" / "share" / "stop-time" / "runtime-deployments" / "synthetic"
                source_root.mkdir()
                release_dir.mkdir(parents=True)
                (release_dir / "release-record.json").write_text(record_text, encoding="utf-8")
                with patch.object(Path, "home", return_value=home):
                    snapshot = evidence_module._capture_runtime_cached(str(source_root))
                self.assertEqual(snapshot["releaseMetadataState"], "malformed")
                self.assertIsNone(snapshot["releaseId"])
                self.assertEqual(snapshot["sourceArtifactState"], "partial")

    def test_runtime_records_naming_legacy_root_sources_remain_valid(self):
        def runtime(path):
            content = "synthetic = True\n"
            return {"capturedAt": dt.datetime.now(UTC), "releaseId": None, "sourceRevision": None,
                    "dirtySourcePaths": [], "releaseMetadataState": "unavailable",
                    "sourceArtifacts": [{"path": path, "sha256": hashlib.sha256(content.encode()).hexdigest(),
                                         "contentUtf8": content}],
                    "sourceArtifactState": "complete", "pythonImplementation": "CPython",
                    "pythonVersion": "3.13.0", "optimization": 0, "loadedCodeBindings": [],
                    "loadedCodeBindingState": "unknown"}
        evidence_module.normalize_snapshot("runtime", runtime("stoptime/tracker.py"))
        with self.assertRaises(ValueError):
            evidence_module.normalize_snapshot("runtime", runtime("stoptime/unlisted.py"))
        captured = evidence_module._capture_runtime_cached(str(Path(evidence_module.__file__).resolve().parent.parent))
        paths = {item["path"] for item in captured["sourceArtifacts"]}
        self.assertEqual(captured["sourceArtifactState"], "complete")
        self.assertIn("stoptime/tracker.py", paths)

    def test_startup_runtime_freeze_fails_open_on_malformed_ancillary_error(self):
        with patch.object(evidence_module, "_capture_runtime_cached", side_effect=AttributeError("malformed record")):
            self.assertIsNone(evidence_module.freeze_runtime_sources())

    def test_malformed_runtime_release_metadata_marks_attempt_incomplete(self):
        with tempfile.TemporaryDirectory() as folder:
            now = dt.datetime.now(UTC)
            key = "sched:journey-synthetic:geofence:29579040"
            outlook = OutlookResult(
                service_date="2026-10-18", direction="fromSchool", journey_id="journey-synthetic",
                issued_at=now, evidence_at=now, outlook_kind="point_forecast", estimate_minutes=5,
                predicted_arrival_at=now + dt.timedelta(minutes=5), method="historical_route",
                evidence_status="current", status_reason="selected",
                provenance={"target": {"identityHash": "a" * 64}},
                trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": key},
            )
            runtime_id, runtime_json = evidence_module.normalize_snapshot("runtime", {
                "capturedAt": now, "releaseId": None, "sourceRevision": None,
                "dirtySourcePaths": [], "releaseMetadataState": "malformed",
                "sourceArtifacts": [], "sourceArtifactState": "complete",
                "pythonImplementation": "CPython", "pythonVersion": "3.13.0",
                "optimization": 0, "loadedCodeBindings": [], "loadedCodeBindingState": "complete",
            })
            runtime = evidence_module.NormalizedSnapshot("runtime", runtime_id, runtime_json)
            decision = IssueDecision(True, True, primary_cause="scheduled",
                                     causes=("scheduled",), opportunity_key=key)
            with patch.object(attempts_module, "capture_prediction_runtime", return_value=runtime):
                attempts_module.record_prediction_attempt(
                    Path(folder) / "journal.sqlite", producer="tracker", attempted_at=now,
                    outlook=outlook, decision=decision, sample={}, history_model=None,
                    config=AttemptConfig(traffic_max_age_seconds=None, traffic_max_requests=None, poll_interval_seconds=30),
                )
            journal = Journal(Path(folder) / "journal.sqlite", read_only=True)
            try:
                export = journal.prediction_evidence(as_of=dt.datetime.now(UTC) + dt.timedelta(seconds=2))
                self.assertIn("runtime_release_metadata_malformed", export["attempts"][0]["limitations"])
            finally:
                journal.close()

    def test_runtime_snapshot_binds_loaded_entrypoint_to_retained_source(self):
        now = dt.datetime.now(UTC)
        outlook = OutlookResult(
            service_date=now.date().isoformat(), direction="fromSchool",
            journey_id="journey-synthetic", issued_at=now,
            trigger={"primary": "scheduled", "causes": ["scheduled"],
                     "opportunityKey": "sched:journey-synthetic:geofence:1"},
        )
        ForecastIssuancePolicy().decide(outlook, ["scheduled"], now)
        snapshot = evidence_module.capture_runtime(
            now=now, callables={"policy.decide": ForecastIssuancePolicy.decide}
        )
        payload = json.loads(snapshot.payload_json)
        binding = payload["loadedCodeBindings"][0]
        self.assertEqual(binding["state"], "matched")
        self.assertEqual(payload["loadedCodeBindingState"], "complete")
        self.assertEqual(payload["pythonImplementation"], "CPython")
        self.assertTrue(payload["pythonVersion"])
        self.assertIsInstance(payload["optimization"], int)

    def test_same_code_and_settings_captured_at_different_times_share_one_snapshot(self):
        # Every service start recaptures ~0.8 MB of loaded source; identical
        # code and settings must not store a new copy per restart.
        earlier = dt.datetime(2026, 10, 27, 13, 0, tzinfo=UTC)
        later = earlier + dt.timedelta(hours=3)
        base = {"releaseId": "synthetic", "sourceRevision": None, "dirtySourcePaths": [],
                "releaseMetadataState": "unavailable", "sourceArtifacts": [],
                "sourceArtifactState": "complete"}
        first = evidence_module.normalize_snapshot("runtime", {**base, "capturedAt": earlier})
        second = evidence_module.normalize_snapshot("runtime", {**base, "capturedAt": later})
        self.assertEqual(first[0], second[0])
        changed = evidence_module.normalize_snapshot("runtime", {**base, "releaseId": "other", "capturedAt": later})
        self.assertNotEqual(first[0], changed[0])
        config = {"effective": {"trafficEnabled": True, "pollIntervalSeconds": 30}}
        self.assertEqual(evidence_module.normalize_snapshot("config", {**config, "capturedAt": earlier})[0],
                         evidence_module.normalize_snapshot("config", {**config, "capturedAt": later})[0])

    def test_runtime_binding_marks_changed_retained_source_as_mismatch(self):
        original_capture = evidence_module._capture_runtime_cached
        original_payload = original_capture(str(Path(evidence_module.__file__).resolve().parent.parent))
        payload = dict(original_payload)
        artifacts = [dict(artifact) for artifact in payload["sourceArtifacts"]]
        eta_source = next(item for item in artifacts if item["path"] == "stoptime/eta_policy.py")
        eta_source["contentUtf8"] += "\ndef evaluate_route_eta(*args, **kwargs):\n    return None\n"
        import hashlib
        eta_source["sha256"] = hashlib.sha256(eta_source["contentUtf8"].encode("utf-8")).hexdigest()
        payload["sourceArtifacts"] = artifacts
        with patch.object(evidence_module, "_capture_runtime_cached", return_value=payload):
            snapshot = evidence_module.capture_runtime(
                now=dt.datetime.now(UTC), callables={"eta.evaluate_route_eta": evaluate_route_eta}
            )
        runtime = json.loads(snapshot.payload_json)
        self.assertEqual(runtime["loadedCodeBindings"][0]["state"], "mismatch")
        self.assertEqual(runtime["loadedCodeBindingState"], "partial")

    def test_loaded_history_snapshot_is_cached_without_rereading_model(self):
        now = dt.datetime.now(UTC)
        point = HistoryPoint(
            session_id=("2026-10-17", "synthetic-route", "fromschool", "run", "target", "journey"),
            observed_at=now - dt.timedelta(days=1), fix_at=now - dt.timedelta(days=1),
            route_code="synthetic-route", trip_type="fromschool", latitude=40.8,
            longitude=-104.8, remaining_minutes=4.0, traffic_eta_minutes=None,
            trend_eta_minutes=None, origin_latitude=40.7, origin_longitude=-104.7,
            target_identity="geo:40.8000,-104.8000",
        )
        model = HistoryModel([point], 1, local_timezone=UTC)
        first = capture_history(model, now)
        second = capture_history(model, now + dt.timedelta(minutes=1))
        self.assertIs(first, second)
        self.assertEqual(first.kind, "history")
        self.assertIn('"latitude":40.8', first.payload_json)
        self.assertIn('"sessionId":["2026-10-17"', first.payload_json)

    def test_rebuilt_history_model_with_same_points_reuses_snapshot_identity(self):
        # The forecast service rebuilds its model every heartbeat; identical
        # training points must not store a new multi-megabyte snapshot each time.
        now = dt.datetime.now(UTC)

        def model(remaining):
            point = HistoryPoint(
                session_id=("2026-10-17", "synthetic-route", "fromschool", "run", "target", "journey"),
                observed_at=now - dt.timedelta(days=1), fix_at=now - dt.timedelta(days=1),
                route_code="synthetic-route", trip_type="fromschool", latitude=40.8,
                longitude=-104.8, remaining_minutes=remaining, traffic_eta_minutes=None,
                trend_eta_minutes=None, origin_latitude=40.7, origin_longitude=-104.7,
                target_identity="geo:40.8000,-104.8000",
            )
            return HistoryModel([point], 1, local_timezone=UTC)

        first = capture_history(model(4.0), now)
        rebuilt = capture_history(model(4.0), now + dt.timedelta(minutes=5))
        changed = capture_history(model(5.0), now + dt.timedelta(minutes=10))
        self.assertEqual(first.snapshot_id, rebuilt.snapshot_id)
        self.assertNotEqual(first.payload_json, rebuilt.payload_json)
        self.assertNotEqual(first.snapshot_id, changed.snapshot_id)

    def test_outcome_and_lifecycle_event_export_exact_target_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                now = dt.datetime.now(UTC)
                day = now.astimezone(ZoneInfo("America/Chicago")).date().isoformat()  # the synthetic household zone
                identity_hash = "b" * 64
                journal.record_outcome(
                    now, observed_at=now, service_date=day, direction="fromSchool",
                    target_event="geofence", journey_id="journey-synthetic",
                    source="gps", target_identity_hash=identity_hash,
                )
                journal.record_event(
                    "collection_started", occurred_at=now, journey_id="journey-synthetic",
                    service_date=day, direction="fromSchool",
                    metadata={"targetIdentityHash": identity_hash},
                )
                exported = journal.prediction_evidence(as_of=now + dt.timedelta(seconds=2))
                self.assertEqual(exported["outcomes"][0]["target_identity_hash"], identity_hash)
                event = next(row for row in exported["events"] if row["event_type"] == "collection_started")
                self.assertEqual(json.loads(event["metadata_json"])["targetIdentityHash"], identity_hash)
            finally:
                journal.close()

    def test_attempt_snapshots_export_as_of_and_reconcile_only_later_receipt(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                attempted = dt.datetime.now(UTC)
                key = "sched:journey-synthetic:geofence:29579040"
                outlook = OutlookResult(
                    service_date="2026-10-18", direction="fromSchool",
                    journey_id="journey-synthetic", issued_at=attempted,
                    evidence_at=attempted, outlook_kind="point_forecast",
                    estimate_minutes=5,
                    predicted_arrival_at=attempted + dt.timedelta(minutes=5),
                    method="historical_route", evidence_status="current",
                    status_reason="selected",
                    calibration={"state": "not_released", "version": None,
                                 "nominalCoveragePercent": None, "cohort": None},
                    provenance={"gps": {"fixAt": attempted.isoformat()},
                                "target": {"identityHash": "a" * 64},
                                "traffic": {"state": "unavailable", "disposition": "unavailable",
                                            "reasonCodes": ["traffic_not_collected"]}},
                    trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": key},
                )
                decision = IssueDecision(
                    True, True, primary_cause="scheduled", causes=("scheduled",),
                    opportunity_key=key,
                )
                attempt_id = journal.record_prediction_attempt(
                    producer="tracker", attempted_at=attempted,
                    scope={
                        "serviceDate": "2026-10-18", "direction": "fromSchool",
                        "journeyId": "journey-synthetic", "targetEvent": "geofence",
                        "targetIdentityHash": "a" * 64,
                    },
                    snapshots={
                        "inputs": {"capturedAt": attempted.isoformat(), "sample": {"busLatitude": 40.8}},
                        "history": {"capturedAt": attempted.isoformat(), "trainingPoints": []},
                        "runtime": {"capturedAt": attempted.isoformat(), "sourceArtifacts": [],
                                    "sourceArtifactState": "complete"},
                        "config": {"capturedAt": attempted.isoformat(), "effective": {"trafficEnabled": False}},
                    },
                    outlook=outlook, decision=decision,
                    reconstruction_scope="captured_normalized_inputs",
                )
                before = journal.prediction_evidence(as_of=dt.datetime.now(UTC) + dt.timedelta(seconds=1))
                self.assertEqual(before["attempts"][0]["attemptId"], attempt_id)
                self.assertEqual(before["attempts"][0]["persistence"]["state"], "persistence_unconfirmed")
                self.assertEqual(len(before["snapshots"]), 4)

                receipt = journal.record_outlook(outlook, decision)
                after_time = dt.datetime.now(UTC) + dt.timedelta(seconds=1)
                after = journal.prediction_evidence(as_of=after_time)
                self.assertEqual(after["attempts"][0]["persistence"]["state"], "persisted_after_attempt")
                self.assertEqual(after["attempts"][0]["persistence"]["receiptId"], receipt["outlookId"])
                self.assertEqual(len(after["forecasts"]), 1)
            finally:
                journal.close()

    def test_receipt_join_requires_same_known_target_identity_hash(self):
        for attempt_hash in ("a" * 64, None):
            with self.subTest(attempt_hash=attempt_hash), tempfile.TemporaryDirectory() as folder:
                journal = Journal(Path(folder) / "journal.sqlite")
                try:
                    attempted = dt.datetime.now(UTC)
                    key = "sched:journey-synthetic:geofence:29579040"
                    outlook = OutlookResult(
                        service_date="2026-10-18", direction="fromSchool",
                        journey_id="journey-synthetic", issued_at=attempted,
                        evidence_at=attempted, outlook_kind="point_forecast", estimate_minutes=5,
                        predicted_arrival_at=attempted + dt.timedelta(minutes=5),
                        method="historical_route", evidence_status="current", status_reason="selected",
                        calibration={"state": "not_released", "version": None,
                                     "nominalCoveragePercent": None, "cohort": None},
                        provenance={"target": {"identityHash": "b" * 64},
                                    "traffic": {"state": "unavailable", "disposition": "unavailable",
                                                "reasonCodes": ["traffic_not_collected"]}},
                        trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": key},
                    )
                    decision = IssueDecision(True, True, primary_cause="scheduled",
                                             causes=("scheduled",), opportunity_key=key)
                    journal.record_prediction_attempt(
                        producer="tracker", attempted_at=attempted,
                        scope={"serviceDate": "2026-10-18", "direction": "fromSchool",
                               "journeyId": "journey-synthetic", "targetEvent": "geofence",
                               "targetIdentityHash": attempt_hash},
                        snapshots={}, outlook=outlook, decision=decision,
                        reconstruction_scope="captured_normalized_inputs",
                    )
                    journal.record_outlook(outlook, decision)
                    exported = journal.prediction_evidence(
                        as_of=dt.datetime.now(UTC) + dt.timedelta(seconds=2)
                    )
                    persistence = exported["attempts"][0]["persistence"]
                    self.assertEqual(persistence["state"], "persistence_unconfirmed")
                    self.assertIsNone(persistence["receiptId"])
                    self.assertIn("receipt_target_identity_unverified", exported["limitations"])
                finally:
                    journal.close()

    def test_capture_preparation_failure_does_not_block_forecast_write(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite"
            now = dt.datetime.now(UTC)
            key = "sched:journey-synthetic:geofence:29579040"
            outlook = OutlookResult(
                service_date="2026-10-18", direction="fromSchool", journey_id="journey-synthetic",
                issued_at=now, evidence_at=now, outlook_kind="point_forecast", estimate_minutes=5,
                predicted_arrival_at=now + dt.timedelta(minutes=5), method="historical_route",
                evidence_status="current", status_reason="selected",
                calibration={"state": "not_released", "version": None,
                             "nominalCoveragePercent": None, "cohort": None},
                provenance={"target": {"identityHash": "a" * 64},
                            "traffic": {"state": "unavailable", "disposition": "unavailable",
                                        "reasonCodes": ["traffic_not_collected"]}},
                trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": key},
            )
            decision = IssueDecision(True, True, primary_cause="scheduled",
                                     causes=("scheduled",), opportunity_key=key)
            with patch.object(attempts_module, "capture_prediction_runtime",
                              side_effect=RuntimeError("synthetic source capture failure")):
                attempts_module.record_prediction_attempt(
                    path, producer="tracker", attempted_at=now, outlook=outlook,
                    decision=decision, sample={}, history_model=None,
                    config=AttemptConfig(traffic_max_age_seconds=None, traffic_max_requests=None, poll_interval_seconds=30),
                )
            tracker_module._persist_issued_outlook(path, outlook, decision, now=now)
            journal = Journal(path, read_only=True)
            try:
                exported = journal.prediction_evidence(as_of=dt.datetime.now(UTC) + dt.timedelta(seconds=2))
                self.assertEqual(len(exported["forecasts"]), 1)
                self.assertEqual(exported["attempts"], [])
                self.assertIn("prediction_attempt_capture_incomplete", exported["limitations"])
                failures = [row for row in exported["events"] if row["event_type"] == "journal_failure"]
                self.assertEqual(len(failures), 1)
                self.assertEqual(json.loads(failures[0]["metadata_json"])["reason"],
                                 "prediction_evidence_capture_failed")
            finally:
                journal.close()

    def test_snapshot_allowlist_rejects_credentials_and_export_keeps_legacy_limitation(self):
        with tempfile.TemporaryDirectory() as folder:
            journal_path = Path(folder) / "journal.sqlite"
            journal = Journal(journal_path)
            try:
                with self.assertRaises(ValueError):
                    journal.record_prediction_attempt(
                        producer="tracker", attempted_at=dt.datetime(2026, 10, 18, tzinfo=UTC),
                        scope={"serviceDate": "2026-10-18", "direction": "fromSchool",
                               "journeyId": None, "targetEvent": "geofence",
                               "targetIdentityHash": None},
                        snapshots={"config": {"capturedAt": "2026-10-18T00:00:00Z",
                                               "apiKey": "must-not-be-stored"}},
                        outlook=None, decision={"shouldIssue": False},
                        reconstruction_scope="captured_normalized_inputs",
                    )
            finally:
                journal.close()

            # A legacy read-only journal remains usable but cannot claim capture coverage.
            import sqlite3
            db = sqlite3.connect(journal_path)
            db.execute("DROP TABLE prediction_attempts")
            db.execute("DROP TABLE evidence_snapshots")
            db.commit()
            db.close()
            readonly = Journal(journal_path, read_only=True)
            try:
                exported = readonly.prediction_evidence(as_of=dt.datetime(2026, 10, 19, tzinfo=UTC))
                self.assertIn("evidence_tables_unavailable", exported["limitations"])
                self.assertEqual(exported["attempts"], [])
            finally:
                readonly.close()

    def test_attempt_and_snapshots_rollback_together_on_partial_write(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                journal._db.execute(
                    "CREATE TRIGGER reject_prediction_attempt BEFORE INSERT ON prediction_attempts "
                    "BEGIN SELECT RAISE(ABORT, 'synthetic attempt write failure'); END"
                )
                with self.assertRaisesRegex(Exception, "synthetic attempt write failure"):
                    journal.record_prediction_attempt(
                        producer="tracker", attempted_at=dt.datetime.now(UTC),
                        scope={"serviceDate": "2026-10-18", "direction": "fromSchool",
                               "journeyId": "journey-synthetic", "targetEvent": "geofence",
                               "targetIdentityHash": None},
                        snapshots={"config": {"capturedAt": dt.datetime.now(UTC),
                                               "effective": {"trafficEnabled": False}}},
                        outlook=None, decision={"shouldIssue": False},
                        reconstruction_scope="captured_normalized_inputs",
                    )
                self.assertEqual(journal._db.execute("SELECT count(*) FROM evidence_snapshots").fetchone()[0], 0)
                self.assertEqual(journal._db.execute("SELECT count(*) FROM prediction_attempts").fetchone()[0], 0)
            finally:
                journal.close()


if __name__ == "__main__":
    unittest.main()
