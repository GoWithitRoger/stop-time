"""Synthetic regression coverage for useful traffic, restart, and budget continuity."""

import household_support  # noqa: F401
import datetime as dt
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tests import test_route_eta_core as fixtures
from stoptime.eta_policy import evaluate_route_eta, outlook_from_evaluation
from stoptime.route_acquisition import RouteTrafficController
from stoptime.route_plan import RouteSelection
from stoptime.route_traffic import traffic_relevance_weight
from stoptime.run_state import CollectorRunState, read_run_state


class EtaEvidenceContinuityTests(unittest.TestCase):
    def fixture(self):
        sample, match, selection, acquired = fixtures.RouteEtaCoreTests()._matched_traffic_fixture(0)
        evidence = replace(acquired.evidence, static_duration_seconds=300,
                           legs=(replace(acquired.evidence.legs[0], static_duration_seconds=300),))
        return sample, match, selection, replace(acquired, evidence=evidence)

    def evaluate(self, sample, match, selection, acquired, now):
        data = dict(sample)
        result = evaluate_route_eta(data, selection, acquired, now=now,
                                    max_traffic_age_seconds=180, current_match=match)
        return result, data

    def test_zero_pairs_free_flow_difference_does_not_shift_bus_history(self):
        # staticDuration is free-flow time, so duration-minus-static is all
        # congestion; bus history already contains normal congestion.
        sample, match, selection, acquired = self.fixture()
        now = match.source_fix_at + dt.timedelta(seconds=60)
        sample.update(observedAt=now.isoformat(), gpsLastUpdate=now.isoformat(), busLongitude=.01875)
        match = replace(match, observed_at=now, source_fix_at=now)
        progress = replace(acquired.progress, fix_at=now, provider_match_state="validated_projection",
                           provider_leg_index=0, provider_leg_fraction=.25)
        acquired = replace(acquired, progress=progress)
        baseline, _ = self.evaluate(sample, match, selection,
                                    replace(acquired, evidence=None, progress=None), now)
        result, data = self.evaluate(sample, match, selection, acquired, now)
        self.assertEqual(result.method, "route_history_current")
        self.assertEqual(result.arrival_at, baseline.arrival_at)
        self.assertNotIn("static_road_anomaly", result.provenance.estimate["includedComponents"])
        self.assertEqual(result.provenance.estimate["sampleJourneys"], len(match.positions))
        self.assertEqual(result.provenance.traffic["durationSeconds"], 600)

    def test_unprojectable_source_is_weighted_without_fabricated_current_road_time(self):
        sample, match, selection, acquired = self.fixture()
        now = match.source_fix_at + dt.timedelta(seconds=60)
        sample.update(observedAt=now.isoformat(), gpsLastUpdate=now.isoformat(), busLatitude=.001)
        match = replace(match, observed_at=now, source_fix_at=now)
        baseline, _ = self.evaluate(sample, match, selection,
                                    replace(acquired, evidence=None, progress=None), now)
        result, data = self.evaluate(sample, match, selection, replace(acquired, progress=None), now)
        self.assertEqual(result.method, "route_history_current")
        self.assertEqual(result.arrival_at, baseline.arrival_at)
        self.assertIsNone(result.provenance.estimate["googleDrivingMinutes"])
        self.assertGreater(result.provenance.traffic["influenceWeight"], 0)
        self.assertLess(result.provenance.traffic["influenceWeight"], 1)
        self.assertEqual(result.provenance.traffic["sourceFixAt"],
                         acquired.evidence.observed_gps_at.isoformat())

    def test_cached_traffic_ages_without_provider_calls_or_free_flow_shift(self):
        sample, match, selection, acquired = self.fixture()
        first_fix = match.source_fix_at
        controller = RouteTrafficController(api_key="synthetic", enabled=True, interval_seconds=180,
                                            max_requests=48, profile="leg-traffic-v1")
        controller.evidence = acquired.evidence
        controller.route_id = selection.plan.route_id
        controller.attempts = 16
        controller.last_attempt_at = first_fix
        # A persisted failure backoff remains authoritative during every poll.
        controller.failures = 1
        controller.next_allowed_at = first_fix + dt.timedelta(seconds=720)
        deltas = []
        with patch("stoptime.route_acquisition.compute_route_traffic",
                   side_effect=AssertionError("unexpected provider call")) as provider:
            for elapsed in (60, 190, 360):
                now = first_fix + dt.timedelta(seconds=elapsed)
                data = dict(sample, observedAt=now.isoformat(), gpsLastUpdate=now.isoformat())
                current_match = replace(match, observed_at=now, source_fix_at=now)
                current_selection = replace(selection, current_waypoint_index=0, current_fix_at=now)
                cached = controller.acquire(current_selection, now=now,
                    fresh_fix=(sample["busLatitude"], sample["busLongitude"], now), identity_state="matched")
                baseline, _ = self.evaluate(data, current_match, current_selection,
                                            replace(cached, evidence=None, progress=None), now)
                result, output = self.evaluate(data, current_match, current_selection, cached, now)
                self.assertEqual(result.method, "route_history_current")
                self.assertFalse(cached.attempted)
                self.assertEqual(cached.evidence.requested_at, first_fix)
                self.assertEqual(cached.evidence.observed_gps_at, first_fix)
                self.assertNotEqual(result.provenance.traffic["disposition"], "used")
                self.assertAlmostEqual(result.provenance.traffic["influenceWeight"],
                                       traffic_relevance_weight(acquired.evidence, now))
                deltas.append((result.arrival_at - baseline.arrival_at).total_seconds())
            self.assertEqual(provider.call_count, 0)
        self.assertEqual(deltas, [0.0, 0.0, 0.0])
        self.assertEqual(controller.attempts, 16)

    def test_profile_metadata_reconciles_without_renewing_spent_budget_or_cache(self):
        sample, match, selection, acquired = self.fixture()
        first_fix = match.source_fix_at
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = CollectorRunState(path, now=lambda: first_fix.isoformat())
            state.start(journey_id=selection.plan.journey_id, service_date=first_fix.date().isoformat(),
                        direction="toSchool", assignment_target_hash="synthetic-assignment")
            for _ in range(16):
                state.record_traffic_request(succeeded=False, request_at=first_fix.isoformat(), interval_seconds=180)
            cache = {"scenarioRouteId": selection.plan.route_id,
                     "scenarioDepartureAt": first_fix.isoformat(),
                     "evidence": acquired.evidence.to_state(include_private_geometry=True)}
            state.set_route_traffic_state(cache)
            before = state.current_state()
            with patch("stoptime.route_acquisition.compute_route_traffic") as provider:
                controller = RouteTrafficController(api_key="synthetic", enabled=True, interval_seconds=180,
                    max_requests=48, profile="leg-traffic-v1", run_state=state)
            after = read_run_state(path)
            self.assertEqual(provider.call_count, 0)
            self.assertEqual(controller.interval_seconds, 180)
            self.assertEqual(controller.max_requests, 48)
            self.assertEqual(after["requestBudget"]["maxAttempts"], 48)
            self.assertEqual(after["requestBudget"]["cadenceSeconds"], 180)
            self.assertEqual(after["requestBudget"]["upstreamReserve"], 8)
            self.assertEqual(after["requestBudget"]["profile"], "leg-traffic-v1")
            for key in ("attempts", "lastAttemptAt", "nextAllowedAt", "consecutiveFailures"):
                self.assertEqual(after["requestBudget"][key], before["requestBudget"][key])
            for key in ("trafficRequests", "trafficResponses", "trafficNextAllowedAt", "routeTrafficState", "updatedAt"):
                self.assertEqual(after[key], before[key])

    def test_private_restart_preserves_original_source_and_projects_new_fix_without_call(self):
        sample, match, selection, acquired = self.fixture()
        first_fix = match.source_fix_at
        now = first_fix + dt.timedelta(seconds=60)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = CollectorRunState(path, now=lambda: first_fix.isoformat())
            state.start(journey_id=selection.plan.journey_id, service_date=first_fix.date().isoformat(),
                        direction="toSchool", assignment_target_hash="synthetic-assignment")
            state.record_traffic_request(succeeded=False, request_at=first_fix.isoformat(), interval_seconds=180)
            state.set_route_traffic_state({"scenarioRouteId": selection.plan.route_id,
                "scenarioDepartureAt": first_fix.isoformat(),
                "evidence": acquired.evidence.to_state(include_private_geometry=True)})
            resumed = CollectorRunState(path, now=lambda: now.isoformat(), service_date=first_fix.date().isoformat(),
                                        direction="toSchool", assignment_target_hash="synthetic-assignment")
            self.assertEqual(resumed.start(), selection.plan.journey_id)
            # The bus moved. Canonical target remains the same, original
            # provider origin must remain the earlier position.
            current_points = (replace(selection.waypoints[0], longitude=.016), selection.waypoints[1])
            current_selection = RouteSelection(selection.plan, current_points, "historical_traffic_proxy",
                                               current_waypoint_index=0, current_fix_at=now)
            controller = RouteTrafficController(api_key="synthetic", enabled=True, interval_seconds=180,
                max_requests=48, profile="leg-traffic-v1", run_state=resumed)
            with patch("stoptime.route_acquisition.compute_route_traffic",
                       side_effect=AssertionError("unexpected provider call")) as provider:
                result = controller.acquire(current_selection, now=now, fresh_fix=(0, .016, now), identity_state="matched")
            self.assertEqual(provider.call_count, 0)
            self.assertFalse(result.attempted)
            self.assertEqual(result.progress.provider_match_state, "validated_projection")
            self.assertEqual(result.evidence.waypoint_coordinates, acquired.evidence.waypoint_coordinates)
            self.assertEqual(result.evidence.observed_gps_at, first_fix)
            self.assertEqual(result.evidence.provider_departure_at, first_fix)
            self.assertEqual(result.evidence.requested_at, first_fix)
            self.assertEqual(result.evidence.fetched_at, first_fix)
            self.assertIsNotNone(result.evidence.legs[0].encoded_polyline)
            self.assertEqual(controller.attempts, 1)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("private_geometry", result.evidence.to_state())
            sample.update(observedAt=now.isoformat(), gpsLastUpdate=now.isoformat(), busLongitude=.016)
            match = replace(match, observed_at=now, source_fix_at=now)
            evaluation, output = self.evaluate(sample, match, current_selection, result, now)
            outlook = outlook_from_evaluation(evaluation, output, journey_id=selection.plan.journey_id,
                direction="toSchool", issued_at=now, trigger="scheduled", causes=("scheduled",),
                opportunity_key="private-restart").to_dict()
            self.assertNotIn("private_geometry", str(outlook))
            self.assertNotIn("leg_polylines", str(outlook))

    def test_private_cache_cannot_restore_changed_downstream_target(self):
        sample, match, selection, acquired = self.fixture()
        first_fix = match.source_fix_at
        now = first_fix + dt.timedelta(seconds=60)
        with tempfile.TemporaryDirectory() as directory:
            state = CollectorRunState(Path(directory) / "state.json", now=lambda: first_fix.isoformat())
            state.start(journey_id=selection.plan.journey_id, service_date=first_fix.date().isoformat(),
                        direction="toSchool", assignment_target_hash="synthetic-assignment")
            state.record_traffic_request(succeeded=False, request_at=first_fix.isoformat(), interval_seconds=180)
            state.set_route_traffic_state({"scenarioRouteId": selection.plan.route_id,
                "scenarioDepartureAt": first_fix.isoformat(),
                "evidence": acquired.evidence.to_state(include_private_geometry=True)})
            changed_points = (replace(selection.waypoints[0], longitude=.016),
                              replace(selection.waypoints[1], longitude=.04))
            changed = RouteSelection(selection.plan, changed_points, "historical_traffic_proxy",
                                     current_waypoint_index=0, current_fix_at=now)
            controller = RouteTrafficController(api_key="synthetic", enabled=True, interval_seconds=180,
                max_requests=48, profile="leg-traffic-v1", run_state=state)
            with patch("stoptime.route_acquisition.compute_route_traffic",
                       side_effect=AssertionError("unexpected provider call")) as provider:
                result = controller.acquire(changed, now=now, fresh_fix=(0, .016, now), identity_state="matched")
            self.assertIsNone(result.evidence)
            self.assertFalse(result.attempted)
            self.assertEqual(provider.call_count, 0)
            self.assertEqual(controller.attempts, 1)


if __name__ == "__main__":
    unittest.main()
