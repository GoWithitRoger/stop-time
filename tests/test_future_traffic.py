"""Synthetic early forecast traffic, shared acquisition ownership and expiry."""
import household_support  # noqa: F401
import datetime as dt
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from stoptime.forecasting import ForecastIssuancePolicy, future_traffic_max_age_seconds
from stoptime.journal import Journal
from stoptime.parent import snapshot
from stoptime.predeparture_service import emit, save_context, read_emitted, write_private, planning_allowed
from stoptime.route_acquisition import RouteTrafficController
from stoptime.route_learning import RouteLearner
from stoptime.route_plan import select_route_plan
from stoptime.route_traffic import RouteTrafficEvidence, RouteLegEvidence, compute_route_traffic
from stoptime.errors import StopTimeError
from stoptime.predeparture import historical_predeparture, _arrival_clock_point
from stoptime.eta_policy import evaluate_route_eta, outlook_from_evaluation, target_identity_hash
from stoptime.run_state import CollectorRunState, CollectorLease, read_run_state
from stoptime.tracker import service_window_already_attempted

ZONE = ZoneInfo('America/Chicago')
NOW = dt.datetime(2026, 9, 30, 5, 15, tzinfo=ZONE).astimezone(dt.timezone.utc)
SAMPLE = {'route_label': 'synthetic-route', 'run_label': 'synthetic-run', 'tripType': 'to_school',
          '_targetIdentity': 'geo:40.0300,-100.0000', 'targetLatitude': 40.03, 'targetLongitude': -100.,
          'targetStopTime': '07:35', 'originLatitude': 40.08, 'originLongitude': -100.,
          'originStopTime': '08:00', 'serviceDate': '2026-09-30',
          'identityEvidenceState': 'missing', 'telemetryState': 'no_current_fix', 'observedAt': NOW.isoformat()}
ENTRY = {'route_label': SAMPLE['route_label'], 'run_label': SAMPLE['run_label'], 'tripType': SAMPLE['tripType'],
         'target': {'latitude': 40.03, 'longitude': -100., 'time': '07:35'},
         'origin': {'id': 'preceding-stop', 'latitude': 40.01, 'longitude': -100.},
         'departureTime': '07:25', 'timezone': 'America/Chicago', 'stops': []}


def history():
    journeys = {}
    for index in range(5):
        day = dt.date(2026, 9, 21) + dt.timedelta(days=index)
        arrival = dt.datetime.combine(day, dt.time(7, 32 + index), tzinfo=ZONE)
        source = arrival - dt.timedelta(minutes=10)
        key = (day.isoformat(), SAMPLE['route_label'], 'toschool', SAMPLE['run_label'], SAMPLE['_targetIdentity'])
        journeys[key] = tuple(SimpleNamespace(fix_at=at, observed_at=at,
            remaining_minutes=(arrival-at).total_seconds()/60, latitude=lat, longitude=-100.,
            origin_latitude=40.08, origin_longitude=-100.)
            for at, lat in ((source, 40.01), (arrival, 40.0272)))
    return RouteLearner(journeys, ZONE)


def polyline(points):
    encoded=[];previous=(0,0)
    for latitude,longitude in points:
        current=(round(latitude*100000),round(longitude*100000))
        for difference in (current[0]-previous[0],current[1]-previous[1]):
            value=difference<<1 if difference>=0 else ~(difference<<1)
            while value>=0x20:
                encoded.append(chr((0x20|(value&0x1f))+63));value>>=5
            encoded.append(chr(value+63))
        previous=current
    return ''.join(encoded)


def provider(**kwargs):
    points = kwargs['waypoints']; now = kwargs['requested_at']; departure = kwargs['departure_hypothesis_at']
    legs = tuple(RouteLegEvidence(f'{a.waypoint_id}->{b.waypoint_id}', a.waypoint_id,
                  b.waypoint_id, 600, 2000, polyline(((a.latitude,a.longitude),(b.latitude,b.longitude))), static_duration_seconds=600)
                 for a, b in zip(points, points[1:]))
    return RouteTrafficEvidence(kwargs['journey_id'], kwargs['target_id'], kwargs['route_id'],
        points[0].kind, kwargs.get('observed_gps_at'), now, now, departure, departure, True,
        tuple(p.waypoint_id for p in points), tuple((p.latitude, p.longitude) for p in points),
        legs, sum(p.duration_seconds for p in legs), sum(p.distance_meters for p in legs),
        static_duration_seconds=sum(p.static_duration_seconds for p in legs))


def history_with_departures(paired=0):
    journeys={}
    for index in range(16):
        day=dt.date(2026,9,1)+dt.timedelta(days=index)
        arrival=dt.datetime.combine(day,dt.time(7,36),tzinfo=ZONE)
        departure=arrival.replace(hour=7,minute=29)
        key=(day.isoformat(),SAMPLE['route_label'],'toschool',SAMPLE['run_label'],SAMPLE['_targetIdentity'])
        points=[]
        for at,lat in ((departure-dt.timedelta(seconds=30),40.01),
                       (departure-dt.timedelta(seconds=15),40.01),
                       (departure+dt.timedelta(seconds=15),40.0125),(arrival,40.0272)):
            points.append(SimpleNamespace(fix_at=at,observed_at=at,remaining_minutes=(arrival-at).total_seconds()/60,
                latitude=lat,longitude=-100.,origin_latitude=40.08,origin_longitude=-100.))
        if index<paired:
            point=points[1]
            point.traffic_fetched_at=point.fix_at+dt.timedelta(seconds=1)
            point.traffic_source_fix_at=point.fix_at;point.traffic_request_departure_at=point.fix_at
            point.traffic_duration_seconds=600;point.traffic_source_latitude=40.01;point.traffic_source_longitude=-100.
            point.traffic_provider='google_routes';point.traffic_method='traffic_aware'
            point.traffic_destination_identity=SAMPLE['_targetIdentity']
        journeys[key]=tuple(points)
    return RouteLearner(journeys,ZONE)


def configure(path, *, enabled=True):
    route = path/'route-plan.json'; write_private(route, {'schemaVersion': 1, 'routes': [ENTRY]})
    save_context(SAMPLE, 'synthetic-assignment', path, now=NOW, traffic_settings={
        'enabled': enabled, 'routePlan': str(route), 'stateFile': str(path/'morning-state.json'),
        'intervalSeconds': 60, 'maxRequests': 48, 'profile': 'disabled'})


class FutureTrafficTests(unittest.TestCase):
    def setUp(self):
        weather = patch('stoptime.weather.emit_weather', return_value=0)
        weather.start()
        self.addCleanup(weather.stop)

    def patches(self, learner=None):
        return (patch('stoptime.predeparture_service.HistoryModel.from_csv', return_value=SimpleNamespace(learning=learner or history())),
                patch('stoptime.predeparture_service.keychain_get_google_api_key', return_value='synthetic-key'),
                patch('stoptime.route_acquisition.compute_route_traffic', side_effect=provider))

    def test_future_traffic_reuses_original_departure_and_reissues_canonical_forecast(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory); configure(path)
            # Matched historical road pairs are required for a traffic adjustment.
            model, key, traffic = self.patches(history_with_departures(5))
            with model, key, traffic as request:
                self.assertEqual(emit(path, now=NOW), 1)
                first = read_emitted(path, 'toSchool', now=NOW)
                self.assertEqual(first['method'], 'route_traffic_conditional')
                for minute in (5, 10, 15, 20):
                    self.assertEqual(emit(path, now=NOW+dt.timedelta(minutes=minute)), 1)
                    interim=read_emitted(path,'toSchool',now=NOW+dt.timedelta(minutes=minute))
                    self.assertEqual(interim['method'],'route_traffic_conditional')
                    self.assertEqual(interim['provenance']['traffic']['providerDepartureAt'],first['provenance']['traffic']['providerDepartureAt'])
                self.assertEqual(request.call_count, 1)
                # The 30-minute response is refreshed on the last five-minute slot
                # before it ages out, not on the slot that would find it expired.
                self.assertEqual(emit(path, now=NOW+dt.timedelta(minutes=25)), 1)
                self.assertEqual(request.call_count, 2)
                latest = read_emitted(path, 'toSchool', now=NOW+dt.timedelta(minutes=26))
            self.assertNotEqual(first['outlookId'], latest['outlookId'])
            provenance = latest['provenance']['traffic']
            self.assertEqual(provenance['state'], 'conditional')
            self.assertEqual(provenance['phase'], 'predeparture_forecast')
            self.assertEqual(provenance['refresh']['maxAgeSeconds'], 1800)
            self.assertEqual(provenance['providerDepartureAt'], NOW.replace(hour=12, minute=29).isoformat(timespec='seconds'))
            self.assertGreater(request.call_args.kwargs['departure_hypothesis_at'], request.call_args.kwargs['requested_at'])
            self.assertEqual(request.call_args.kwargs['waypoints'][0].latitude, 40.01)
            run = read_run_state(path/'morning-state.json')
            self.assertEqual(run['phase'], 'planning')
            self.assertIsNone(run['lastSuccessfulApiAt'])
            self.assertEqual(run['apiResponses'], 0)
            self.assertEqual(run['requestBudget']['attempts'], 2)
            cached=run['routeTrafficState']['evidence']
            self.assertEqual(cached['geofence_mapping']['method'],'polyline_circle_intersection')
            self.assertNotIn('encoded_polyline',cached)
            self.assertTrue(all('encoded_polyline' not in leg for leg in cached['legs']))
            projected = snapshot(path, now=NOW+dt.timedelta(minutes=26))['trips']['toSchool']
            self.assertEqual(projected['state'], 'conditional')
            self.assertEqual(projected['basis'], 'history_traffic_scenario')
            self.assertEqual(projected['assumedDepartureAt'], provenance['providerDepartureAt'].replace('+00:00', 'Z'))
            self.assertLessEqual(dt.datetime.fromisoformat(projected['expiresAt'].replace('Z','+00:00')),
                                 dt.datetime.fromisoformat(latest['issuedAt'])+dt.timedelta(minutes=10))
            journal = Journal(path/'observations.sqlite3', read_only=True)
            try:
                canonical = journal.current_eta_result(run['journeyId'], '2026-09-30', 'toSchool', 'geofence',
                                                       now=NOW+dt.timedelta(minutes=26))['currentOutlook']
                self.assertEqual(canonical['currentState'], 'current')
                expired = journal.outlook_by_id(first['outlookId'], now=NOW+dt.timedelta(minutes=11))
                self.assertEqual(expired['currentState'], 'current')
                self.assertEqual(expired['evidenceStatus'], 'limited')
            finally: journal.close()

    def adjusted(self, *, road=600, normal=600, static=True, historical=None, entry=None):
        learner=historical or history();sample=dict(SAMPLE)
        selection=select_route_plan(sample,journey_id='synthetic-composition',
            target_id=target_identity_hash(SAMPLE['_targetIdentity']),explicit_entries=[entry or ENTRY],learner=learner)
        controller=RouteTrafficController(api_key='synthetic',enabled=True,interval_seconds=60,
                                         max_requests=48,forecast_departure=True)
        def measurement(**kwargs):
            value=provider(**kwargs)
            legs=tuple(replace(leg,duration_seconds=road,static_duration_seconds=normal if static else None) for leg in value.legs)
            return replace(value,legs=legs,duration_seconds=road*len(legs),static_duration_seconds=normal*len(legs) if static else None)
        with patch('stoptime.route_acquisition.compute_route_traffic',side_effect=measurement):
            acquired=controller.acquire(selection,now=NOW)
        baseline=historical_predeparture(dict(SAMPLE),learner,now=NOW)
        result=evaluate_route_eta(sample,selection,acquired,now=NOW,max_traffic_age_seconds=180,learner=learner)
        return baseline,result,sample,acquired,selection

    def test_unpaired_forecast_traffic_never_shifts_bus_history_arrival_or_replaces_it_with_car_time(self):
        # Sixteen exact-scope journeys all reach the geofence at 07:36. Google
        # staticDuration is free-flow time, so without matched historical road
        # pairs the forecast must not move the bus-history arrival at all.
        journeys={}
        for index in range(16):
            day=dt.date(2026,9,1)+dt.timedelta(days=index)
            arrival=dt.datetime.combine(day,dt.time(7,36),tzinfo=ZONE)
            key=(day.isoformat(),SAMPLE['route_label'],'toschool',SAMPLE['run_label'],SAMPLE['_targetIdentity'])
            journeys[key]=tuple(SimpleNamespace(fix_at=at,observed_at=at,remaining_minutes=(arrival-at).total_seconds()/60,
                latitude=lat,longitude=-100.,origin_latitude=40.08,origin_longitude=-100.)
                for at,lat in ((arrival-dt.timedelta(minutes=14),40.01),(arrival,40.0272)))
        entry={**ENTRY,'stops':[{'id':'intermediate','latitude':40.02,'longitude':-100.,'dwellSeconds':60}]}
        cases=((history(),ENTRY),(RouteLearner(journeys,ZONE),ENTRY),(history_with_departures(0),entry))
        for learner,route in cases:
            for road,normal in ((900,600),(300,600),(600,600),(600,3600)):
                with self.subTest(road=road,normal=normal,journeys=len(learner.journeys)):
                    baseline,result,sample,_,_=self.adjusted(road=road,normal=normal,historical=learner,entry=route)
                    self.assertEqual((result.arrival_at,result.low_at,result.high_at),
                                     (baseline.arrival_at,baseline.low_at,baseline.high_at))
                    self.assertEqual(result.method,'historical_arrival_baseline')
                    self.assertEqual(result.model_version,'predeparture-arrival-v4')
                    self.assertEqual(result.details['residualJourneys'],0)
                    self.assertFalse(result.provenance.estimate['roadTrafficUsed'])
                    self.assertNotIn('trafficDeltaMinutes',result.provenance.estimate)
                    self.assertEqual(result.provenance.traffic['disposition'],'excluded')
                    self.assertIn('normal_road_reference_unavailable',result.provenance.traffic['reasonCodes'])
        self.assertEqual(result.arrival_at.astimezone(ZONE).time(),dt.time(7,36))  # bus time, not car time

    def test_historical_preceding_departure_refines_future_request_clock_without_replacing_arrival(self):
        baseline,result,sample,acquired,selection=self.adjusted(historical=history_with_departures())
        expected=NOW.replace(hour=12,minute=29)
        self.assertEqual(selection.plan.stops[0].departure_floor_at,expected)
        self.assertEqual(acquired.evidence.provider_departure_at,expected)
        self.assertEqual(result.arrival_at,baseline.arrival_at)
        departure=result.provenance.estimate['departureEvidence']
        self.assertEqual(departure['selectedSource'],'historical_median')
        self.assertEqual(departure['supportingJourneys'],16)
        self.assertEqual(dt.datetime.fromisoformat(departure['officialAt']),NOW.replace(hour=12,minute=25))
        self.assertEqual(dt.datetime.fromisoformat(departure['historicalMedianAt']),expected)
        # The later school-end stop never becomes this clock.
        self.assertNotEqual(selection.waypoints[0].latitude,SAMPLE['originLatitude'])

    def test_one_five_and_sixteen_empirical_road_pairs_keep_full_weighted_arrival_cohort(self):
        for paired in (1,5,16):
            with self.subTest(paired=paired):
                learner=history_with_departures(paired)
                baseline,result,sample,acquired,_=self.adjusted(road=900,normal=10000,historical=learner)
                days=sorted(dt.date.fromisoformat(key[0]) for key in learner.journeys)
                fraction=acquired.evidence.geofence_mapping.leg_distance_fraction
                rows={day:(7*60+36+(5*fraction if index<paired else 0),None,None) for index,day in enumerate(days)}
                expected=dt.datetime.combine(dt.date(2026,9,30),dt.time(),tzinfo=ZONE)+dt.timedelta(minutes=_arrival_clock_point(rows,dt.date(2026,9,30)))
                self.assertEqual(result.arrival_at,expected.astimezone(dt.timezone.utc))
                self.assertGreater(result.arrival_at,baseline.arrival_at)
                self.assertEqual(result.comparable_journeys,16)
                self.assertEqual(result.details['residualJourneys'],paired)
                self.assertEqual(result.provenance.estimate['trafficBaselineJourneys'],paired)
                self.assertEqual(result.provenance.estimate['uncertaintyState'],'provisional_matched_traffic_adjustment')
                self.assertEqual(result.reason,'history_with_matched_forecast_road_traffic')
                self.assertLessEqual(result.low_at,baseline.low_at)
                self.assertGreaterEqual(result.high_at,baseline.high_at)

    def test_impossible_negative_matched_road_shift_is_excluded_without_inventing_floor(self):
        baseline,result,sample,_,_=self.adjusted(road=1,historical=history_with_departures(16))
        self.assertEqual(result.arrival_at,baseline.arrival_at)
        self.assertEqual(result.method,'historical_arrival_baseline')
        self.assertEqual(result.provenance.traffic['disposition'],'excluded')
        self.assertIn('forecast_road_anomaly_physically_incompatible',result.provenance.traffic['reasonCodes'])
        self.assertNotIn('trafficDeltaMinutes',result.provenance.estimate)

    def test_history_winner_persists_after_road_candidate_was_marked_used(self):
        _, result, sample, _, _ = self.adjusted(road=600, normal=3600)
        self.assertEqual(result.method, 'historical_arrival_baseline')
        result.provenance.traffic['disposition'] = 'used'
        outlook = outlook_from_evaluation(
            result, sample, journey_id='synthetic-composition', direction='toSchool',
            issued_at=NOW, trigger='scheduled', causes=['scheduled'],
            opportunity_key='sched:synthetic-composition:geofence:1',
        )
        decision = ForecastIssuancePolicy().decide(outlook, ['scheduled'], NOW)
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / 'observations.sqlite3')
            try:
                journal.record_outlook(outlook, decision)
            finally:
                journal.close()
        traffic = outlook.provenance['traffic']
        self.assertEqual(traffic['disposition'], 'excluded')
        self.assertNotIn('phase', traffic)
        self.assertIn('traffic_not_selected', traffic['reasonCodes'])

    def test_missing_static_preserves_history_primary_and_excludes_road_candidate(self):
        baseline,result,sample,_,_=self.adjusted(road=120,static=False)
        self.assertEqual(result.method,'historical_arrival_baseline')
        self.assertEqual(result.arrival_at,baseline.arrival_at)
        self.assertEqual(result.provenance.traffic['disposition'],'excluded')
        self.assertIn('normal_road_reference_unavailable',result.provenance.traffic['reasonCodes'])
        self.assertEqual(result.candidates[0]['name'],'fixed_origin_road_scenario')
        self.assertEqual(result.candidates[0]['disposition'],'excluded')
        self.assertEqual(result.provenance.estimate['roadTrafficUsed'],False)

    def test_missing_static_service_emits_history_with_excluded_scenario_and_no_departure_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory);configure(path)
            def legacy(**kwargs):
                evidence=provider(**kwargs)
                return replace(evidence,static_duration_seconds=None,
                    legs=tuple(replace(leg,static_duration_seconds=None) for leg in evidence.legs))
            with patch('stoptime.predeparture_service.HistoryModel.from_csv',return_value=SimpleNamespace(learning=history())), \
                    patch('stoptime.predeparture_service.keychain_get_google_api_key',return_value='synthetic'), \
                    patch('stoptime.route_acquisition.compute_route_traffic',side_effect=legacy):
                self.assertEqual(emit(path,now=NOW),1)
            emitted=read_emitted(path,'toSchool',now=NOW)
            self.assertEqual(emitted['method'],'historical_arrival_baseline')
            self.assertEqual(emitted['provenance']['traffic']['disposition'],'excluded')
            self.assertEqual(emitted['candidateEstimates'][0]['disposition'],'excluded')
            projected=snapshot(path,now=NOW)['trips']['toSchool']
            self.assertEqual(projected['state'],'preliminary')
            self.assertIsNone(projected['assumedDepartureAt'])

    def test_static_cache_serialization_is_optional_and_retains_raw_leg_reference(self):
        _,_,_,acquired,selection=self.adjusted(road=900,normal=600)
        saved=acquired.evidence.to_state()
        restored=RouteTrafficEvidence.from_state(saved,selection.waypoints)
        self.assertEqual(restored.static_duration_seconds,600)
        self.assertEqual(restored.legs[0].static_duration_seconds,600)
        saved.pop('static_duration_seconds')
        for leg in saved['legs']:leg.pop('static_duration_seconds')
        legacy=RouteTrafficEvidence.from_state(saved,selection.waypoints)
        self.assertIsNone(legacy.static_duration_seconds)
        self.assertIsNone(legacy.legs[0].static_duration_seconds)

    def test_cold_planning_heartbeat_does_not_block_baseline_or_spend_extra_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory); configure(path)
            model, key, traffic = self.patches()
            with model, key, traffic as request:
                emit(path, now=NOW)
                self.assertTrue(planning_allowed(path, 'toSchool', 'synthetic-assignment', NOW+dt.timedelta(minutes=4)))
                self.assertIsNotNone(read_emitted(path, 'toSchool', now=NOW+dt.timedelta(minutes=4)))
                emit(path, now=NOW+dt.timedelta(minutes=5))
                self.assertEqual(request.call_count, 1)

    def test_disabled_missing_key_missing_route_and_failure_preserve_history_forecast(self):
        for mode in ('disabled', 'missing_key', 'key_error', 'missing_route', 'failure'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory); configure(path, enabled=mode!='disabled')
                if mode=='missing_route': (path/'route-plan.json').unlink()
                model, key, traffic = self.patches()
                if mode=='missing_key': key=patch('stoptime.predeparture_service.keychain_get_google_api_key', return_value=None)
                if mode=='key_error': key=patch('stoptime.predeparture_service.keychain_get_google_api_key', side_effect=StopTimeError('synthetic-key-source-error'))
                if mode=='failure': traffic=patch('stoptime.route_acquisition.compute_route_traffic', side_effect=OSError('synthetic'))
                with model, key, traffic as request:
                    self.assertEqual(emit(path, now=NOW), 1)
                    self.assertEqual(read_emitted(path, 'toSchool', now=NOW)['method'], 'historical_arrival_baseline')
                    self.assertEqual(request.call_count, 1 if mode=='failure' else 0)
                if mode=='failure': self.assertEqual(read_run_state(path/'morning-state.json')['requestBudget']['attempts'], 1)

    def test_environment_key_source_is_supported_without_keychain_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory);configure(path)
            model,key,traffic=self.patches()
            with model,patch.dict('os.environ',{'GOOGLE_MAPS_API_KEY':'synthetic-environment-key'}), \
                    patch('stoptime.predeparture_service.keychain_get_google_api_key',side_effect=AssertionError('unexpected Keychain read')),traffic as request:
                self.assertEqual(emit(path,now=NOW),1)
                self.assertEqual(request.call_args.kwargs['api_key'],'synthetic-environment-key')
                self.assertNotIn('synthetic-environment-key',(path/'morning-prediction-context.json').read_text())

    def test_future_adapter_sends_expected_departure_time_not_request_time(self):
        selection=select_route_plan(SAMPLE,journey_id='synthetic',target_id='synthetic-target',
                                    explicit_entries=[ENTRY],learner=history())
        route={'duration':'600s','staticDuration':'500s','distanceMeters':2000,'legs':[{'duration':'600s','staticDuration':'500s','distanceMeters':2000}]}
        with patch('stoptime.route_traffic.http_json',return_value={'routes':[route]}) as request:
            evidence=compute_route_traffic(api_key='synthetic',waypoints=selection.waypoints,
                journey_id=selection.plan.journey_id,target_id=selection.plan.target_id,
                route_id=selection.plan.route_id,requested_at=NOW,
                departure_hypothesis_at=selection.plan.stops[0].departure_floor_at,clock=lambda:NOW)
        sent=dt.datetime.fromisoformat(request.call_args.kwargs['body']['departureTime'].replace('Z','+00:00'))
        self.assertEqual(sent,selection.plan.stops[0].departure_floor_at)
        self.assertGreater(sent,NOW)
        self.assertEqual(evidence.provider_departure_at,sent)
        self.assertEqual(evidence.static_duration_seconds,500)
        self.assertEqual(evidence.legs[0].static_duration_seconds,500)
        self.assertIn("routes.staticDuration",request.call_args.kwargs["headers"]["X-Goog-FieldMask"])
        self.assertIn("routes.legs.staticDuration",request.call_args.kwargs["headers"]["X-Goog-FieldMask"])

    def test_collector_adopts_planning_cache_and_lease_prevents_second_poll(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory); configure(path)
            model,key,traffic=self.patches()
            with model,key,traffic as request:
                emit(path,now=NOW)
                run=read_run_state(path/'morning-state.json')
                later=NOW+dt.timedelta(minutes=10)
                state=CollectorRunState(path/'morning-state.json',now=lambda:later.isoformat(),
                    service_date='2026-09-30',direction='toSchool',assignment_target_hash='synthetic-assignment')
                with CollectorLease(state.path):
                    self.assertEqual(state.start(),run['journeyId'])
                    self.assertEqual(read_run_state(state.path)['startedAt'],later.isoformat())
                    selection=select_route_plan(dict(SAMPLE,observedAt=later.isoformat()),journey_id=state.journey_id,
                        target_id=run['routeTrafficState']['evidence']['target_id'],explicit_entries=[ENTRY],learner=history())
                    controller=RouteTrafficController(api_key='synthetic',enabled=True,interval_seconds=60,
                        max_requests=48,run_state=state,forecast_departure=True)
                    acquired=controller.acquire(selection,now=later)
                    self.assertFalse(acquired.attempted)
                    self.assertEqual(acquired.evidence.requested_at,NOW)
                    # The live collector owns the journey: planning neither polls nor issues.
                    self.assertEqual(emit(path,now=later),0)
                    self.assertEqual(request.call_count,1)
                self.assertEqual(read_run_state(state.path)['requestBudget']['attempts'],1)
                self.assertIsNone(read_run_state(state.path)['lastSuccessfulApiAt'])

    def test_planning_state_does_not_claim_calendar_collection_window(self):
        previous={'phase':'planning','startedAt':NOW.isoformat()}
        self.assertFalse(service_window_already_attempted(previous,start=NOW,local_now=NOW))

    def test_one_shot_seed_can_return_to_planning_without_resetting_accounting(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory); configure(path)
            state=CollectorRunState(path/'morning-state.json',now=lambda:NOW.isoformat())
            state.start(journey_id='synthetic-one-shot',service_date='2026-09-30',direction='toSchool',
                        assignment_target_hash='synthetic-assignment')
            state.record_traffic_request(succeeded=True,request_at=NOW.isoformat())
            state.finish('one_shot')
            model,key,traffic=self.patches()
            with model,key,traffic:
                self.assertEqual(emit(path,now=NOW+dt.timedelta(minutes=5)),1)
            saved=read_run_state(state.path)
            self.assertEqual(saved['phase'],'planning')
            self.assertEqual(saved['journeyId'],'synthetic-one-shot')
            self.assertGreaterEqual(saved['requestBudget']['attempts'],1)

    def test_long_offline_restart_preserves_budget_but_clears_stale_motion(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'morning-state.json'
            state=CollectorRunState(path,now=lambda:NOW.isoformat())
            state.start(journey_id='old',service_date='2026-09-30',direction='toSchool',assignment_target_hash='synthetic-assignment')
            state.record_traffic_request(succeeded=False,request_at=NOW.isoformat())
            state.set_route_stage_state({'stage':'traveling','lastDistinctFixAt':NOW.isoformat()})
            later=NOW+dt.timedelta(hours=3)
            resumed=CollectorRunState(path,now=lambda:later.isoformat(),service_date='2026-09-30',direction='toSchool')
            self.assertNotEqual(resumed.start(),'old')
            resumed.bind_identity(service_date='2026-09-30',direction='toSchool',assignment_target_hash='synthetic-assignment')
            saved=read_run_state(path)
            self.assertEqual(saved['requestBudget']['attempts'],1)
            self.assertEqual(saved.get('routeStageState',{}),{})
            changed=CollectorRunState(path,now=lambda:later.isoformat())
            changed.start(service_date='2026-10-01',direction='toSchool',assignment_target_hash='synthetic-assignment')
            self.assertEqual(read_run_state(path)['requestBudget']['attempts'],0)

    def test_expected_clock_change_excludes_cached_road_without_reanchoring(self):
        later=NOW+dt.timedelta(minutes=5)
        selection=select_route_plan(SAMPLE,journey_id='synthetic',target_id='synthetic-target',
                                    explicit_entries=[ENTRY],learner=history())
        controller=RouteTrafficController(api_key='synthetic',enabled=True,interval_seconds=60,
                                          max_requests=48,forecast_departure=True)
        with patch('stoptime.route_acquisition.compute_route_traffic',side_effect=provider):
            first=controller.acquire(selection,now=NOW)
            changed=replace(selection,plan=replace(selection.plan,stops=(
                replace(selection.plan.stops[0],departure_floor_at=selection.plan.stops[0].departure_floor_at+dt.timedelta(minutes=10)),
                *selection.plan.stops[1:])))
            second=controller.acquire(changed,now=later)
        self.assertIsNotNone(first.evidence)
        self.assertIsNone(second.evidence)
        self.assertFalse(second.attempted)

    def test_cache_rejects_raw_geometry_keys_but_accepts_safe_mapping_method(self):
        with tempfile.TemporaryDirectory() as directory:
            state=CollectorRunState(Path(directory)/'state.json',now=lambda:NOW.isoformat())
            state.start(service_date='2026-09-30',direction='toSchool',assignment_target_hash='synthetic-assignment')
            safe={'evidence':{'geofence_mapping':{'method':'polyline_circle_intersection'}}}
            state.set_route_traffic_state(safe)
            self.assertEqual(state.current_state()['routeTrafficState'],safe)
            for private in ({'latitude':40.}, {'encoded_polyline':'synthetic'}, {'waypoint_coordinates':[[40.,-100.]]}):
                state.set_route_traffic_state({'evidence':private})
                self.assertEqual(state.current_state()['routeTrafficState'],safe)

    def test_early_cadence_transitions_to_normal_near_route(self):
        selection=select_route_plan(SAMPLE,journey_id='synthetic',target_id='synthetic-target',
                                    explicit_entries=[ENTRY],learner=history())
        controller=RouteTrafficController(api_key='synthetic',enabled=True,interval_seconds=60,
                                          max_requests=48,forecast_departure=True)
        with patch('stoptime.route_acquisition.compute_route_traffic',side_effect=provider) as request:
            for minute in (0,30,60,90):
                controller.acquire(selection,now=NOW+dt.timedelta(minutes=minute))
            self.assertEqual(request.call_count,4)
            # At06:55, the07:25 departure reaches the near-route boundary.
            acquired=controller.acquire(selection,now=NOW+dt.timedelta(minutes=100))
            self.assertTrue(acquired.attempted)
            self.assertEqual(acquired.forecast_max_age_seconds,180)
            self.assertFalse(controller.acquire(selection,now=NOW+dt.timedelta(minutes=100,seconds=30)).attempted)
            self.assertTrue(controller.acquire(selection,now=NOW+dt.timedelta(minutes=101)).attempted)
            self.assertEqual(request.call_count,6)

    def test_refresh_lands_before_the_response_ages_out_at_the_real_poll_cadence(self):
        # Production: the collector polls every 30 s (a ~35 s cycle) and planning
        # reaches traffic once per 300 s slot. leg-traffic-v1 refreshes every 180 s.
        # Refreshing on the first poll after 180 s left the page on "Last estimate"
        # every cycle, before departure and while moving.
        selection=select_route_plan(SAMPLE,journey_id='synthetic',target_id='synthetic-target',
                                    explicit_entries=[ENTRY],learner=history())
        start=NOW+dt.timedelta(minutes=100)
        for poll,cycle,polls,forecast in ((30,35,18,False),(30,35,18,True),(300,305,5,True)):
            with self.subTest(poll=poll,forecast=forecast):
                controller=RouteTrafficController(api_key='synthetic',enabled=True,interval_seconds=60,
                    max_requests=48,profile='leg-traffic-v1',forecast_departure=forecast,poll_interval_seconds=poll)
                fetches=[]
                with patch('stoptime.route_acquisition.compute_route_traffic',side_effect=provider):
                    for index in range(polls):
                        now=start+dt.timedelta(seconds=cycle*index)
                        acquired=controller.acquire(selection,now=now)
                        if not fetches or fetches[-1][0]!=acquired.evidence.fetched_at:
                            fetches.append((acquired.evidence.fetched_at,acquired.forecast_max_age_seconds or 180))
                self.assertGreaterEqual(len(fetches),3)
                for (previous,limit),(replacement,_) in zip(fetches,fetches[1:]):
                    # The replacement exists before the response it replaces ages out...
                    self.assertLessEqual((replacement-previous).total_seconds(),limit)
                    # ...without requesting more than one poll ahead of the 180 s interval.
                    self.assertGreaterEqual((replacement-previous).total_seconds(),min(180-poll-5,poll))

    def test_future_validity_cannot_be_applied_to_live_or_elapsed_evidence(self):
        base={'phase':'predeparture_forecast','state':'conditional','sourceKind':'fixed_stop','sourceFixAt':None,
            'requestedAt':NOW.isoformat(),'fetchedAt':NOW.isoformat(),
            'departureHypothesisAt':(NOW+dt.timedelta(hours=2)).isoformat(),
            'providerDepartureAt':(NOW+dt.timedelta(hours=2)).isoformat(),'refresh':{'maxAgeSeconds':1800}}
        self.assertEqual(future_traffic_max_age_seconds(base,NOW+dt.timedelta(minutes=10)),1800)
        for change in ({'sourceKind':'current_fix'}, {'sourceFixAt':NOW.isoformat()},
                       {'refresh':{'maxAgeSeconds':1801}}, {'state':'fresh'},
                       {'departureHypothesisAt':NOW.isoformat()}):
            self.assertIsNone(future_traffic_max_age_seconds({**base,**change},NOW+dt.timedelta(minutes=10)))
        self.assertIsNone(future_traffic_max_age_seconds(base,NOW+dt.timedelta(hours=2)))

    def test_exhausted_budget_never_polls_again(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory); configure(path)
            state=CollectorRunState(path/'morning-state.json',now=lambda:NOW.isoformat())
            state.start_planning(journey_id='planning-budget',service_date='2026-09-30',direction='toSchool',
                                 assignment_target_hash='synthetic-assignment')
            for _ in range(48):state.record_traffic_request(succeeded=False,request_at=NOW.isoformat())
            model,key,traffic=self.patches()
            with model,key,traffic as request:
                emit(path,now=NOW+dt.timedelta(hours=1))
                request.assert_not_called()
            self.assertEqual(read_emitted(path,'toSchool',now=NOW+dt.timedelta(hours=1))['method'],'historical_arrival_baseline')
            self.assertEqual(read_run_state(state.path)['requestBudget']['attempts'],48)


if __name__=='__main__':unittest.main()
