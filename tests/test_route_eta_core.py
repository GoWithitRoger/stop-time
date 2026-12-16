"""Critical route acquisition and ETA behavior with synthetic evidence only."""

import household_support  # noqa: F401
import datetime as dt
import io
import json
import os
import statistics
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from stoptime.data_source import IdentityCheckedSource
import stoptime.tracker as tracker
from stoptime.history import HistoryModel, HistoryPoint
from stoptime.forecasting import IssueDecision
from stoptime.journal import Journal
from stoptime.remaining_journey import EstimateInput, JourneyPlan, PlanStop, estimate_remaining_journey
from stoptime.route_acquisition import RouteTrafficController, RouteTrafficResult
from stoptime.route_plan import RouteSelection, select_route_plan, _select_route_plan_strict
from stoptime.route_traffic import RouteLegEvidence, RouteTrafficEvidence, RouteWaypoint
from stoptime.eta_policy import carry_provenance, outlook_from_evaluation, evaluate_route_eta
from stoptime.route_matching import match_current_route


UTC = dt.timezone.utc


def polyline(points):
    result = []
    previous = (0, 0)
    for lat, lon in points:
        current = (round(lat * 100000), round(lon * 100000))
        for difference in (current[0] - previous[0], current[1] - previous[1]):
            value = difference << 1 if difference >= 0 else ~(difference << 1)
            while value >= 0x20:
                result.append(chr((0x20 | (value & 0x1f)) + 63))
                value >>= 5
            result.append(chr(value + 63))
        previous = current
    return "".join(result)


class RouteEtaCoreTests(unittest.TestCase):
    def selection(self, floor):
        points = (RouteWaypoint("school", 0, 0),
                  RouteWaypoint("stop", 0, .01),
                  RouteWaypoint("target", 0, .02))
        plan = JourneyPlan("journey", "target-scope", "route", tuple(p.waypoint_id for p in points),
                           (PlanStop("school", departure_floor_at=floor), PlanStop("stop", 90), PlanStop("target")),
                           "target")
        return RouteSelection(plan, points, "explicit", "")

    def provider(self, **kwargs):
        points = kwargs["waypoints"]
        stamp = kwargs["requested_at"]
        legs = tuple(RouteLegEvidence(
            f"{a.waypoint_id}->{b.waypoint_id}", a.waypoint_id, b.waypoint_id,
            300, 1000, polyline(((a.latitude, a.longitude), (b.latitude, b.longitude)))
        ) for a, b in zip(points, points[1:]))
        return RouteTrafficEvidence(
            kwargs["journey_id"], kwargs["target_id"], kwargs["route_id"], points[0].kind,
            kwargs.get("observed_gps_at"), stamp, stamp, kwargs["departure_hypothesis_at"],
            kwargs["departure_hypothesis_at"], True,
            tuple(p.waypoint_id for p in points),
            tuple((p.latitude, p.longitude) for p in points), legs,
            sum(leg.duration_seconds for leg in legs), sum(leg.distance_meters for leg in legs),
        )

    def test_stale_gps_still_acquires_ordered_traffic_and_pm_wait_is_conditional(self):
        now = dt.datetime(2026, 9, 29, 21, tzinfo=UTC)
        selection = self.selection(now + dt.timedelta(minutes=5))
        controller = RouteTrafficController(api_key="synthetic", enabled=True, interval_seconds=180,
                                            max_requests=48)
        with patch("stoptime.route_acquisition.compute_route_traffic", side_effect=self.provider) as request:
            acquired = controller.acquire(selection, now=now, identity_state="matched")
        self.assertEqual(request.call_args.kwargs["waypoints"], selection.waypoints)
        outcome = estimate_remaining_journey(EstimateInput(selection.plan, acquired.evidence, now,
                                                            route_plan_source=selection.source))
        self.assertEqual(outcome.status, "conditional")
        self.assertEqual(outcome.arrival_earliest, now + dt.timedelta(minutes=16, seconds=30))
        self.assertIsNone(acquired.progress)





    def test_matched_remaining_history_is_saved_without_phantom_waits_and_rejects_other_scope(self):
        prior, sample = self._morning_history_fixture()
        now = dt.datetime.fromisoformat(sample["observedAt"])
        match = match_current_route(sample, prior.learning.journeys, local_timezone=UTC)
        self.assertTrue(match.usable, match.reason)
        unavailable = RouteTrafficResult(None, None, False, "traffic_unavailable", None)
        selected = RouteSelection(None, reason="historical_current_suffix_ambiguous")
        evaluation = evaluate_route_eta(sample, selected, unavailable, now=now,
                                        max_traffic_age_seconds=180, current_match=match)
        self.assertEqual(evaluation.method, "route_history_current")
        self.assertEqual(evaluation.arrival_at, now + dt.timedelta(seconds=match.remaining_seconds[0]))
        outlook = outlook_from_evaluation(evaluation, sample, journey_id="history-live",
                                          direction="toSchool", issued_at=now, trigger="scheduled",
                                          causes=("scheduled",), opportunity_key="historical-current")
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                journal.record_outlook(outlook, IssueDecision(True, True, primary_cause="scheduled",
                                       causes=("scheduled",), opportunity_key="historical-current"))
                saved = journal.current_eta_result("history-live", "2026-09-30", "toSchool", "geofence", now=now)
                current = saved["currentOutlook"]
                self.assertEqual(current["method"], "route_history_current")
                self.assertEqual(current["provenance"]["traffic"]["disposition"], "unavailable")
                self.assertEqual(current["provenance"]["remainingJourney"]["sampleJourneys"], len(match.positions))
            finally:
                journal.close()
        other = evaluate_route_eta(dict(sample, run_label="OTHER"), selected, unavailable,
                                    now=now, max_traffic_age_seconds=180, current_match=match)
        self.assertEqual(other.status, "insufficient_evidence")

    def test_elapsed_historical_window_keeps_source_clock_and_due_bounds(self):
        prior, sample = self._morning_history_fixture()
        now = dt.datetime.fromisoformat(sample["observedAt"])
        source = now - dt.timedelta(seconds=100)
        sample["gpsLastUpdate"] = source.isoformat()
        match = match_current_route(sample, prior.learning.journeys, local_timezone=UTC)
        match = replace(match, positions=tuple(replace(p, evidence_weight=1.0) for p in match.positions), remaining_seconds=(60, 90, 245, 400, 400))
        unavailable = RouteTrafficResult(None, None, False, "traffic_unavailable", None)
        result = evaluate_route_eta(sample, RouteSelection(None), unavailable, now=now,
                                    max_traffic_age_seconds=180, current_match=match)
        # A source-anchored future point is preserved, rather than restarting its duration at now.
        self.assertEqual(result.arrival_at, source + dt.timedelta(seconds=245))
        due = replace(match, remaining_seconds=(60, 60, 90, 400, 400))
        result = evaluate_route_eta(sample, RouteSelection(None), unavailable, now=now,
                                    max_traffic_age_seconds=180, current_match=due)
        self.assertEqual(result.status, "bounds_only")
        self.assertLess(result.low_at, now)
        self.assertGreater(result.high_at, now)
        expired = replace(match, remaining_seconds=(30, 45, 60, 60, 60))
        result = evaluate_route_eta(sample, RouteSelection(None), unavailable, now=now,
                                    max_traffic_age_seconds=180, current_match=expired)
        self.assertEqual(result.status, "overdue_arrival_unknown")

    def test_fresh_school_fix_uses_google_with_departure_wait(self):
        now = dt.datetime(2026, 9, 30, 21, tzinfo=UTC)
        selected = self.selection(now + dt.timedelta(minutes=5))
        controller = RouteTrafficController(api_key="synthetic", enabled=True, interval_seconds=180,
                                            max_requests=48)
        with patch("stoptime.route_acquisition.compute_route_traffic", side_effect=self.provider):
            acquired = controller.acquire(selected, now=now, fresh_fix=(0, 0, now), identity_state="matched")
        self.assertEqual(acquired.progress.provider_match_state, "stationary_match")
        prior, sample = self._morning_history_fixture()
        match = match_current_route(sample, prior.learning.journeys, local_timezone=UTC)
        match = replace(match, source_fix_at=now, observed_at=now)
        outcome = estimate_remaining_journey(EstimateInput(selected.plan, acquired.evidence, now,
                    acquired.progress, current_match=match))
        self.assertTrue(outcome.traffic_used)
        self.assertEqual(outcome.status, "conditional")
        self.assertEqual(outcome.arrival_earliest, now + dt.timedelta(minutes=16.5))

    def test_current_pause_wait_elapses_and_never_reappears_after_passed_stop(self):
        now = dt.datetime(2026, 9, 30, 21, tzinfo=UTC)
        selected = replace(self.selection(now), current_waypoint_index=1,
                           current_fix_at=now, current_source_wait_seconds=90,
                           current_wait_source="historical_typical")
        controller = RouteTrafficController(api_key="synthetic", enabled=True, interval_seconds=180,
                                            max_requests=48)
        with patch("stoptime.route_acquisition.compute_route_traffic", side_effect=self.provider):
            first = controller.acquire(selected, now=now, fresh_fix=(0,.01,now), identity_state="matched")
        self.assertEqual(first.progress.source_wait_seconds,90)
        controller.enabled=False
        later=now+dt.timedelta(seconds=30)
        second=controller.acquire(replace(selected,current_fix_at=later),now=later,
                                  fresh_fix=(0,.01,later),identity_state="matched")
        self.assertEqual(second.progress.source_wait_seconds,60)
        later+=dt.timedelta(seconds=30)
        departed=controller.acquire(replace(selected,current_fix_at=later,current_source_wait_seconds=0,
                                            current_wait_source=None),now=later,
                                     fresh_fix=(0,.015,later),identity_state="matched")
        self.assertEqual(departed.progress.source_wait_seconds,0)
        self.assertEqual(controller.attempts,1)

    def _morning_history_fixture(self, *, divergent_paths=False):
        points = []
        straight_path = tuple((0.0, longitude) for longitude in
                              (0.0, 0.01, 0.01, 0.015, 0.02, 0.02, 0.03))
        branch_path = ((0.0, 0.0), (0.0, 0.01), (0.0, 0.01), (0.0, 0.015),
                       (0.01, 0.018), (0.0, 0.02), (0.0, 0.02), (0.0, 0.03))
        paths = ([straight_path] * 3 + [branch_path] * 3 if divergent_paths
                 else [straight_path] * 5)
        for journey_index, path in enumerate(paths):
            day = 25 + journey_index
            session = (f"2026-09-{day:02d}", "ROUTE", "toschool", "RUN", "geo:0.0000,0.0300")
            base = dt.datetime(2026, 9, day, 7, 0, tzinfo=UTC)
            for index, (latitude, longitude) in enumerate(path):
                fix_at = base + dt.timedelta(seconds=30 * index)
                points.append(HistoryPoint(
                    session_id=session, observed_at=fix_at, fix_at=fix_at,
                    route_code="ROUTE", trip_type="toschool", latitude=latitude,
                    longitude=longitude, remaining_minutes=10 - index,
                    traffic_eta_minutes=None, trend_eta_minutes=None,
                    origin_latitude=None, origin_longitude=None,
                    target_identity="geo:0.0000,0.0300", route_variant_id="variant-1",
                ))
        prior = HistoryModel(points, completed_runs=5)
        observed_at = dt.datetime(2026, 9, 30, 7, 2, tzinfo=UTC)
        sample = {
            "serviceDate": "2026-09-30", "tripType": "to_school",
            "route_label": "ROUTE", "run_label": "RUN", "_targetIdentity": "geo:0.0000,0.0300",
            "targetLatitude": 0, "targetLongitude": 0.03, "targetStopTime": "07:58",
            "busLatitude": 0, "busLongitude": 0.015,
            "gpsLastUpdate": observed_at.isoformat(), "observedAt": observed_at.isoformat(),
            "telemetryState": "fresh", "identityEvidenceState": "matched",
        }
        return prior, sample

    def _matched_traffic_fixture(self,paired=5):
        prior,sample=self._morning_history_fixture()
        now=dt.datetime.fromisoformat(sample['observedAt'])
        match=match_current_route(sample,prior.learning.journeys,local_timezone=UTC)
        positions=[]
        for n,position in enumerate(match.positions):
            point=replace(position.point,
                traffic_duration_seconds=700 if n<paired else None,
                traffic_provider='google_routes',traffic_method='traffic_aware',
                traffic_source_latitude=sample['busLatitude'],traffic_source_longitude=sample['busLongitude'],
                traffic_fetched_at=position.point.fix_at+dt.timedelta(seconds=1),
                traffic_source_fix_at=position.point.fix_at,
                traffic_request_departure_at=position.point.fix_at,
                traffic_destination_identity=sample['_targetIdentity'])
            positions.append(replace(position,point=point,evidence_weight=1.0))
        match=replace(match,positions=tuple(positions),remaining_seconds=(300,400,500,600,700))
        points=(RouteWaypoint('current_bus_fix',sample['busLatitude'],sample['busLongitude'],'current_fix'),
                RouteWaypoint('student_target',sample['targetLatitude'],sample['targetLongitude']))
        ids=tuple(p.waypoint_id for p in points)
        plan=JourneyPlan('matched-live','target-scope','matched-route',ids,
                         tuple(PlanStop(i) for i in ids),ids[-1])
        selection=RouteSelection(plan,points,'learned')
        traffic=self.provider(waypoints=points,requested_at=now,departure_hypothesis_at=now,
            observed_gps_at=now,journey_id=plan.journey_id,target_id=plan.target_id,route_id=plan.route_id)
        traffic=replace(traffic,legs=(replace(traffic.legs[0],duration_seconds=600),),duration_seconds=600)
        from stoptime.remaining_journey import CurrentProgress
        progress=CurrentProgress(now,0,plan.route_id,plan.journey_id,plan.target_id,provider_match_state='exact_fix')
        return sample,match,selection,RouteTrafficResult(traffic,progress,True,'traffic_received',None)

    def test_learned_and_proxy_plans_select_identical_full_cohort_geofence_point(self):
        for paired in (0,1,3,5):
            with self.subTest(paired=paired):
                sample,match,selection,acquired=self._matched_traffic_fixture(paired)
                now=dt.datetime.fromisoformat(sample['observedAt'])
                expected=now+dt.timedelta(seconds=statistics.median(
                    max(0,h-100) if n<paired else h for n,h in enumerate(match.remaining_seconds)))
                results=[]
                for source in ('learned','historical_traffic_proxy'):
                    data=dict(sample)
                    result=evaluate_route_eta(data,replace(selection,source=source),acquired,now=now,
                        max_traffic_age_seconds=180,current_match=match)
                    results.append(result)
                    self.assertEqual(result.arrival_at,expected)
                    self.assertEqual(result.comparable_journeys,5)
                    self.assertEqual(result.details['residualJourneys'],paired)
                    self.assertEqual(result.provenance.status_reason,result.reason)
                    self.assertEqual(result.provenance.traffic['durationSeconds'],600)
                    self.assertEqual(result.provenance.estimate['compositionVersion'],'matched-history-traffic-v5')
                self.assertEqual(results[0].arrival_at,results[1].arrival_at)

    def test_unavailable_stale_and_wrong_road_scope_do_not_override_matched_history(self):
        for mode in ('disabled','stale','other_journey','other_target','other_route','ordered'):
            with self.subTest(mode=mode):
                sample,match,selection,acquired=self._matched_traffic_fixture()
                now=dt.datetime.fromisoformat(sample['observedAt'])
                if mode=='disabled':acquired=RouteTrafficResult(None,None,False,'traffic_not_requested',None)
                elif mode=='stale':
                    old=now-dt.timedelta(minutes=4)
                    acquired=replace(acquired,evidence=replace(acquired.evidence,fetched_at=old,requested_at=old,
                        observed_gps_at=old,departure_hypothesis_at=old,provider_departure_at=old))
                elif mode=='ordered':
                    points=(selection.waypoints[0],RouteWaypoint('stop',0,.025),selection.waypoints[-1])
                    evidence=self.provider(waypoints=points,requested_at=now,departure_hypothesis_at=now,
                        observed_gps_at=now,journey_id=selection.plan.journey_id,
                        target_id=selection.plan.target_id,route_id=selection.plan.route_id)
                    acquired=replace(acquired,evidence=evidence)
                else:
                    field={'other_journey':'journey_id','other_target':'target_id','other_route':'route_id'}[mode]
                    acquired=replace(acquired,evidence=replace(acquired.evidence,**{field:'other'}))
                result=evaluate_route_eta(sample,selection,acquired,now=now,max_traffic_age_seconds=180,current_match=match)
                self.assertEqual(result.method,'route_history_current')
                self.assertEqual(result.arrival_at,now+dt.timedelta(seconds=500))
                self.assertEqual(result.comparable_journeys,5)
                self.assertNotEqual(result.provenance.traffic['disposition'],'used')

    def test_cached_progress_scope_mismatch_keeps_full_history_without_road_adjustment(self):
        for field in ('journey_id','target_id','route_id'):
            with self.subTest(field=field):
                sample,match,selection,acquired=self._matched_traffic_fixture()
                now=dt.datetime.fromisoformat(sample['observedAt'])
                source=now-dt.timedelta(seconds=60)
                traffic=replace(acquired.evidence,observed_gps_at=source,requested_at=source,
                    fetched_at=source,departure_hypothesis_at=source,provider_departure_at=source)
                progress=replace(acquired.progress,provider_match_state='validated_projection',
                    provider_leg_index=0,provider_leg_fraction=.9,**{field:'WRONG'})
                acquired=replace(acquired,evidence=traffic,progress=progress)
                result=evaluate_route_eta(sample,selection,acquired,now=now,
                    max_traffic_age_seconds=180,current_match=match)
                self.assertEqual(result.method,'route_history_current')
                self.assertEqual(result.arrival_at,now+dt.timedelta(seconds=500))
                self.assertEqual(result.details['residualJourneys'],0)
                self.assertEqual(result.provenance.traffic['disposition'],'excluded')

    def test_matched_history_keeps_identity_target_terminal_and_gps_guards(self):
        for change in ({'identityEvidenceState':'mismatch'},{'assignmentChanged':True},
                       {'targetChanged':True},{'quarantined':True},{'arrivalConfirmed':True},
                       {'invalidTelemetry':True},
                       {'targetLatitude':1},{'run_label':'other'},
                       {'gpsLastUpdate':'2026-09-30T06:50:00+00:00'}):
            with self.subTest(change=change):
                sample,match,selection,acquired=self._matched_traffic_fixture()
                now=dt.datetime.fromisoformat(sample['observedAt'])
                result=evaluate_route_eta({**sample,**change},selection,acquired,now=now,
                    max_traffic_age_seconds=180,current_match=match)
                self.assertNotEqual(result.method,'route_history_current')
                self.assertNotEqual(result.model_version,'matched-history-traffic-v5')
                if 'run_label' not in change:
                    self.assertEqual(result.status,'insufficient_evidence')
        sample,match,selection,acquired=self._matched_traffic_fixture()
        now=dt.datetime.fromisoformat(sample['observedAt'])+dt.timedelta(seconds=181)
        result=evaluate_route_eta(sample,selection,acquired,now=now,max_traffic_age_seconds=180,current_match=match)
        self.assertEqual(result.status,'point_forecast')
        self.assertEqual(result.evidence_status,'limited')
        self.assertEqual(result.fix_at,dt.datetime.fromisoformat(sample['gpsLastUpdate']))

    def test_matched_traffic_full_journal_roundtrip_preserves_raw_and_derived_provenance(self):
        sample,match,selection,acquired=self._matched_traffic_fixture(3)
        now=dt.datetime.fromisoformat(sample['observedAt'])
        result=evaluate_route_eta(sample,selection,acquired,now=now,max_traffic_age_seconds=180,current_match=match)
        outlook=outlook_from_evaluation(result,sample,journey_id=selection.plan.journey_id,
            direction='toSchool',issued_at=now,trigger='scheduled',causes=('scheduled',),
            opportunity_key='matched-roundtrip')
        with tempfile.TemporaryDirectory() as folder:
            journal=Journal(Path(folder)/'journal.sqlite')
            try:
                journal.record_outlook(outlook,IssueDecision(True,True,primary_cause='scheduled',
                    causes=('scheduled',),opportunity_key='matched-roundtrip'))
                canonical=journal.current_eta_result(selection.plan.journey_id,'2026-09-30',
                    'toSchool','geofence',now=now)['currentOutlook']
            finally:journal.close()
        self.assertEqual(canonical['method'],'route_traffic_current')
        self.assertEqual(canonical['predictedArrivalAt'],result.arrival_at.isoformat(timespec='seconds'))
        self.assertEqual(canonical['calibration']['version'],'matched-history-traffic-v5')
        self.assertIsNone(canonical['calibration']['nominalCoveragePercent'])
        self.assertEqual(canonical['provenance']['history']['residualJourneys'],3)
        self.assertEqual(canonical['provenance']['remainingJourney']['sampleJourneys'],5)
        self.assertEqual(canonical['provenance']['remainingJourney']['googleDrivingMinutes'],10)
        self.assertEqual(canonical['provenance']['traffic']['durationSeconds'],600)
        self.assertEqual(canonical['provenance']['traffic']['requestDepartureAt'],now.isoformat(timespec='seconds'))
        self.assertEqual(canonical['provenance']['traffic']['sourceFixAt'],now.isoformat(timespec='seconds'))

    def test_unmatched_road_fallback_maps_first_geofence_entry_and_downstream_dwell(self):
        sample,match,_selection,_acquired=self._matched_traffic_fixture()
        now=dt.datetime.fromisoformat(sample['observedAt'])
        sample.update(busLongitude=0,targetLongitude=.006,_targetIdentity='geo:0.0000,0.0060')
        points=(RouteWaypoint('current_bus_fix',0,0,'current_fix'),
                RouteWaypoint('stop',0,.004),RouteWaypoint('student_target',0,.006))
        ids=tuple(p.waypoint_id for p in points)
        plan=JourneyPlan('boundary-live','target-scope','boundary-route',ids,
            (PlanStop(ids[0]),PlanStop(ids[1],90),PlanStop(ids[2])),ids[-1])
        selection=RouteSelection(plan,points,'explicit')
        traffic=self.provider(waypoints=points,requested_at=now,departure_hypothesis_at=now,
            observed_gps_at=now,journey_id=plan.journey_id,target_id=plan.target_id,route_id=plan.route_id)
        traffic=replace(traffic,legs=(replace(traffic.legs[0],duration_seconds=600),traffic.legs[1]),duration_seconds=900)
        from stoptime.remaining_journey import CurrentProgress
        progress=CurrentProgress(now,0,plan.route_id,plan.journey_id,plan.target_id,provider_match_state='exact_fix')
        acquired=RouteTrafficResult(traffic,progress,True,'traffic_received',None)
        center=estimate_remaining_journey(EstimateInput(plan,traffic,now,progress,route_plan_source='explicit'))
        mapping=traffic.geofence_mapping
        self.assertEqual(mapping.leg_index,0)
        expected=center.arrival_earliest-dt.timedelta(seconds=mapping.suffix_driving_seconds(traffic.legs)+90)
        result=evaluate_route_eta(sample,selection,acquired,now=now,max_traffic_age_seconds=180)
        self.assertEqual(result.arrival_at,expected)
        self.assertEqual(result.reason,'road_to_geofence_from_geometry')
        self.assertEqual(result.provenance.status_reason,result.reason)
        self.assertEqual(result.provenance.traffic['durationSeconds'],900)
        self.assertEqual(result.provenance.estimate['geofenceMapping']['suffixDwellSeconds'],90)
        outlook=outlook_from_evaluation(result,sample,journey_id=plan.journey_id,direction='toSchool',
            issued_at=now,trigger='scheduled',causes=('scheduled',),opportunity_key='boundary-roundtrip')
        with tempfile.TemporaryDirectory() as folder:
            journal=Journal(Path(folder)/'journal.sqlite')
            try:
                journal.record_outlook(outlook,IssueDecision(True,True,primary_cause='scheduled',
                    causes=('scheduled',),opportunity_key='boundary-roundtrip'))
                canonical=journal.current_eta_result(plan.journey_id,'2026-09-30','toSchool','geofence',now=now)['currentOutlook']
            finally:journal.close()
        self.assertEqual(canonical['provenance']['remainingJourney']['geofenceMapping']['entryLegIndex'],0)
        self.assertEqual(canonical['provenance']['traffic']['durationSeconds'],900)
        restored=RouteTrafficEvidence.from_state(traffic.to_state(),points)
        self.assertEqual(restored.geofence_mapping,mapping)
        self.assertTrue(all(leg.encoded_polyline is None for leg in restored.legs))
        restored_result=evaluate_route_eta(dict(sample),selection,replace(acquired,evidence=restored),
            now=now,max_traffic_age_seconds=180)
        self.assertEqual(restored_result.arrival_at,result.arrival_at)

    def test_progress_inside_boundary_before_confirmation_cannot_readd_source_wait(self):
        sample,match,selection,acquired=self._matched_traffic_fixture()
        source=dt.datetime.fromisoformat(sample['observedAt'])
        now=source+dt.timedelta(seconds=30)
        sample.update(observedAt=now.isoformat(),gpsLastUpdate=now.isoformat(),
                      busLongitude=.0285,arrivalConfirmed=False)
        progress=replace(acquired.progress,fix_at=now,provider_match_state='validated_projection',
            provider_leg_index=0,provider_leg_fraction=.9,source_wait_seconds=240)
        acquired=replace(acquired,progress=progress)
        result=evaluate_route_eta(sample,selection,acquired,now=now,max_traffic_age_seconds=180)
        self.assertEqual(result.status,'bounds_only')
        self.assertIsNone(result.arrival_at)
        self.assertEqual(result.low_at,now)
        self.assertEqual(result.high_at,now+dt.timedelta(seconds=300))
        self.assertEqual(result.reason,'road_to_geofence_from_geometry')
        self.assertEqual(result.provenance.estimate['geofenceMapping']['suffixDwellSeconds'],240)
        self.assertEqual(result.provenance.traffic['durationSeconds'],600)

    def test_no_geometry_fallback_is_explicit_and_matched_history_is_never_clipped(self):
        for distance in (1000,0):
            with self.subTest(distance=distance):
                sample,match,selection,acquired=self._matched_traffic_fixture()
                now=dt.datetime.fromisoformat(sample['observedAt'])
                traffic=replace(acquired.evidence,geofence_mapping=None,distance_meters=distance,
                    legs=(replace(acquired.evidence.legs[0],encoded_polyline=None,distance_meters=distance),))
                acquired=replace(acquired,evidence=traffic)
                result=evaluate_route_eta(sample,selection,acquired,now=now,max_traffic_age_seconds=180)
                if distance:
                    self.assertEqual(result.reason,'road_to_geofence_distance_approximation')
                    self.assertLess(result.arrival_at,now+dt.timedelta(minutes=10))
                    self.assertEqual(result.provenance.estimate['geofenceMapping']['method'],
                                     'ordered_distance_radius_approximation')
                else:
                    self.assertEqual(result.reason,'geofence_mapping_unavailable_center_time_proxy')
                    self.assertEqual(result.arrival_at,now+dt.timedelta(minutes=10))
                    self.assertIn('geofence_boundary_mapping',result.provenance.estimate['unsupportedComponents'])
                result=evaluate_route_eta(sample,selection,acquired,now=now,
                    max_traffic_age_seconds=180,current_match=match)
                self.assertEqual(result.arrival_at,now+dt.timedelta(seconds=400))
                self.assertEqual(result.model_version,'matched-history-traffic-v5')
                self.assertNotIn('geofenceMapping',result.provenance.estimate)

    def test_learned_route_order_uses_observed_visits_and_current_upstream_suffix(self):
        prior, sample = self._morning_history_fixture()
        inferred = prior.learning.learned_stops()
        self.assertEqual(len(inferred), 2)
        # Deliberately reverse the marginal ordinal ranks. The completed
        # trajectories consistently visit the farther stop before the nearer one.
        reversed_ordinals = [
            replace(stop, relative_ordinal_to_target=3 - stop.position_before_target)
            for stop in inferred
        ]
        match = match_current_route(sample, prior.learning.journeys, local_timezone=UTC)
        with patch.object(prior.learning.before(dt.date(2026,9,30)), "learned_stops", return_value=reversed_ordinals):
            selected = _select_route_plan_strict(
                sample, journey_id="live", target_id="target-scope", learner=prior.learning, current_match=match,
            )

        self.assertIsNotNone(selected.plan)
        first_observed = next(stop for stop in reversed_ordinals if stop.position_before_target == 2)
        second_observed = next(stop for stop in reversed_ordinals if stop.position_before_target == 1)
        self.assertEqual(selected.plan.waypoints, (
            f"{first_observed.physical_stop_id}@{first_observed.occurrence_role}",
            f"{second_observed.physical_stop_id}@{second_observed.occurrence_role}",
            "student_target",
        ))
        # The live point lies after the first stop and before the second. Its
        # matched historical suffix applies even while the live stage says upstream.
        self.assertEqual(selected.current_waypoint_index, 0)
        self.assertEqual(selected.current_fix_at, dt.datetime.fromisoformat(sample["gpsLastUpdate"]))
        controller = RouteTrafficController(api_key=None, enabled=False, interval_seconds=180,
                                            max_requests=48)
        current_waypoints = controller._waypoints(
            selected,
            fresh_fix=(sample["busLatitude"], sample["busLongitude"], selected.current_fix_at),
        )
        self.assertEqual(tuple(point.waypoint_id for point in current_waypoints), (
            "current_bus_fix",
            f"{second_observed.physical_stop_id}@{second_observed.occurrence_role}",
            "student_target",
        ))

    def test_live_fix_does_not_choose_between_divergent_supported_corridors(self):
        prior, sample = self._morning_history_fixture(divergent_paths=True)
        self.assertEqual(len(prior.learning.learned_stops()), 2)
        match = match_current_route(sample, prior.learning.journeys, local_timezone=UTC)
        selected = _select_route_plan_strict(
            sample, journey_id="live", target_id="target-scope", learner=prior.learning, current_match=match,
        )
        self.assertIsNone(selected.plan)
        self.assertEqual(selected.reason, "historical_current_path_ambiguous")


    def test_public_history_selection_requests_a_comparable_direct_road_probe(self):
        for divergent in (False,True):
            with self.subTest(divergent=divergent):
                prior,sample=self._morning_history_fixture(divergent_paths=divergent)
                match=match_current_route(sample,prior.learning.journeys,local_timezone=UTC)
                self.assertTrue(match.usable)
                selected=select_route_plan(sample,journey_id='live',target_id='target-scope',
                    learner=prior.learning,current_match=match)
                self.assertEqual(selected.source,'historical_traffic_proxy')
                self.assertEqual(selected.plan.waypoints,('current_bus_fix','student_target'))
                self.assertEqual(selected.waypoints[0].kind,'current_fix')
                self.assertEqual(selected.current_fix_at,match.source_fix_at)
                self.assertEqual(selected.current_source_wait_seconds,0)

    def test_school_position_before_departure_prefers_predeparture_then_remaining_history(self):
        from stoptime.route_learning import RouteLearner
        journeys={}
        for n in range(5):
            day=dt.date(2026,9,21)+dt.timedelta(days=n)
            base=dt.datetime.combine(day,dt.time(21),tzinfo=UTC)
            arrival=base+dt.timedelta(minutes=25+n)
            key=(day.isoformat(),'ROUTE','fromschool','RUN','geo:0.0000,0.0300')
            moments=((0,0),(60,0),(120,.003),(1500+n*60,.03))
            journeys[key]=tuple(SimpleNamespace(fix_at=base+dt.timedelta(seconds=seconds),
                observed_at=base+dt.timedelta(seconds=seconds),latitude=0,longitude=lon,
                remaining_minutes=(arrival-base-dt.timedelta(seconds=seconds)).total_seconds()/60,
                origin_latitude=0,origin_longitude=0,route_code='ROUTE',trip_type='fromschool',
                target_identity='geo:0.0000,0.0300') for seconds,lon in moments)
        learner=RouteLearner(journeys,UTC)
        now=dt.datetime(2026,9,30,21,tzinfo=UTC)
        sample={'serviceDate':'2026-09-30','route_label':'ROUTE','run_label':'RUN','tripType':'from_school',
            '_targetIdentity':'geo:0.0000,0.0300','targetLatitude':0,'targetLongitude':.03,
            'originLatitude':0,'originLongitude':0,'busLatitude':0,'busLongitude':0,
            'gpsLastUpdate':now.isoformat(),'observedAt':now.isoformat(),
            'telemetryState':'fresh','identityEvidenceState':'matched'}
        match=match_current_route(sample,learner.journeys,local_timezone=UTC)
        self.assertTrue(match.usable,match.reason)
        selected=select_route_plan(sample,journey_id='school-phase',target_id='target-scope',
            learner=learner,current_match=match)
        self.assertEqual(selected.waypoints[0].kind,'fixed_stop')
        unavailable=RouteTrafficResult(None,None,False,'traffic_not_requested',None)
        early=evaluate_route_eta(sample,selected,unavailable,now=now,max_traffic_age_seconds=180,
            current_match=match,learner=learner)
        self.assertEqual(early.method,'historical_arrival_baseline')
        self.assertEqual(early.evidence_status,'conditional')
        later=now+dt.timedelta(minutes=2)
        moving={**sample,'observedAt':later.isoformat(),'gpsLastUpdate':later.isoformat(),
            'busLongitude':.003}
        moving_match=match_current_route(moving,learner.journeys,local_timezone=UTC)
        self.assertTrue(moving_match.usable,moving_match.reason)
        selected=select_route_plan(moving,journey_id='school-phase',target_id='target-scope',
            learner=learner,current_match=moving_match)
        self.assertEqual(selected.waypoints[0].kind,'current_fix')
        result=evaluate_route_eta(moving,selected,unavailable,now=later,max_traffic_age_seconds=180,
            current_match=moving_match,learner=learner)
        self.assertEqual(result.method,'route_history_current')
        self.assertEqual(result.evidence_status,'current')
        self.assertEqual(result.model_version,'matched-history-traffic-v5')

    def test_new_matched_fix_projects_cached_school_route_despite_upstream_stage(self):
        now = dt.datetime(2026, 9, 29, 21, tzinfo=UTC)
        selection = self.selection(now)
        controller = RouteTrafficController(api_key="synthetic", enabled=True, interval_seconds=180,
                                            max_requests=48)
        with patch("stoptime.route_acquisition.compute_route_traffic", side_effect=self.provider):
            controller.acquire(selection, now=now)
        controller.enabled = False
        fix_at = now + dt.timedelta(seconds=30)
        still_at_school = controller.acquire(selection, now=fix_at,
                                             fresh_fix=(0, 0, fix_at),
                                             identity_state="matched")
        self.assertEqual(still_at_school.progress.provider_match_state, "stationary_match")
        waiting = estimate_remaining_journey(EstimateInput(
            selection.plan, still_at_school.evidence, fix_at, still_at_school.progress,
            route_plan_source="explicit"))
        self.assertEqual(waiting.status, "conditional")
        upstream = controller.acquire(selection, now=fix_at,
                                      fresh_fix=(0, .005, fix_at), identity_state="matched")
        self.assertIsNotNone(upstream.progress)
        self.assertEqual(controller._waypoints(selection, fresh_fix=(0, .005, fix_at),
                                                ), (RouteWaypoint("current_bus_fix",0,.005,"current_fix"), *selection.waypoints[1:]))
        observed = controller.acquire(selection, now=fix_at,
                                      fresh_fix=(0, .005, fix_at), identity_state="matched")
        self.assertIsNotNone(observed.progress)
        outcome = estimate_remaining_journey(EstimateInput(selection.plan, observed.evidence, fix_at,
                                                            observed.progress, route_plan_source="explicit"))
        self.assertEqual(outcome.status, "current")
        self.assertEqual(outcome.arrival_earliest, fix_at + dt.timedelta(minutes=9))
        sample = {
            "serviceDate": "2026-09-29", "targetStopTime": "16:30", "targetLatitude": 0,
            "targetLongitude": .02, "gpsLastUpdate": fix_at.isoformat(),
            "observedAt": fix_at.isoformat(), "telemetryState": "fresh",
            "identityEvidenceState": "matched", "predictionState": "blocked",
            "outlookStatusReason": "insufficient_route_baseline", "routeEvidenceState": "warming",
        }
        evaluation = evaluate_route_eta(sample, selection, observed, now=fix_at,
                                              max_traffic_age_seconds=180)
        self.assertEqual(evaluation.method, "route_traffic_current")
        issued = outlook_from_evaluation(evaluation, sample, journey_id="journey",
                                         direction="fromSchool", issued_at=fix_at,
                                         trigger="scheduled", causes=("scheduled",),
                                         opportunity_key="synthetic-route-current")
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                journal.record_outlook(issued, IssueDecision(True, True,
                    primary_cause="scheduled", causes=("scheduled",),
                    opportunity_key="synthetic-route-current"))
                journal.record_telemetry({
                    "observedAt": (fix_at + dt.timedelta(seconds=1)).isoformat(),
                    "receivedAt": (fix_at + dt.timedelta(seconds=1)).isoformat(),
                    "fixAt": fix_at.isoformat(), "serviceDate": "2026-09-29",
                    "direction": "fromSchool", "journeyId": "journey", "targetEvent": "geofence",
                    "telemetryState": "fresh", "identityEvidenceState": "matched",
                    "predictionState": "blocked", "predictionBlockedReason": "insufficient_route_baseline",
                }, direction="fromSchool")
                result = journal.current_eta_result("journey", "2026-09-29", "fromSchool",
                                                    "geofence", now=fix_at + dt.timedelta(seconds=2))
                self.assertEqual(result["currentOutlook"]["method"], "route_traffic_current")
                self.assertEqual(result["currentOutlook"]["currentState"], "current")
            finally:
                journal.close()

    def test_arrival_transition_keeps_proxy_traffic_excluded(self):
        from stoptime.history import CandidateEvaluation
        history, sample = self._morning_history_fixture()
        now = dt.datetime.fromisoformat(sample["observedAt"])
        match = match_current_route(sample, history.learning.journeys, local_timezone=UTC)
        self.assertTrue(match.usable)
        points = (RouteWaypoint("current_bus_fix", sample["busLatitude"], sample["busLongitude"], "current_fix"),
                  RouteWaypoint("student_target", sample["targetLatitude"], sample["targetLongitude"]))
        ids = tuple(point.waypoint_id for point in points)
        plan = JourneyPlan("arrival-test", "target-scope", "route", ids,
                           tuple(PlanStop(identifier) for identifier in ids), ids[-1])
        selection = RouteSelection(plan, points, "historical_traffic_proxy")
        traffic = self.provider(waypoints=points, requested_at=now, departure_hypothesis_at=now,
            observed_gps_at=now, journey_id=plan.journey_id, target_id=plan.target_id, route_id=plan.route_id)
        sample["arrivalConfirmed"] = True
        proxy = evaluate_route_eta(sample, selection, RouteTrafficResult(traffic,None,True,"traffic_received",None),
            now=now, max_traffic_age_seconds=180, current_match=match)
        self.assertEqual(proxy.provenance.traffic["disposition"], "excluded")
        arrived = carry_provenance(CandidateEvaluation(status="observed_arrival", method="observed_arrival",
            reason="arrival_confirmed", evidence_at=now, fix_at=now), proxy)
        key="sched:arrival-test:geofence:1"
        outlook=outlook_from_evaluation(arrived,sample,journey_id=plan.journey_id,direction="toSchool",
            issued_at=now,trigger="scheduled",causes=["scheduled"],opportunity_key=key)
        with tempfile.TemporaryDirectory() as folder:
            journal=Journal(Path(folder)/"journal.sqlite")
            try:
                saved=journal.record_outlook(outlook,IssueDecision(True,True,primary_cause="scheduled",
                    causes=("scheduled",),opportunity_key=key))
                self.assertTrue(saved["inserted"])
            finally:journal.close()

    def test_watch_raw_source_and_google_responses_persist_latest_route_outlook(self):
        now = dt.datetime.now(UTC).replace(microsecond=0)
        local = now.astimezone(ZoneInfo("America/Chicago"))
        departure = (local + dt.timedelta(minutes=4)).strftime("%H:%M")
        target_time = (local + dt.timedelta(minutes=25)).strftime("%H:%M")
        trip = {"trip_id": "synthetic-trip", "route_label": "SYNTHETIC", "run_label": "RUN",
                "direction": "from_school", "bus": {"bus_id": "vehicle"},
                "school_stop": {"latitude": 0, "longitude": 0, "scheduled_time": departure},
                "family_stop": {"latitude": 0, "longitude": .02, "scheduled_time": target_time}}
        student = {"display_name": "Synthetic", "student_id": "student", "access": "granted"}
        api = IdentityCheckedSource(types.SimpleNamespace(get_live_bus=None))
        responses = iter((
            {"bus_id": "vehicle", "latitude": 0, "longitude": 0,
             "reported_at": (now - dt.timedelta(minutes=27)).isoformat()},
            {"bus_id": "vehicle", "latitude": 0, "longitude": 0,
             "reported_at": (now - dt.timedelta(seconds=5)).isoformat()},
        ))

        def raw_source(_student, _trip):
            try:
                return next(responses)
            except StopIteration:
                raise tracker.CollectorTerminationRequested()

        def raw_google(_url, *, body, **_kwargs):
            points = [body["origin"]["location"]["latLng"],
                      *(item["location"]["latLng"] for item in body["intermediates"]),
                      body["destination"]["location"]["latLng"]]
            legs = []
            for a, b in zip(points, points[1:]):
                geometry = polyline(((a["latitude"], a["longitude"]),
                                     (b["latitude"], b["longitude"])))
                legs.append({"duration": "300s", "distanceMeters": 1000,
                             "polyline": {"encodedPolyline": geometry}})
            return {"routes": [{"duration": f"{300 * len(legs)}s",
                                "distanceMeters": 1000 * len(legs), "legs": legs,
                                "polyline": {"encodedPolyline": polyline(((p["latitude"], p["longitude"]) for p in points))}}]}

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            plan_path = root / "route-plan.local.json"
            plan_path.write_text(json.dumps({"schemaVersion": 1, "routes": [{
                "route_label": "SYNTHETIC", "run_label": "RUN", "tripType": "from_school",
                "target": {"latitude": 0, "longitude": .02, "time": target_time},
                "stops": [{"id": "middle", "latitude": 0, "longitude": .01,
                           "dwellSeconds": 60}], "departureTime": departure,
                "timezone": "America/Chicago"}]}))
            os.chmod(plan_path, 0o600)
            output = io.StringIO()
            with patch.object(api.inner, "get_live_bus", side_effect=raw_source), patch(
                "stoptime.route_traffic.http_json", side_effect=raw_google
            ), patch.object(tracker, "keychain_get_password", return_value="synthetic-password"), patch.object(
                tracker, "account_context", return_value=(api, student, [trip])
            ), patch.object(tracker.time, "sleep"), redirect_stdout(output):
                tracker.main([
                    "--email", "parent@example.test", "--student", "Synthetic",
                    "--trip", "SYNTHETIC", "--watch", "--interval", "30",
                    "--traffic-eta", "--google-api-key", "synthetic-key",
                    "--route-plan", str(plan_path), "--journal", str(root / "journal.sqlite"),
                    "--state-file", str(root / "state.json"), "--log", str(root / "history.csv"), "--json",
                ])
            published = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith("{")]
            self.assertTrue(any(item.get("method") == "route_traffic_conditional" for item in published),
                            [(item.get("method"), item.get("statusReason"),
                              (item.get("provenance") or {}).get("traffic", {}).get("reasonCodes"))
                             for item in published])
            journal = Journal(root / "journal.sqlite")
            try:
                latest = journal.current_eta_result(published[0]["journeyId"], local.date().isoformat(),
                                                    "fromSchool", "geofence", now=dt.datetime.now(UTC))
                self.assertIn(latest["currentOutlook"]["method"],
                              {"route_traffic_conditional", "route_traffic_current"})
            finally:
                journal.close()
            read_output = io.StringIO()
            with (patch.object(tracker, "installed_current_eta", return_value=latest) as read,
                  patch.object(tracker, "account_context", side_effect=AssertionError("network read")),
                  patch.object(tracker, "keychain_get_google_api_key", side_effect=AssertionError("keychain read")),
                  redirect_stdout(read_output)):
                self.assertEqual(tracker.main(["--trip", "from_school", "--email",
                                                      "parent@example.test", "--traffic-eta", "--json"]), 0)
            read.assert_called_once_with("from_school")
            self.assertEqual(json.loads(read_output.getvalue())["currentOutlook"]["method"],
                             latest["currentOutlook"]["method"])



if __name__ == "__main__":
    unittest.main()
