import household_support  # noqa: F401
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stoptime.evidence import NormalizedSnapshot, normalize_snapshot
from stoptime.forecasting import IssueDecision, OutlookResult
from stoptime.journal import Journal
from stoptime.remaining_journey import JourneyPlan, PlanStop, CurrentProgress
from stoptime.route_plan import RouteSelection
from stoptime.route_traffic import RouteWaypoint, RouteTrafficEvidence, RouteLegEvidence
from stoptime.route_acquisition import RouteTrafficResult
import stoptime.attempts as attempts_module
from stoptime.attempts import AttemptConfig


UTC = dt.timezone.utc


class CaptureRouteSelectionTests(unittest.TestCase):
    def _selection(self):
        floor = dt.datetime(2026, 10, 19, 14, 5, tzinfo=UTC)
        plan = JourneyPlan(
            journey_id="synthetic-journey", target_id="synthetic-target", route_id="synthetic-route",
            waypoints=("origin", "middle", "target"),
            stops=(PlanStop("origin"), PlanStop("middle", dwell_seconds=45.5, departure_floor_at=floor),
                   PlanStop("target", dwell_seconds=0)),
            target_waypoint_id="target",
        )
        waypoints = (
            RouteWaypoint("origin", 40.1, -104.1, "fixed_stop"),
            RouteWaypoint("middle", 40.2, -104.2, "fixed_stop"),
            RouteWaypoint("target", 40.3, -104.3, "fixed_stop"),
        )
        return RouteSelection(plan, waypoints=waypoints, source="explicit_plan", reason="selected",
                              current_waypoint_index=1, current_fix_at=dt.datetime(2026, 10, 19, 14, 0, tzinfo=UTC),
                              current_source_wait_seconds=12.5, current_wait_source="synthetic_observation")

    def _runtime(self, now):
        payload = {
            "capturedAt": now, "releaseId": None, "sourceRevision": None,
            "dirtySourcePaths": [], "releaseMetadataState": "unavailable",
            "sourceArtifacts": [], "sourceArtifactState": "complete",
            "pythonImplementation": "CPython", "pythonVersion": "3.synthetic",
            "optimization": 0, "loadedCodeBindings": [], "loadedCodeBindingState": "complete",
        }
        snapshot_id, payload_json = normalize_snapshot("runtime", payload)
        return NormalizedSnapshot("runtime", snapshot_id, payload_json)

    def _capture(self, producer):
        now = dt.datetime(2026, 10, 19, 14, 0, tzinfo=UTC)
        key = f"sched:synthetic-journey:geofence:{producer}"
        outlook = OutlookResult(
            service_date="2026-10-19", direction="fromSchool", journey_id="synthetic-journey",
            issued_at=now, evidence_at=now, outlook_kind="point_forecast", estimate_minutes=8,
            predicted_arrival_at=now + dt.timedelta(minutes=8), method="remaining_journey_historical",
            evidence_status="current", status_reason="selected",
            provenance={"target": {"identityHash": "a" * 64}},
            trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": key},
        )
        before = json.dumps(outlook.to_dict(redact_coordinates=False), sort_keys=True)
        sample = {"serviceDate": "2026-10-19", "direction": "fromSchool",
                  "route_label": "synthetic-route", "run_label": "synthetic-run",
                  "_targetIdentity": "geo:40.3000,-104.3000"}
        sample.update(gpsLastUpdate=now.isoformat(), observedAt=(now+dt.timedelta(seconds=10)).isoformat())
        traffic = RouteTrafficEvidence(
            journey_id="synthetic-journey", target_id="synthetic-target", route_id="synthetic-route",
            origin_kind="current_fix", observed_gps_at=now,
            requested_at=now+dt.timedelta(seconds=1), fetched_at=now+dt.timedelta(seconds=2),
            departure_hypothesis_at=now, provider_departure_at=now, provider_departure_explicit=True,
            waypoint_ids=("middle","target"), waypoint_coordinates=((40.2,-104.2),(40.3,-104.3)),
            legs=(RouteLegEvidence("middle->target","middle","target",120,1000),),
            duration_seconds=120, distance_meters=1000)
        acquired = RouteTrafficResult(traffic, CurrentProgress(now,1,"synthetic-route","synthetic-journey","synthetic-target"), False,"cached",None)
        decision = IssueDecision(True, True, primary_cause="scheduled", causes=("scheduled",), opportunity_key=key)
        with tempfile.TemporaryDirectory() as folder:
            journal_path = Path(folder) / "journal.sqlite"
            with patch.object(attempts_module, "capture_prediction_runtime", return_value=self._runtime(now)), \
                 patch("stoptime.route_acquisition.RouteTrafficController.acquire") as acquire, \
                 patch("stoptime.route_traffic.compute_route_traffic") as provider:
                attempts_module.record_prediction_attempt(
                    journal_path, producer=producer, attempted_at=now, outlook=outlook, decision=decision,
                    sample=sample, history_model=None,
                    config=AttemptConfig(traffic_max_age_seconds=180, traffic_max_requests=0, poll_interval_seconds=30),
                    route_selection=self._selection(), traffic_result=acquired,
                )
            acquire.assert_not_called()
            provider.assert_not_called()
            after = json.dumps(outlook.to_dict(redact_coordinates=False), sort_keys=True)
            journal = Journal(journal_path, read_only=True)
            try:
                export = journal.prediction_evidence(as_of=dt.datetime.now(UTC) + dt.timedelta(seconds=2))
            finally:
                journal.close()
        self.assertEqual(before, after)
        self.assertEqual(export["events"], [])
        self.assertEqual(len(export["attempts"]), 1)
        self.assertEqual(export["attempts"][0]["producer"], producer)
        snapshot_id = export["attempts"][0]["snapshotIds"]["inputs"]
        snapshot = next(item["payload"] for item in export["snapshots"] if item["id"] == snapshot_id)
        return snapshot

    def test_current_and_predeparture_typed_plan_capture_through_journal(self):
        for producer in ("tracker", "predeparture_service"):
            with self.subTest(producer=producer):
                snapshot = self._capture(producer)
                route = snapshot["selectedRoute"]
                self.assertEqual(route["source"], "explicit_plan")
                self.assertEqual(route["routeId"], "synthetic-route")
                self.assertEqual(route["waypoints"][1], {
                    "waypointId": "middle", "latitude": 40.2, "longitude": -104.2, "kind": "fixed_stop",
                })
                self.assertEqual(route["stops"][1], {
                    "waypointId": "middle", "latitude": 40.2, "longitude": -104.2,
                    "dwellSeconds": 45.5, "departureFloorAt": "2026-10-19T14:05:00.000000Z",
                })
                self.assertEqual(route["stops"][2]["latitude"], 40.3)
                self.assertEqual(route["currentFixAt"], "2026-10-19T14:00:00.000000Z")
                self.assertEqual(route["currentSourceWaitSeconds"], 12.5)
                self.assertEqual(route["currentWaitSource"], "synthetic_observation")
                self.assertEqual(snapshot["sample"]["gpsLastUpdate"], "2026-10-19T14:00:00+00:00")
                captured = snapshot["trafficEvidence"]["evidence"]
                self.assertEqual(captured["observedGpsAt"], "2026-10-19T14:00:00.000000Z")
                self.assertEqual(captured["requestedAt"], "2026-10-19T14:00:01.000000Z")
                self.assertEqual(captured["fetchedAt"], "2026-10-19T14:00:02.000000Z")
                self.assertEqual(captured["durationSeconds"], 120)

    def test_plan_stop_without_selected_waypoint_keeps_missing_coordinates_null(self):
        selection = self._selection()
        orphaned = JourneyPlan(
            journey_id=selection.plan.journey_id, target_id=selection.plan.target_id,
            route_id=selection.plan.route_id, waypoints=selection.plan.waypoints,
            stops=(PlanStop("not-selected", dwell_seconds=10),), target_waypoint_id="target",
        )
        from stoptime.evidence import capture_route_selection
        captured = capture_route_selection(RouteSelection(orphaned, waypoints=selection.waypoints))
        self.assertEqual(captured["stops"][0]["latitude"], None)
        self.assertEqual(captured["stops"][0]["longitude"], None)


if __name__ == "__main__":
    unittest.main()
