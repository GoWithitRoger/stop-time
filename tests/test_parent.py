import household_support  # noqa: F401
from household_support import use_household
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stoptime.journal import Journal
from stoptime.parent import iso, load_publish_config, project_outlook, publish, snapshot
from stoptime.predeparture_service import read_emitted, write_private
from stoptime.reminders import capture_eta

NOW = dt.datetime(2026, 9, 30, 21, 0, tzinfo=dt.timezone.utc)


def current_outlook(method="route_history_current"):
    return {"outlookKind": "point_forecast", "currentState": "current", "method": method,
            "issuedAt": iso(NOW), "predictedArrivalAt": iso(NOW + dt.timedelta(minutes=20)),
            "predictedArrivalLowAt": iso(NOW + dt.timedelta(minutes=18)),
            "predictedArrivalHighAt": iso(NOW + dt.timedelta(minutes=23)), "intervalState": "provisional",
            "provenance": {"gps": {"fixAt": iso(NOW)}, "traffic": {"disposition": "available"}},
            "privateLocation": "private-school-name", "journeyId": "private-identity"}


class ParentSnapshotTests(unittest.TestCase):
    def test_traffic_summary_attaches_only_to_successful_projection(self):
        outlook = current_outlook("route_traffic_current")
        outlook["provenance"]["identity"] = {"state": "matched"}
        outlook["provenance"]["traffic"] = {
            "disposition": "used", "provider": "google_routes", "method": "traffic_aware",
            "state": "fresh", "sourceKind": "current_fix", "sourceFixAt": iso(NOW),
            "requestedAt": iso(NOW), "fetchedAt": iso(NOW),
            "providerDepartureAt": iso(NOW), "departureHypothesisAt": iso(NOW),
            "durationSeconds": 900, "staticDurationSeconds": 600}
        result = project_outlook({}, outlook, NOW)
        self.assertEqual(result["trafficSummary"], {"level": "heavy", "timing": "current"})
        self.assertEqual(result["trafficCheckedAt"], iso(NOW))
        self.assertNotIn("durationSeconds", result)
        old = project_outlook({}, outlook, NOW + dt.timedelta(minutes=5))
        self.assertEqual(old["trafficSummary"], result["trafficSummary"])
        self.assertEqual(old["trafficCheckedAt"], iso(NOW))
        outlook["provenance"]["traffic"]["disposition"] = "excluded"
        self.assertNotIn("trafficSummary", project_outlook({}, outlook, NOW))

    def test_empty_read_creates_no_journal_and_does_not_assume_no_service(self):
        with tempfile.TemporaryDirectory() as directory:
            result = snapshot(Path(directory), NOW)
            self.assertFalse(list(Path(directory).iterdir()))
            self.assertEqual(result["trips"]["fromSchool"]["state"], "waiting")
            self.assertIsNone(result["trips"]["fromSchool"]["arrival"])
            self.assertEqual(result["trips"]["fromSchool"]["collectorHealth"]["state"], "collector_stalled")
            self.assertIsNone(result["trips"]["fromSchool"]["collectorHealth"]["lastSuccessAt"])

    def test_snapshot_carries_only_the_household_contact(self):
        with tempfile.TemporaryDirectory() as directory, use_household({"contact": {"name": "Pat", "email": "pat@example.org"}}):
            result = snapshot(Path(directory), NOW)
        self.assertEqual(result["contact"], {"name": "Pat", "email": "pat@example.org"})

    def test_allowlist_and_original_fix_expiry(self):
        result = project_outlook({"lastSuccessfulApiAt": iso(NOW)}, current_outlook(), NOW)
        self.assertEqual(result["basis"], "movement_history")
        # 180 s fix limit (the collector's fresh-fix limit) plus one publish and one page refresh for its replacement.
        self.assertEqual(result["expiresAt"], iso(NOW + dt.timedelta(seconds=240)))
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("provenance", result)

    def test_slow_provider_fix_the_collector_accepts_stays_live(self):
        # Morning 2026-11-13: fixes arrived 130-175 s old and every estimate was
        # shown as "Last estimate" although the collector considered them fresh.
        outlook = current_outlook()
        outlook["provenance"]["gps"]["fixAt"] = iso(NOW - dt.timedelta(seconds=150))
        result = project_outlook({}, outlook, NOW)
        self.assertEqual(result["state"], "live")
        self.assertEqual(result["expiresAt"], iso(NOW + dt.timedelta(seconds=90)))
        outlook["provenance"]["gps"]["fixAt"] = iso(NOW - dt.timedelta(seconds=200))
        self.assertEqual(project_outlook({}, outlook, NOW + dt.timedelta(seconds=60))["state"], "stale")

    def test_aging_evidence_keeps_original_estimate_and_issue_clock(self):
        outlook = current_outlook()
        result = project_outlook({"lastSuccessfulApiAt": iso(NOW + dt.timedelta(minutes=5))}, outlook, NOW + dt.timedelta(minutes=5))
        self.assertEqual(result["state"], "stale")
        self.assertEqual(result["arrival"]["pointAt"], outlook["predictedArrivalAt"])
        self.assertEqual(result["arrival"]["lowAt"], outlook["predictedArrivalLowAt"])
        self.assertEqual(result["updatedAt"], iso(NOW))
        self.assertEqual(result["expiresAt"], iso(NOW + dt.timedelta(seconds=240)))

    def test_delivery_allowance_extends_only_the_published_expiry(self):
        # The page keeps an on-time estimate while its replacement is in transit,
        # but the publisher still labels evidence by its own age limit.
        outlook = current_outlook()
        self.assertEqual(project_outlook({}, outlook, NOW + dt.timedelta(seconds=150))["state"], "live")
        late = project_outlook({}, outlook, NOW + dt.timedelta(seconds=200))
        self.assertEqual(late["state"], "stale")
        self.assertEqual(late["expiresAt"], iso(NOW + dt.timedelta(seconds=240)))
        # A clock the estimate cannot outlive is never extended.
        outlook["predictedArrivalAt"] = outlook["predictedArrivalLowAt"] = iso(NOW + dt.timedelta(seconds=140))
        outlook["predictedArrivalHighAt"] = iso(NOW + dt.timedelta(seconds=150))
        self.assertEqual(project_outlook({}, outlook, NOW)["expiresAt"], iso(NOW + dt.timedelta(seconds=150)))

    def test_passed_prediction_remains_unconfirmed_with_original_clocks(self):
        outlook = current_outlook()
        result = project_outlook({}, outlook, NOW + dt.timedelta(minutes=30))
        self.assertEqual(result["state"], "stale")
        self.assertEqual(result["notice"], "arrival_unknown")
        self.assertEqual(result["arrival"]["pointAt"], outlook["predictedArrivalAt"])
        self.assertEqual(result["updatedAt"], outlook["issuedAt"])

    def test_old_used_traffic_is_retained_without_promoting_available_traffic(self):
        outlook = current_outlook("route_traffic_current")
        outlook["provenance"]["traffic"] = {"disposition": "used", "fetchedAt": iso(NOW - dt.timedelta(minutes=10))}
        result = project_outlook({}, outlook, NOW)
        self.assertEqual(result["basis"], "movement_traffic")
        self.assertEqual(result["state"], "stale")
        self.assertIsNotNone(result["arrival"])
        outlook["provenance"]["traffic"]["disposition"] = "available"
        self.assertIsNone(project_outlook({}, outlook, NOW)["arrival"])

    def test_hard_identity_route_and_day_invalidation_stays_authoritative(self):
        for field in ["identity", "route", "lifecycle"]:
            outlook = current_outlook()
            outlook["provenance"][field] = {"state": "mismatched"} if field == "identity" else {"state": "incompatible"} if field == "route" else {"assignmentChanged": True}
            self.assertIsNone(project_outlook({}, outlook, NOW)["arrival"])
        outlook = current_outlook()
        outlook["serviceDate"] = "2026-09-29"
        self.assertIsNone(project_outlook({}, outlook, NOW)["arrival"])

    def test_declared_schedule_is_never_an_eta(self):
        outlook = current_outlook("declared_schedule")
        outlook["outlookKind"] = "declared_schedule"
        self.assertIsNone(project_outlook({}, outlook, NOW)["arrival"])

    def test_available_traffic_is_not_used_traffic(self):
        result = project_outlook({}, current_outlook("route_traffic_current"), NOW)
        self.assertIsNone(result["arrival"])
        self.assertEqual(result["basis"], "none")

    def test_original_provider_source_fix_is_a_valid_movement_clock(self):
        outlook = current_outlook("google_traffic")
        outlook["provenance"].pop("gps")
        outlook["provenance"]["traffic"] = {"disposition": "used", "fetchedAt": iso(NOW - dt.timedelta(minutes=10)),
                                             "sourceFixAt": iso(NOW - dt.timedelta(minutes=10))}
        result = project_outlook({}, outlook, NOW)
        self.assertEqual(result["state"], "stale")
        self.assertEqual(result["basis"], "movement_traffic")
        self.assertEqual(result["trafficCheckedAt"], iso(NOW - dt.timedelta(minutes=10)))
        self.assertEqual(result["arrival"]["pointAt"], outlook["predictedArrivalAt"])

    def test_conditional_window_keeps_original_hypothetical_departure(self):
        outlook = current_outlook("route_traffic_conditional")
        outlook.update(outlookKind="bounds_only", predictedArrivalAt=None)
        outlook["provenance"]["traffic"] = {"disposition": "used", "fetchedAt": iso(NOW)}
        outlook["provenance"]["remainingJourney"] = {"departureAssumedAt": iso(NOW - dt.timedelta(minutes=1))}
        result = project_outlook({}, outlook, NOW)
        self.assertEqual(result["state"], "conditional")
        self.assertEqual(result["assumedDepartureAt"], iso(NOW - dt.timedelta(minutes=1)))
        self.assertIsNone(result["arrival"]["pointAt"])

    def test_paused_source_reads_exact_scope_and_retains_original_forecast(self):
        run = {"serviceDate": "2026-09-30", "direction": "fromSchool", "journeyId": "private",
               "assignmentTargetHash": "private", "phase": "tracking", "arrivalConfirmed": False,
               "updatedAt": iso(NOW - dt.timedelta(minutes=6)), "lastSuccessfulApiAt": iso(NOW)}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "observations.sqlite3").touch()
            with patch("stoptime.parent.read_run_state", return_value=run), patch("stoptime.parent.Journal") as factory:
                outlook = {**current_outlook(), "journeyId": "private"}
                factory.return_value.current_eta_result.return_value = {"currentOutlook": outlook}
                result = snapshot(path, NOW)
                factory.assert_called_once_with(path / "observations.sqlite3", read_only=True)
                factory.return_value.current_eta_result.assert_called_once_with("private", "2026-09-30", "fromSchool", "geofence", now=NOW)
                retained = result["trips"]["fromSchool"]
                self.assertEqual(retained["state"], "stale")
                self.assertEqual(retained["notice"], "updates_paused")
                self.assertEqual(retained["arrival"]["pointAt"], outlook["predictedArrivalAt"])
                self.assertEqual(retained["updatedAt"], outlook["issuedAt"])

    def test_no_service_run_is_authoritative_without_a_journal(self):
        run = {"serviceDate": "2026-09-30", "direction": "fromSchool", "phase": "completed", "exitReason": "no_service"}
        with tempfile.TemporaryDirectory() as directory:
            with patch("stoptime.parent.read_run_state", return_value=run):
                result = snapshot(Path(directory), NOW)
        self.assertEqual(result["trips"]["fromSchool"]["state"], "no_service")
        self.assertIsNone(result["trips"]["fromSchool"]["arrival"])

    def test_run_identity_quarantine_cannot_retain_an_old_forecast(self):
        run = {"serviceDate": "2026-09-30", "direction": "fromSchool", "journeyId": "private",
               "assignmentTargetHash": "private", "phase": "tracking", "lastTelemetryState": "quarantined",
               "updatedAt": iso(NOW), "lastSuccessfulApiAt": iso(NOW)}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "observations.sqlite3").touch()
            with patch("stoptime.parent.read_run_state", return_value=run), patch("stoptime.parent.Journal") as factory:
                result = snapshot(path, NOW)
                factory.return_value.current_eta_result.assert_not_called()
                factory.return_value.last_useful_eta.assert_not_called()
        self.assertIsNone(result["trips"]["fromSchool"]["arrival"])

    def test_exact_scope_and_completed_arrival(self):
        run = {"serviceDate": "2026-09-30", "direction": "fromSchool", "journeyId": "private",
               "assignmentTargetHash": "private", "phase": "completed", "arrivalConfirmed": True, "lastTelemetryState": "quarantined",
               "updatedAt": iso(NOW), "lastSuccessfulApiAt": iso(NOW)}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "observations.sqlite3").touch()
            with patch("stoptime.parent.read_run_state", return_value=run), patch("stoptime.parent.Journal") as factory:
                factory.return_value.confirmed_arrival_outcome.return_value = {"actual_at": iso(NOW)}
                result = snapshot(path, NOW)
                factory.return_value.confirmed_arrival_outcome.assert_called_once_with("private", "2026-09-30", "fromSchool")
                self.assertEqual(result["trips"]["fromSchool"]["state"], "arrived")
                self.assertIsNone(result["trips"]["fromSchool"]["arrival"])

    def test_real_read_only_arrival_is_exact_scoped_and_corrected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.sqlite3"
            journal = Journal(path)
            first = journal.record_outcome("16:00", service_date="2026-09-30", direction="fromSchool", target_event="geofence", journey_id="synthetic-journey")
            journal.record_outcome("16:01", service_date="2026-09-30", direction="fromSchool", target_event="geofence", journey_id="synthetic-journey", correction_of=first)
            journal.close()
            journal = Journal(path, read_only=True)
            self.assertIsNone(journal.confirmed_arrival_outcome("another-journey", "2026-09-30", "fromSchool"))
            result = journal.confirmed_arrival_outcome("synthetic-journey", "2026-09-30", "fromSchool")
            self.assertEqual(result["actual_at"], "2026-09-30T21:01:00+00:00")
            journal.close()

    def test_parent_only_predeparture_retention_preserves_clocks_after_pause(self):
        issued = NOW - dt.timedelta(minutes=25)
        outlook = current_outlook("historical_arrival_baseline")
        outlook["issuedAt"] = iso(issued)
        value = {"direction": "fromSchool", "serviceDate": "2026-09-30", "assignmentTargetHash": "synthetic-assignment",
                 "issuedAt": iso(issued), "contextVerifiedAt": iso(issued), "validUntil": iso(NOW - dt.timedelta(minutes=1)), "outlook": outlook}
        run = {"direction": "fromSchool", "serviceDate": "2026-09-30", "assignmentTargetHash": "synthetic-assignment",
               "phase": "failed", "exitReason": "fatal_error", "updatedAt": iso(NOW - dt.timedelta(minutes=5))}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            write_private(path / "afternoon-predeparture.json", value)
            with patch("stoptime.run_state.read_run_state", return_value=run):
                self.assertIsNone(read_emitted(path, "fromSchool", now=NOW))
                retained = read_emitted(path, "fromSchool", now=NOW, assignment_hash="synthetic-assignment", retain_aged=True)
                self.assertEqual(retained["issuedAt"], iso(issued))
                self.assertEqual(retained["predictedArrivalAt"], outlook["predictedArrivalAt"])
                projected = project_outlook({}, retained, NOW)
                self.assertEqual(projected["state"], "stale")
                self.assertEqual(projected["updatedAt"], iso(issued))
                self.assertIsNone(read_emitted(path, "fromSchool", now=NOW, assignment_hash="another-assignment", retain_aged=True))
                for override in [{"arrivalConfirmed": True}, {"exitReason": "no_service"}, {"assignmentTargetHash": "other"}]:
                    with patch("stoptime.run_state.read_run_state", return_value={**run, **override}):
                        self.assertIsNone(read_emitted(path, "fromSchool", now=NOW, retain_aged=True))
            value["serviceDate"] = "2026-09-29"
            write_private(path / "afternoon-predeparture.json", value)
            self.assertIsNone(read_emitted(path, "fromSchool", now=NOW, retain_aged=True))

    def test_optional_provider_clock_does_not_expand_reminder_capture(self):
        outlook = current_outlook("route_traffic_current")
        outlook["provenance"]["traffic"] = {"disposition": "used", "fetchedAt": iso(NOW)}
        projected = project_outlook({}, outlook, NOW)
        self.assertEqual(projected["trafficCheckedAt"], iso(NOW))
        captured = capture_eta(projected, NOW)
        self.assertEqual(set(captured), {"state", "basis", "updatedAt", "expiresAt", "arrival", "assumedDepartureAt", "timezone"})
        self.assertNotIn("trafficCheckedAt", captured)

    def test_publish_config_rejects_redirect_target_and_exposed_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"endpoint": "https://third-party.invalid/api/publish", "publisherSecret": "x" * 40}))
            path.chmod(0o600)
            with self.assertRaises(ValueError):
                load_publish_config(path)
            path.write_text(json.dumps({"endpoint": "https://bus-arrival.example.workers.dev/api/publish", "publisherSecret": "x" * 40}))
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                load_publish_config(path)

    def test_publish_config_requires_reviewed_exact_origin_for_cloudflare(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            def load(endpoint):
                path.write_text(json.dumps({"endpoint": endpoint, "publisherSecret": "x" * 40}))
                path.chmod(0o600)
                return load_publish_config(path)
            configured = "https://bus-arrival.example.workers.dev/api/publish"
            self.assertEqual(load(configured)["endpoint"], configured)
            candidate = "https://bus-status.example.com"
            with self.assertRaises(ValueError):
                load(candidate + "/api/publish")
            with use_household({"publishOrigins": [candidate]}):
                self.assertEqual(load(candidate + "/api/publish")["endpoint"], candidate + "/api/publish")
                for endpoint in [
                    "https://other-worker.synthetic-owner.workers.dev/api/publish",
                    candidate + ".evil.invalid/api/publish",
                    candidate + ":444/api/publish", candidate + "/api/publish?x=1",
                    candidate + "/api/publish#fragment", candidate + "/other",
                    candidate.replace("https://", "http://") + "/api/publish",
                    candidate.replace("https://", "https://user@") + "/api/publish",
                    " " + candidate + "/api/publish",
                    candidate + "/api/\npublish",
                ]:
                    with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                        load(endpoint)

    def test_publish_acknowledgement_accepts_five_ids_and_rejects_expansion(self):
        config = {"endpoint": "https://bus-status.example.com/api/publish", "publisherSecret": "synthetic" * 5}
        events = [{"id": str(index) * 64} for index in range(5)]
        identifiers = [event["id"] for event in events]
        with patch("stoptime.parent.urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            for accepted in [identifiers, identifiers[:2], []]:
                response.read.return_value = json.dumps({"acceptedEventIds": accepted}).encode()
                self.assertEqual(publish(config, {"snapshot": {}, "events": events}), accepted)
            for accepted in [identifiers + ["5" * 64], [identifiers[0], identifiers[0]], ["f" * 64], [None]]:
                response.read.return_value = json.dumps({"acceptedEventIds": accepted}).encode()
                with self.subTest(accepted=accepted), self.assertRaises(OSError):
                    publish(config, {"snapshot": {}, "events": events})

    def test_publisher_uses_identifiable_agent_and_requires_acknowledgment(self):
        config = {"endpoint": "https://bus-status.example.com/api/publish", "publisherSecret": "synthetic-secret" * 3}
        with patch("stoptime.parent.urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 204
            publish(config, {"synthetic": True})
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_header("User-agent"), "ArrivalPublisher/1.0")
            self.assertEqual(request.get_header("Authorization"), "Bearer " + config["publisherSecret"])
            self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 12)
            response.status = 200
            with self.assertRaises(OSError):
                publish(config, {"synthetic": True})


if __name__ == "__main__":
    unittest.main()

class ParallelPlanningProjectionTests(unittest.TestCase):
    def test_newer_separate_planning_forecast_does_not_replace_active_traffic(self):
        from stoptime.forecasting import OutlookResult, IssueDecision
        from unittest.mock import patch
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);journal=Journal(root/'observations.sqlite3')
            issued=NOW-dt.timedelta(seconds=5);departure=NOW+dt.timedelta(minutes=7)
            result=OutlookResult(service_date='2026-09-30',service_timezone='America/Chicago',direction='fromSchool',
                journey_id='active',target_event='geofence',issued_at=issued,evidence_at=issued,
                outlook_kind='point_forecast',method='route_traffic_conditional',evidence_status='conditional',estimate_minutes=28.,status_reason='synthetic_predeparture',
                predicted_arrival_at=NOW+dt.timedelta(minutes=28),predicted_arrival_low_at=NOW+dt.timedelta(minutes=20),
                predicted_arrival_high_at=NOW+dt.timedelta(minutes=38),provenance={
                  'identity':{'state':'matched'},'history':{'residualJourneys':6},
                  'remainingJourney':{'departureAssumedAt':iso(departure)},
                  'traffic':{'reasonCodes':[],'state':'conditional','provider':'google','method':'traffic_aware','durationSeconds':900,'disposition':'used','fetchedAt':iso(issued),'requestDepartureAt':iso(departure),
                             'providerDepartureAt':iso(departure)}})
            journal.record_outlook(result,IssueDecision(True,True,primary_cause='scheduled',opportunity_key='active-test'))
            baseline=replace(result,journey_id='planning-other',issued_at=NOW-dt.timedelta(seconds=2),
                method='historical_arrival_baseline',predicted_arrival_at=NOW+dt.timedelta(minutes=30),
                provenance={'remainingJourney':{'departureAssumedAt':iso(departure)},'traffic':{'reasonCodes':['traffic_not_collected'],'state':'unavailable','disposition':'unavailable'}})
            journal.record_outlook(baseline,IssueDecision(True,True,primary_cause='scheduled',opportunity_key='planning-test'))
            journal.close()
            run=dict(serviceDate='2026-09-30',direction='fromSchool',journeyId='active',assignmentTargetHash='private',
                     updatedAt=iso(NOW),phase='tracking',lastSuccessfulApiAt=iso(NOW),arrivalConfirmed=False)
            with patch('stoptime.parent.read_run_state',side_effect=lambda p:run if Path(p).name=='afternoon-state.json' else None):
                observed=snapshot(root,NOW)['trips']['fromSchool']
            self.assertEqual(observed['basis'],'history_traffic_scenario')
            self.assertEqual(observed['arrival']['pointAt'],iso(NOW+dt.timedelta(minutes=28)))
