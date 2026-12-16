import household_support  # noqa: F401
import contextlib
import datetime as dt
import io
import tempfile
import unittest
import statistics
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo
from stoptime.route_learning import RouteLearner
from stoptime.history import EstimateProvenance
from stoptime.predeparture import _arrival_clock_point, historical_predeparture
from stoptime.predeparture_service import save_context, emit, read_emitted, preauth_schedule_fallback, write_private
from stoptime.eta_policy import outlook_from_evaluation
from stoptime.forecasting import ForecastIssuancePolicy
from stoptime.journal import Journal
from stoptime.run_state import CollectorLease, CollectorRunState
from stoptime.parent import project_outlook

ZONE=ZoneInfo('America/Chicago')
NOW=dt.datetime(2026,9,30,14,0,tzinfo=ZONE)
SAMPLE={'route_label':'synthetic-route','run_label':'synthetic-run','tripType':'from_school',
        '_targetIdentity':'geo:40.0300,-100.0000','targetLatitude':40.03,'targetLongitude':-100.,
        'targetStopTime':'16:30','originLatitude':40.,'originLongitude':-100.,'originStopTime':'16:05',
        'serviceDate':'2026-09-30','identityEvidenceState':'missing','telemetryState':'no_current_fix'}


def learner(days=None):
    days=days or [dt.date(2026,9,21)+dt.timedelta(days=n) for n in range(5)]
    journeys={}
    for index,day in enumerate(days):
        arrival=dt.datetime.combine(day,dt.time(16,28+index%5),tzinfo=ZONE)
        moments=[(dt.time(16,5),40.),(dt.time(16,6),40.),(dt.time(16,7),40.003),(arrival.time(),40.03)]
        key=(day.isoformat(),'synthetic-route','fromschool','synthetic-run','geo:40.0300,-100.0000')
        points=[]
        for clock,lat in moments:
            fix=dt.datetime.combine(day,clock,tzinfo=ZONE)
            points.append(SimpleNamespace(fix_at=fix,observed_at=fix,remaining_minutes=(arrival-fix).total_seconds()/60,
                latitude=lat,longitude=-100.,origin_latitude=40.,origin_longitude=-100.))
        journeys[key]=tuple(points)
    return RouteLearner(journeys,ZONE)


class PredepartureTests(unittest.TestCase):
    def setUp(self):
        weather = patch('stoptime.weather.emit_weather', return_value=0)
        weather.start()
        self.addCleanup(weather.stop)

    def test_no_gps_still_emits_causal_history_range(self):
        sample=dict(SAMPLE)
        result=historical_predeparture(sample,learner(),now=NOW)
        self.assertEqual(result.method,'historical_arrival_baseline')
        self.assertEqual(result.comparable_journeys,5)
        self.assertIsNone(result.confidence_percent)
        self.assertLess(result.low_at,result.arrival_at)
        self.assertGreater(result.high_at,result.arrival_at)
        summary=result.provenance.predeparture_history
        self.assertEqual(summary['weekdayUsed'],summary['weekdayJourneys']>0)
        self.assertEqual(result.provenance.estimate['roadTrafficUsed'],False)

    def test_same_weekday_days_are_weighted_and_current_day_excluded(self):
        days=[dt.date(2026,9,30)-dt.timedelta(days=7*n) for n in range(6)]
        sample=dict(SAMPLE)
        result=historical_predeparture(sample,learner(days),now=NOW)
        self.assertEqual(result.comparable_journeys,5)
        self.assertTrue(result.provenance.predeparture_history['weekdayUsed'])
        self.assertLess(result.evidence_at,NOW)

    def test_cross_scope_or_origin_and_terminal_rejected(self):
        for change in ({'route_label':'other'},{'_targetIdentity':'other'},{'originLatitude':41.},
                       {'identityEvidenceState':'mismatch'},{'arrivalConfirmed':True}):
            self.assertIsNone(historical_predeparture({**SAMPLE,**change},learner(),now=NOW))

    def test_target_coordinate_mismatch_and_early_observed_departure_reject_preliminary(self):
        for change in ({'targetLatitude':41.},
                       {'busLatitude':40.01,'busLongitude':-100.,'telemetryState':'fresh',
                        'identityEvidenceState':'matched','gpsLastUpdate':NOW.isoformat()}):
            with self.subTest(change=change):
                sample={**SAMPLE,**change}
                self.assertIsNone(historical_predeparture(sample,learner(),now=NOW))
                from stoptime.eta_policy import evaluate_route_eta
                from stoptime.route_acquisition import RouteTrafficResult
                from stoptime.route_plan import RouteSelection
                result=evaluate_route_eta(sample,RouteSelection(None,source='historical_traffic_proxy'),
                    RouteTrafficResult(None,None,False,'traffic_not_requested',None),now=NOW,
                    max_traffic_age_seconds=180,learner=learner())
                self.assertEqual(result.status,'insufficient_evidence')

    def test_forecast_roundtrip_and_read_only_projection(self):
        sample=dict(SAMPLE);evaluation=historical_predeparture(sample,learner(),now=NOW)
        outlook=outlook_from_evaluation(evaluation,sample,journey_id='synthetic-journey',direction='fromSchool',
                    issued_at=NOW,trigger='scheduled',causes=['scheduled'],opportunity_key='sched:synthetic-journey:geofence:1')
        with tempfile.TemporaryDirectory() as d:
            j=Journal(Path(d)/'observations.sqlite3')
            j.record_outlook(outlook,ForecastIssuancePolicy().decide(outlook,['scheduled'],NOW))
            result=j.current_eta_result('synthetic-journey','2026-09-30','fromSchool','geofence',now=NOW)
            j.close()
        self.assertEqual(result['currentOutlook']['currentState'],'current')
        projected=project_outlook({},result['currentOutlook'],NOW)
        self.assertEqual(projected['state'],'preliminary')
        self.assertEqual(projected['basis'],'past_trips')
        self.assertIsNotNone(projected['assumedDepartureAt'])
        self.assertNotIn('route_label',projected)

    def test_application_emission_every_five_minutes_separate_from_publisher(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);save_context(SAMPLE,'synthetic-assignment',path,now=NOW)
            with patch('stoptime.predeparture_service.HistoryModel.from_csv',return_value=SimpleNamespace(learning=learner())):
                self.assertEqual(emit(path,now=NOW),1)
                self.assertEqual(emit(path,now=NOW+dt.timedelta(minutes=1)),0)
                self.assertEqual(emit(path,now=NOW+dt.timedelta(minutes=5)),1)
            result=read_emitted(path,'fromSchool',now=NOW+dt.timedelta(minutes=6),assignment_hash='synthetic-assignment')
            self.assertEqual(result['method'],'historical_arrival_baseline')
            self.assertIsNone(read_emitted(path,'fromSchool',now=NOW+dt.timedelta(minutes=6),assignment_hash='other'))
            self.assertIsNone(read_emitted(path,'fromSchool',now=NOW+dt.timedelta(minutes=16)))
            self.assertEqual((path/'afternoon-predeparture.json').stat().st_mode&0o777,0o600)

    def test_attempt_snapshot_captures_optional_route_and_provider_scenario(self):
        from stoptime.history import CandidateEvaluation
        from stoptime.route_acquisition import RouteTrafficResult
        from stoptime.route_plan import RouteSelection
        selection = RouteSelection(None, source='synthetic-route-plan', reason='synthetic_selected')
        acquired = RouteTrafficResult(None, None, True, 'synthetic_provider_result', NOW)
        scenario = CandidateEvaluation(
            status='point_forecast', method='historical_arrival_baseline',
            reason='synthetic_route_scenario', estimate_minutes=20, low_minutes=18,
            high_minutes=22, evidence_at=NOW, high_at=NOW + dt.timedelta(minutes=22),
            evidence_status='conditional', baseline_applicability=True,
        )
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);save_context(SAMPLE,'synthetic-assignment',path,now=NOW)
            with patch('stoptime.predeparture_service.HistoryModel.from_csv',
                       return_value=SimpleNamespace(learning=learner())), \
                 patch('stoptime.predeparture_service.planning_traffic',
                       return_value=(selection, acquired, 'synthetic-planning-journey')), \
                 patch('stoptime.eta_policy.evaluate_route_eta', return_value=scenario):
                self.assertEqual(emit(path,now=NOW),1)
            journal=Journal(path/'observations.sqlite3',read_only=True)
            try:
                evidence=journal.prediction_evidence(
                    as_of=dt.datetime.now(dt.timezone.utc)+dt.timedelta(seconds=2)
                )
            finally:journal.close()
        self.assertEqual(len(evidence['attempts']),1)
        snapshots={item['id']:item for item in evidence['snapshots']}
        refs=evidence['attempts'][0]['snapshotIds']
        inputs=snapshots[refs['inputs']]['payload']
        self.assertEqual(inputs['selectedRoute']['source'],'synthetic-route-plan')
        self.assertEqual(inputs['trafficEvidence']['reason'],'synthetic_provider_result')
        self.assertEqual(inputs['decisionInputs']['optionalTrafficScenarioUsed'],True)

    def test_emission_reuses_persisted_outlook_and_publisher_projects_it(self):
        from stoptime.parent import snapshot
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);save_context(SAMPLE,'synthetic-assignment',path,now=NOW)
            with patch('stoptime.predeparture_service.HistoryModel.from_csv',return_value=SimpleNamespace(learning=learner())):
                self.assertEqual(emit(path,now=NOW),1)
                first=read_emitted(path,'fromSchool',now=NOW)
                (path/'afternoon-predeparture.json').unlink()
                self.assertEqual(emit(path,now=NOW+dt.timedelta(minutes=1)),0)
                reused=read_emitted(path,'fromSchool',now=NOW+dt.timedelta(minutes=1))
                self.assertEqual(reused['outlookId'],first['outlookId'])
                self.assertEqual(reused['issuedAt'],first['issuedAt'])
            projected=snapshot(path,now=NOW+dt.timedelta(minutes=1))
            self.assertEqual(projected['trips']['fromSchool']['state'],'preliminary')

    def test_cached_outlook_identity_and_clock_must_match_private_envelope(self):
        from stoptime.predeparture_service import read_private
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);save_context(SAMPLE,'synthetic-assignment',path,now=NOW)
            with patch('stoptime.predeparture_service.HistoryModel.from_csv',return_value=SimpleNamespace(learning=learner())):
                self.assertEqual(emit(path,now=NOW),1)
            cache_path=path/'afternoon-predeparture.json'
            original=read_private(cache_path)
            self.assertIsNotNone(read_emitted(path,'fromSchool',now=NOW))
            for change in ({'direction':'toSchool'}, {'serviceDate':'2026-09-29'},
                           {'issuedAt':(NOW-dt.timedelta(seconds=1)).isoformat()}):
                with self.subTest(change=change):
                    mutated={**original,'outlook':{**original['outlook'],**change}}
                    write_private(cache_path,mutated)
                    self.assertIsNone(read_emitted(path,'fromSchool',now=NOW))
            write_private(cache_path,original)
            self.assertIsNotNone(read_emitted(path,'fromSchool',now=NOW))

    def test_cli_preserves_owner_key_file_for_install_and_emit(self):
        import sys
        from stoptime.predeparture_service import main
        with patch.object(sys,'argv',['predeparture_service.py','--install','--data-dir','synthetic-data',
                                     '--google-api-key-file','synthetic-key-file']), \
             patch('stoptime.predeparture_service.install') as install:
            with contextlib.redirect_stdout(io.StringIO()):
                main()
            install.assert_called_once_with(Path('synthetic-data'),google_api_key_file=Path('synthetic-key-file'))
        with patch.object(sys,'argv',['predeparture_service.py','--data-dir','synthetic-data',
                                     '--google-api-key-file','synthetic-key-file']), \
             patch('stoptime.predeparture_service.emit',return_value=0) as emit:
            with contextlib.redirect_stdout(io.StringIO()):
                main()
            emit.assert_called_once_with(Path('synthetic-data'),google_api_key_file=Path('synthetic-key-file'))

    def test_planning_ends_before_departure_and_rejects_special_service(self):
        self.assertIsNone(historical_predeparture(dict(SAMPLE),learner(),now=NOW.replace(hour=16,minute=12)))
        self.assertIsNone(historical_predeparture({**SAMPLE,'_normalServiceDay':False},learner(),now=NOW))
        with tempfile.TemporaryDirectory() as d:
            from stoptime.predeparture_service import write_private
            path=Path(d);save_context(SAMPLE,'synthetic-assignment',path,now=NOW)
            with patch('stoptime.predeparture_service.HistoryModel.from_csv',return_value=SimpleNamespace(learning=learner())):
                emit(path,now=NOW.replace(hour=16,minute=0))
            self.assertIsNone(read_emitted(path,'fromSchool',now=NOW.replace(hour=16,minute=12)))
            write_private(path/'afternoon-prediction-context.json',[])
            self.assertEqual(emit(path,now=NOW),0)

    def test_current_road_traffic_adjusts_historical_bus_overhead(self):
        history=learner()
        for points in history.journeys.values():
            p=points[1]
            p.traffic_fetched_at=p.fix_at+dt.timedelta(seconds=1)
            p.traffic_source_fix_at=p.fix_at
            p.traffic_request_departure_at=p.fix_at
            p.traffic_duration_seconds=600
            p.traffic_source_latitude=40.;p.traffic_source_longitude=-100.
            p.traffic_provider='google_routes';p.traffic_method='traffic_aware'
            p.traffic_destination_identity='geo:40.0300,-100.0000'
        sample=dict(SAMPLE)
        traffic=SimpleNamespace(origin_kind='fixed_stop',waypoint_ids=('origin','target'),
            fetched_at=NOW,requested_at=NOW,departure_hypothesis_at=NOW.replace(hour=16,minute=6,second=30),
            provider_departure_at=NOW.replace(hour=16,minute=6,second=30),duration_seconds=900,
            waypoint_coordinates=((40.,-100.),(40.03,-100.)))
        baseline=historical_predeparture(dict(sample),history,now=NOW)
        result=historical_predeparture(sample,history,now=NOW,traffic_evidence=traffic)
        self.assertEqual(result.method,'route_traffic_conditional')
        self.assertEqual(result.arrival_at,baseline.arrival_at+dt.timedelta(minutes=5))
        self.assertEqual(result.details['residualJourneys'],5)
        outlook=outlook_from_evaluation(result,sample,journey_id='synthetic-journey',direction='fromSchool',
            issued_at=NOW,trigger='scheduled',causes=['scheduled'],opportunity_key='sched:synthetic-journey:geofence:1')
        with tempfile.TemporaryDirectory() as d:
            j=Journal(Path(d)/'journal.sqlite')
            j.record_outlook(outlook,ForecastIssuancePolicy().decide(outlook,['scheduled'],NOW))
            canonical=j.current_eta_result('synthetic-journey','2026-09-30','fromSchool','geofence',now=NOW)
            j.close()
        self.assertEqual(canonical['currentOutlook']['currentState'],'current')
        self.assertEqual(project_outlook({},canonical['currentOutlook'],NOW)['state'],'conditional')
        traffic.fetched_at=NOW-dt.timedelta(minutes=4)
        self.assertEqual(historical_predeparture(dict(SAMPLE),history,now=NOW,traffic_evidence=traffic).method,'historical_arrival_baseline')

    def test_fixed_origin_predeparture_pairs_need_no_gps_but_must_be_near_departure(self):
        traffic=SimpleNamespace(origin_kind='fixed_stop',waypoint_ids=('origin','target'),
            waypoint_coordinates=((40.,-100.),(40.03,-100.)),requested_at=NOW,fetched_at=NOW,
            departure_hypothesis_at=NOW.replace(hour=16,minute=6,second=30),
            provider_departure_at=NOW.replace(hour=16,minute=6,second=30),duration_seconds=900)
        for mode in ('near_departure','old_fetch','fabricated_gps'):
            with self.subTest(mode=mode):
                history=learner()
                for points in history.journeys.values():
                    p=points[1]
                    p.traffic_fetched_at=p.fix_at+dt.timedelta(seconds=1)
                    if mode=='old_fetch':p.traffic_fetched_at-=dt.timedelta(minutes=6)
                    p.traffic_source_fix_at=p.fix_at if mode=='fabricated_gps' else None
                    p.traffic_request_departure_at=p.fix_at+dt.timedelta(seconds=30)
                    p.traffic_duration_seconds=600
                    p.traffic_source_latitude=40.;p.traffic_source_longitude=-100.
                    p.traffic_provider='google_routes';p.traffic_method='traffic_aware_fixed_origin'
                    p.traffic_destination_identity=SAMPLE['_targetIdentity']
                baseline=historical_predeparture(dict(SAMPLE),history,now=NOW)
                result=historical_predeparture(dict(SAMPLE),history,now=NOW,traffic_evidence=traffic)
                if mode=='near_departure':
                    self.assertEqual(result.method,'route_traffic_conditional')
                    self.assertEqual(result.arrival_at,baseline.arrival_at+dt.timedelta(minutes=5))
                    self.assertEqual(result.details['residualJourneys'],5)
                else:
                    self.assertEqual(result.method,'historical_arrival_baseline')
                    self.assertEqual(result.arrival_at,baseline.arrival_at)

    def test_moving_traffic_uses_remaining_history_without_readding_departure(self):
        from stoptime.predeparture import historical_current_traffic
        sample={**SAMPLE,'gpsLastUpdate':NOW.isoformat(),'observedAt':NOW.isoformat(),
            'telemetryState':'fresh','identityEvidenceState':'matched','busLatitude':40.01,'busLongitude':-100.}
        positions=[]
        for n in range(3):
            fix=NOW-dt.timedelta(days=n+1)
            p=SimpleNamespace(latitude=40.01,longitude=-100.,fix_at=fix,
                traffic_fetched_at=fix+dt.timedelta(seconds=1),traffic_source_fix_at=fix,
                traffic_duration_seconds=300,traffic_source_latitude=40.01,traffic_source_longitude=-100.,
                traffic_provider='google_routes',traffic_method='traffic_aware',traffic_destination_identity='geo:40.0300,-100.0000')
            positions.append(SimpleNamespace(point=p,session_id=(fix.date().isoformat(),)))
        match=SimpleNamespace(usable=True,positions=positions,remaining_seconds=(420,480,540),
            source_fix_at=NOW,observed_at=NOW,history_cutoff_date='2026-09-30')
        traffic=SimpleNamespace(origin_kind='current_fix',waypoint_ids=('current_bus_fix','student_target'),
            fetched_at=NOW,requested_at=NOW,departure_hypothesis_at=NOW,observed_gps_at=NOW,
            provider_departure_at=NOW,duration_seconds=600,
            waypoint_coordinates=((40.01,-100.),(40.03,-100.)))
        result=historical_current_traffic(sample,match,traffic,now=NOW)
        self.assertEqual(result.arrival_at,NOW+dt.timedelta(minutes=13))
        self.assertEqual((result.high_at-result.low_at).total_seconds(),132)
        self.assertLessEqual(result.low_at,result.arrival_at)
        self.assertGreaterEqual(result.high_at,result.arrival_at)
        self.assertEqual(result.method,'route_traffic_current')
        self.assertIsNone(historical_current_traffic({**sample,'arrivalConfirmed':True},match,traffic,now=NOW))
        self.assertIsNone(historical_current_traffic({**sample,'identityEvidenceState':'mismatch'},match,traffic,now=NOW))
        outlook=outlook_from_evaluation(result,sample,journey_id='synthetic-journey',direction='fromSchool',
            issued_at=NOW,trigger='scheduled',causes=['scheduled'],opportunity_key='sched:synthetic-journey:geofence:1')
        with tempfile.TemporaryDirectory() as d:
            j=Journal(Path(d)/'journal.sqlite')
            j.record_outlook(outlook,ForecastIssuancePolicy().decide(outlook,['scheduled'],NOW))
            canonical=j.current_eta_result('synthetic-journey','2026-09-30','fromSchool','geofence',now=NOW)
            j.close()
        self.assertEqual(project_outlook({},canonical['currentOutlook'],NOW)['state'],'live')
        # A center-destination road time is not a lower bound on entry into
        # the surrounding geofence when no historical target mapping exists.
        for position in positions:position.point.traffic_duration_seconds=None
        unpaired=historical_current_traffic(sample,match,traffic,now=NOW)
        self.assertEqual(unpaired.method,'route_history_current')
        self.assertEqual(unpaired.arrival_at,NOW+dt.timedelta(minutes=8))
        self.assertEqual(unpaired.provenance.traffic['disposition'],'excluded')
        # Even one observed mapping may inform a provisional estimate; large
        # negative residuals are legitimate for geofence vs center targets.
        positions[0].point.traffic_duration_seconds=720
        mapped=historical_current_traffic(sample,match,traffic,now=NOW)
        self.assertEqual(mapped.method,'route_traffic_current')
        self.assertEqual(mapped.arrival_at,NOW+dt.timedelta(minutes=8))
        self.assertEqual(mapped.comparable_journeys,3)
        self.assertEqual(mapped.details['residualJourneys'],1)

    def _matched_fixture(self,count=17,paired=0):
        sample={**SAMPLE,'gpsLastUpdate':NOW.isoformat(),'observedAt':NOW.isoformat(),
            'telemetryState':'fresh','identityEvidenceState':'matched',
            'busLatitude':40.01,'busLongitude':-100.}
        positions=[]
        remaining=tuple(60*(n+1) for n in range(count))
        for n in range(count):
            fix=NOW-dt.timedelta(days=n+1)
            p=SimpleNamespace(latitude=40.01,longitude=-100.,fix_at=fix,
                traffic_fetched_at=fix+dt.timedelta(seconds=1),traffic_source_fix_at=fix,
                traffic_duration_seconds=700 if n<paired else None,
                traffic_source_latitude=40.01,traffic_source_longitude=-100.,
                traffic_provider='google_routes',traffic_method='traffic_aware',
                traffic_destination_identity='geo:40.0300,-100.0000')
            positions.append(SimpleNamespace(point=p,session_id=(fix.date().isoformat(),)))
        match=SimpleNamespace(usable=True,positions=positions,remaining_seconds=remaining,
            source_fix_at=NOW,observed_at=NOW,history_cutoff_date='2026-09-30')
        traffic=SimpleNamespace(origin_kind='current_fix',waypoint_ids=('current_bus_fix','student_target'),
            waypoint_coordinates=((40.01,-100.),(40.03,-100.)),requested_at=NOW,
            departure_hypothesis_at=NOW,fetched_at=NOW,observed_gps_at=NOW,
            provider_departure_at=NOW,duration_seconds=600,
            journey_id='synthetic-journey',target_id='synthetic-target-scope',route_id='synthetic-route')
        return sample,match,traffic

    def test_zero_one_three_and_many_road_pairs_keep_all_seventeen_days(self):
        from stoptime.predeparture import historical_current_traffic
        for paired in (0,1,3,17):
            with self.subTest(paired=paired):
                sample,match,traffic=self._matched_fixture(paired=paired)
                adjusted=[max(0,h-100) if n<paired else h for n,h in enumerate(match.remaining_seconds)]
                result=historical_current_traffic(sample,match,traffic,now=NOW)
                self.assertEqual(result.arrival_at,NOW+dt.timedelta(seconds=statistics.median(adjusted)))
                self.assertEqual(result.comparable_journeys,17)
                self.assertEqual(result.details['residualJourneys'],paired)
                self.assertEqual(result.provenance.estimate['sampleJourneys'],17)
                self.assertEqual(result.provenance.estimate['trafficBaselineJourneys'],paired)
                self.assertEqual(result.provenance.status_reason,result.reason)
                self.assertIsNone(result.confidence_percent)
                self.assertLessEqual(result.low_at,result.arrival_at)
                self.assertGreaterEqual(result.high_at,result.arrival_at)

    def test_selected_quantile_provenance_reconciles_and_replaces_discarded_branch(self):
        from stoptime.predeparture import historical_current_traffic
        sample,match,traffic=self._matched_fixture(paired=3)
        discarded=EstimateProvenance(estimate={
            'departureAssumedAt':'2026-09-15T20:30:00Z',
            'departureEvidence':{'selectedSource':'discarded_candidate'},
        })
        adjusted=[max(0,h-100) if n<3 else h for n,h in enumerate(match.remaining_seconds)]
        result=historical_current_traffic(sample,match,traffic,now=NOW,base=discarded)
        provenance=result.provenance.estimate
        reconstructed=dt.datetime.fromisoformat(provenance['anchorAt'])+dt.timedelta(seconds=provenance['selectedRemainingSeconds'])
        self.assertLess(abs((reconstructed-result.arrival_at).total_seconds()),1)
        self.assertEqual(result.arrival_at,NOW+dt.timedelta(seconds=statistics.median(adjusted)))
        self.assertNotIn('departureAssumedAt',provenance)
        self.assertNotIn('departureEvidence',provenance)

    def test_fractional_weighted_quantile_survives_selected_issue_and_bounds_only_read(self):
        from stoptime.predeparture import historical_current_traffic
        from stoptime.dashboard import _public_provenance
        sample,match,traffic=self._matched_fixture(count=3)
        anchor=NOW-dt.timedelta(microseconds=375000)
        match.source_fix_at=anchor
        sample['gpsLastUpdate']=anchor.isoformat()
        match.remaining_seconds=(60.125,125.5,300.875)
        for position,weight in zip(match.positions,(.1,.3,.6)):
            position.evidence_weight=weight
        evaluation=historical_current_traffic(sample,match,traffic,now=NOW)
        estimate=evaluation.provenance.estimate
        self.assertAlmostEqual(estimate['selectedRemainingSeconds'], 222.9305555556)
        issued=outlook_from_evaluation(evaluation,sample,journey_id='synthetic-journey',direction='fromSchool',
            issued_at=NOW,trigger='scheduled',causes=['scheduled'],opportunity_key='sched:synthetic-journey:geofence:matched')
        with tempfile.TemporaryDirectory() as folder:
            journal=Journal(Path(folder)/'journal.sqlite')
            journal.record_outlook(issued,ForecastIssuancePolicy().decide(issued,['scheduled'],NOW))
            read=journal.current_eta_result('synthetic-journey','2026-09-30','fromSchool','geofence',now=NOW)['currentOutlook']
            remaining=read['provenance']['remainingJourney']
            reconstructed=dt.datetime.fromisoformat(remaining['anchorAt'])+dt.timedelta(seconds=remaining['selectedRemainingSeconds'])
            self.assertLess(abs((reconstructed-dt.datetime.fromisoformat(read['predictedArrivalAt'])).total_seconds()),1)
            self.assertEqual(remaining['aggregationRule'],'weighted_quantile_adjusted_v4')
            self.assertEqual(remaining['departureBasis'],'not_used')
            self.assertEqual(read['provenance']['gps']['fixAt'], anchor.astimezone(dt.timezone.utc).isoformat(timespec='seconds'))
            traffic_read=read['provenance']['traffic']
            self.assertEqual(traffic_read['sourceFixAt'],NOW.astimezone(dt.timezone.utc).isoformat(timespec='seconds'))
            self.assertEqual(traffic_read['fetchedAt'],traffic.fetched_at.astimezone(dt.timezone.utc).isoformat(timespec='seconds'))
            public=_public_provenance(read['provenance'])['remainingJourney']
            for key in ('anchorAt','selectedRemainingSeconds','aggregationRule','departureBasis'):
                self.assertNotIn(key,public)
            # With a source clock just before now, selected point is past while
            # the upper interval remains future; issuance/read must stay bounds-only.
            sample2,match2,_=self._matched_fixture(count=3)
            match2.source_fix_at=NOW-dt.timedelta(seconds=30)
            sample2['gpsLastUpdate']=match2.source_fix_at.isoformat()
            match2.remaining_seconds=(20,20,20)
            bounds=historical_current_traffic(sample2,match2,None,now=NOW)
            self.assertEqual(bounds.status,'bounds_only')
            bounds_issue=outlook_from_evaluation(bounds,sample2,journey_id='synthetic-journey',direction='fromSchool',
                issued_at=NOW,trigger='scheduled',causes=['scheduled'],opportunity_key='sched:synthetic-journey:geofence:bounds')
            bounds_receipt=journal.record_outlook(bounds_issue,ForecastIssuancePolicy().decide(bounds_issue,['scheduled'],NOW))
            bounds_read=journal.outlook_by_id(bounds_receipt['id'])
            self.assertEqual(bounds_read['outlookKind'],'bounds_only')
            self.assertIsNone(bounds_read['predictedArrivalAt'])
            journal.close()

    def test_missing_stale_and_incomparable_traffic_keep_history_point(self):
        from stoptime.predeparture import historical_current_traffic
        for mode in ('missing','stale','ordered_now','ordered_history','fixed_origin_history','historical_origin','target','bad_fix'):
            with self.subTest(mode=mode):
                sample,match,traffic=self._matched_fixture(paired=17)
                if mode=='missing':traffic=None
                elif mode=='stale':traffic.fetched_at=NOW-dt.timedelta(minutes=4)
                elif mode=='ordered_now':traffic.waypoint_ids=('current_bus_fix','stop','student_target')
                elif mode=='ordered_history':
                    for position in match.positions:position.point.traffic_method='traffic_aware_ordered_route'
                elif mode=='fixed_origin_history':
                    for position in match.positions:
                        position.point.traffic_method='traffic_aware_fixed_origin'
                        position.point.traffic_source_fix_at=None
                elif mode=='historical_origin':
                    for position in match.positions:
                        position.point.latitude=40.014
                        position.point.traffic_source_latitude=40.014
                elif mode=='target':
                    for position in match.positions:position.point.traffic_destination_identity='other-target'
                elif mode=='bad_fix':
                    for position in match.positions:
                        position.point.traffic_source_fix_at=position.point.fix_at-dt.timedelta(minutes=4)
                result=historical_current_traffic(sample,match,traffic,now=NOW)
                self.assertEqual(result.arrival_at,NOW+dt.timedelta(minutes=9))
                self.assertEqual(result.method,'route_history_current')
                self.assertFalse(result.provenance.estimate['roadTrafficUsed'])
                self.assertNotEqual(result.provenance.traffic['disposition'],'used')

    def test_cached_projection_and_fetch_delay_preserve_source_anchor_and_raw_traffic(self):
        from stoptime.predeparture import historical_current_traffic
        sample,match,traffic=self._matched_fixture(paired=17)
        sample['gpsLastUpdate']=(NOW-dt.timedelta(seconds=20)).isoformat()
        match.source_fix_at=NOW-dt.timedelta(seconds=20)
        traffic.observed_gps_at=NOW-dt.timedelta(seconds=60)
        traffic.requested_at=NOW-dt.timedelta(seconds=60)
        traffic.fetched_at=NOW-dt.timedelta(seconds=50)
        traffic.departure_hypothesis_at=NOW-dt.timedelta(seconds=60)
        traffic.provider_departure_at=NOW-dt.timedelta(seconds=60)
        progress=SimpleNamespace(fix_at=match.source_fix_at,provider_match_state='validated_projection',
            provider_leg_index=0,provider_leg_fraction=.25,journey_id=traffic.journey_id,
            target_id=traffic.target_id,route_id=traffic.route_id)
        result=historical_current_traffic(sample,match,traffic,now=NOW,progress=progress)
        expected=statistics.median(max(0,h+450-700) for h in match.remaining_seconds)
        self.assertEqual(result.arrival_at,match.source_fix_at+dt.timedelta(seconds=expected))
        raw=result.provenance.traffic
        self.assertEqual(raw['durationSeconds'],600)
        self.assertEqual(raw['requestedAt'],traffic.requested_at.isoformat())
        self.assertEqual(raw['fetchedAt'],traffic.fetched_at.isoformat())
        self.assertEqual(raw['providerDepartureAt'],traffic.provider_departure_at.isoformat())
        self.assertEqual(raw['requestDepartureAt'],traffic.departure_hypothesis_at.isoformat())
        self.assertEqual(result.provenance.estimate['googleDrivingMinutes'],7.5)
        # A later provider fetch cannot restart a source-anchored bus duration.
        traffic.observed_gps_at=match.source_fix_at
        traffic.fetched_at=NOW
        traffic.requested_at=match.source_fix_at
        traffic.departure_hypothesis_at=match.source_fix_at
        traffic.provider_departure_at=match.source_fix_at
        result=historical_current_traffic(sample,match,traffic,now=NOW)
        self.assertEqual(result.arrival_at,match.source_fix_at+dt.timedelta(minutes=7,seconds=20))

    def test_one_observation_per_service_day(self):
        from stoptime.predeparture import historical_current_traffic
        sample,match,traffic=self._matched_fixture(paired=17)
        duplicate=SimpleNamespace(point=match.positions[0].point,
            session_id=(match.positions[0].session_id[0],'second-run'),score=1)
        match.positions=match.positions+[duplicate]
        match.remaining_seconds=match.remaining_seconds+(3600,)
        result=historical_current_traffic(sample,match,traffic,now=NOW)
        self.assertEqual(result.comparable_journeys,17)
        self.assertEqual(result.arrival_at,NOW+dt.timedelta(minutes=7,seconds=20))

    def test_predeparture_sparse_pairs_keep_full_fifteen_day_arrival_cohort(self):
        days=[dt.date(2026,9,10)+dt.timedelta(days=n) for n in range(15)]
        history=learner(days)
        for points in list(history.journeys.values())[:6]:
            p=points[1]
            p.traffic_fetched_at=p.fix_at+dt.timedelta(seconds=1)
            p.traffic_source_fix_at=p.fix_at
            p.traffic_request_departure_at=p.fix_at
            p.traffic_duration_seconds=600
            p.traffic_source_latitude=40.;p.traffic_source_longitude=-100.
            p.traffic_provider='google_routes';p.traffic_method='traffic_aware'
            p.traffic_destination_identity='geo:40.0300,-100.0000'
        traffic=SimpleNamespace(origin_kind='fixed_stop',waypoint_ids=('origin','target'),
            waypoint_coordinates=((40.,-100.),(40.03,-100.)),requested_at=NOW,fetched_at=NOW,
            departure_hypothesis_at=NOW.replace(hour=16,minute=6,second=30),
            provider_departure_at=NOW.replace(hour=16,minute=6,second=30),duration_seconds=900)
        sample=dict(SAMPLE)
        result=historical_predeparture(sample,history,now=NOW,traffic_evidence=traffic)
        # Every day stays in the blend; only the six paired days shift by the road delta.
        rows={day:(16*60+28+n%5+(5 if n<6 else 0),) for n,day in enumerate(days)}
        midnight=NOW.replace(hour=0,minute=0)
        expected=_arrival_clock_point(rows,midnight.date())
        self.assertAlmostEqual((result.arrival_at-midnight).total_seconds()/60,expected,places=6)
        self.assertEqual(result.comparable_journeys,15)
        self.assertEqual(result.details['residualJourneys'],6)
        summary=result.provenance.predeparture_history
        self.assertEqual(summary['weekdayUsed'],summary['weekdayJourneys']>0)
        self.assertLessEqual(result.low_at,NOW.replace(hour=16,minute=26))
        self.assertGreaterEqual(result.high_at,NOW.replace(hour=16,minute=38))
        self.assertEqual(result.provenance.traffic['durationSeconds'],900)

    def test_expired_context_or_no_service_does_not_emit(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);save_context(SAMPLE,'synthetic-assignment',path,now=NOW-dt.timedelta(days=8))
            with patch('stoptime.predeparture_service.HistoryModel.from_csv') as model:
                self.assertEqual(emit(path,now=NOW),0);model.assert_not_called()

    def test_pre_auth_failure_projects_only_recent_approved_schedule(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)
            save_context(SAMPLE,'synthetic-assignment',path,now=NOW-dt.timedelta(minutes=10))
            state=CollectorRunState(path/'afternoon-state.json',now=lambda:NOW.isoformat())
            state.start(service_date=NOW.date().isoformat(),direction='fromSchool')
            state.fail('credentials_unavailable')
            fallback=preauth_schedule_fallback(path,'fromSchool',now=NOW)
            self.assertEqual(fallback['direction'],'fromSchool')
            self.assertEqual(fallback['targetStopTime'],'16:30')
            self.assertEqual(fallback['serviceDate'],NOW.date().isoformat())
            self.assertNotIn('arrival',fallback)
            self.assertIsNone(preauth_schedule_fallback(path,'fromSchool','different-assignment',now=NOW))

    def test_authenticated_failure_cannot_use_pre_auth_schedule_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)
            save_context(SAMPLE,'synthetic-assignment',path,now=NOW-dt.timedelta(minutes=10))
            state=CollectorRunState(path/'afternoon-state.json',now=lambda:NOW.isoformat())
            state.start(service_date=NOW.date().isoformat(),direction='fromSchool')
            state.record_api_response(has_live=False)
            state.fail('fatal_error')
            self.assertIsNone(preauth_schedule_fallback(path,'fromSchool',now=NOW))

    def test_planning_yields_while_the_live_collector_is_evaluating(self):
        # 2026-11-05: history-only planning issues slipped between live traffic
        # estimates every five minutes and briefly became the newest result.
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);save_context(SAMPLE,'synthetic-assignment',path,now=NOW-dt.timedelta(minutes=10))
            state=CollectorRunState(path/'afternoon-state.json',now=lambda:NOW.isoformat())
            state.start('synthetic-journey',service_date=NOW.date().isoformat(),direction='fromSchool',
                        assignment_target_hash='synthetic-assignment')
            journal=Journal(path/'observations.sqlite3')
            journal.record_prediction_attempt(
                producer='tracker_geofence',attempted_at=NOW-dt.timedelta(seconds=30),
                scope={'serviceDate':NOW.date().isoformat(),'direction':'fromSchool','journeyId':'synthetic-journey',
                       'targetEvent':'geofence','targetIdentityHash':None},
                snapshots={},outlook=None,decision={'shouldIssue':True},reconstruction_scope='bounded')
            journal.close()
            with patch('stoptime.predeparture_service.HistoryModel.from_csv',return_value=SimpleNamespace(learning=learner())):
                self.assertEqual(emit(path,now=NOW),0)
                # Once the collector has been quiet past the window, planning may issue again.
                quiet=NOW+dt.timedelta(seconds=75)
                state._now=lambda:quiet.isoformat()
                state.set_prediction('blocked','gps_stale')
                self.assertEqual(emit(path,now=quiet),1)

    def _slow_collector(self, path):
        """A tracking collector whose last evaluation is past the 90-second attempt window."""
        save_context(SAMPLE,'synthetic-assignment',path,now=NOW-dt.timedelta(minutes=10))
        state=CollectorRunState(path/'afternoon-state.json',now=lambda:NOW.isoformat())
        state.start('synthetic-journey',service_date=NOW.date().isoformat(),direction='fromSchool',
                    assignment_target_hash='synthetic-assignment')
        journal=Journal(path/'observations.sqlite3')
        journal.record_prediction_attempt(
            producer='tracker_geofence',attempted_at=NOW-dt.timedelta(seconds=150),
            scope={'serviceDate':NOW.date().isoformat(),'direction':'fromSchool','journeyId':'synthetic-journey',
                   'targetEvent':'geofence','targetIdentityHash':None},
            snapshots={},outlook=None,decision={'shouldIssue':True},reconstruction_scope='bounded')
        journal.close()
        state.set_prediction('blocked','gps_stale')

    def test_planning_stays_down_through_a_slow_collector_cycle(self):
        # 2026-11-06: collector cycles stretched past 90 seconds and history-only
        # planning rows ("traffic unavailable") landed between live estimates.
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);self._slow_collector(path)
            with patch('stoptime.predeparture_service.HistoryModel.from_csv',return_value=SimpleNamespace(learning=learner())):
                with CollectorLease(path/'afternoon-state.json'):
                    self.assertEqual(emit(path,now=NOW),0)
                # The collector has exited; planning may issue again.
                self.assertEqual(emit(path,now=NOW),1)

    def test_planning_does_not_write_when_the_collector_starts_mid_evaluation(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);self._slow_collector(path)
            lease=CollectorLease(path/'afternoon-state.json')
            def model(*args,**kwargs):
                lease.acquire()
                return SimpleNamespace(learning=learner())
            try:
                with patch('stoptime.predeparture_service.HistoryModel.from_csv',side_effect=model):
                    self.assertEqual(emit(path,now=NOW),0)
            finally:lease.release()
            self.assertFalse((path/'afternoon-predeparture.json').exists())

if __name__=='__main__':unittest.main()
