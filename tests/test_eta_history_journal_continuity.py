"""Synthetic regressions for useful history and immutable last-estimate clocks."""
import household_support  # noqa: F401
import datetime as dt
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from stoptime.eta_policy import evaluate_route_eta
from stoptime.journal import Journal
from stoptime.route_acquisition import RouteTrafficResult
from stoptime.route_matching import match_current_route, weighted_quantile
from stoptime.route_plan import RouteSelection
from tests import test_route_eta_core as fixtures
from tests import test_journal as journal_fixtures
UTC=dt.timezone.utc

class HistoryJournalContinuityTests(unittest.TestCase):
    def evaluate(self,sample,match,now):
        return evaluate_route_eta(dict(sample),RouteSelection(None),
            RouteTrafficResult(None,None,False,'traffic_unavailable',None),
            now=now,max_traffic_age_seconds=180,current_match=match)

    def test_weights_affect_sparse_distribution_without_dropping_days(self):
        self.assertEqual(weighted_quantile([0,100],[1,1],.5),50)
        self.assertLess(weighted_quantile([0,100],[100,1],.5),2)
        self.assertGreater(weighted_quantile([0,100],[1,100],.5),98)
        self.assertEqual(weighted_quantile([0,100],[100,1],.5),weighted_quantile([0,100],[1000,10],.5))
        prior,sample=fixtures.RouteEtaCoreTests()._morning_history_fixture()
        match=match_current_route(sample,prior.learning.journeys,local_timezone=UTC)
        self.assertEqual(len(match.positions),5)
        self.assertGreater(match.positions[-1].evidence_weight,match.positions[0].evidence_weight)
        sparse=match_current_route(sample,{match.positions[0].session_id:match.positions[0].points},local_timezone=UTC)
        self.assertTrue(sparse.usable)
        result=self.evaluate(sample,sparse,match.observed_at)
        self.assertEqual(result.comparable_journeys,1)
        self.assertEqual(result.evidence_status,'limited')
        self.assertGreaterEqual((result.high_at-result.low_at).total_seconds(),240)

    def test_mixed_paths_widen_window_and_keep_matching_position(self):
        prior,sample=fixtures.RouteEtaCoreTests()._morning_history_fixture()
        match=match_current_route(dict(sample,routeVariantState='ambiguous'),prior.learning.journeys,local_timezone=UTC)
        self.assertTrue(match.usable)
        self.assertEqual(match.route_variant_state,'mixed')
        match=replace(match,positions=tuple(replace(p,evidence_weight=1) for p in match.positions),remaining_seconds=(300,360,720,1200,1800))
        mixed=self.evaluate(sample,match,match.observed_at)
        regular=self.evaluate(sample,replace(match,route_variant_state='consistent'),match.observed_at)
        self.assertEqual(mixed.arrival_at,regular.arrival_at)
        self.assertLess(mixed.low_at,regular.low_at)
        self.assertGreater(mixed.high_at,regular.high_at)
        self.assertEqual(mixed.evidence_status,'limited')

    def test_one_and_two_prior_days_supply_provisional_planning_estimate(self):
        from stoptime.predeparture import historical_predeparture
        from tests import test_morning_predeparture as morning
        for count in (1,2):
            rows={dt.date(2026,9,28)+dt.timedelta(days=n):8*60+10+n for n in range(count)}
            sample=dict(morning.SAMPLE)
            result=historical_predeparture(sample,morning.morning_history(rows),now=morning.NOW)
            self.assertEqual(result.status,'point_forecast')
            self.assertEqual(result.comparable_journeys,count)
            self.assertEqual(result.evidence_status,'conditional')
            self.assertIsNone(result.confidence_percent)
            self.assertEqual(result.provenance.estimate['uncertaintyState'],'sparse_historical_days')

    def test_old_position_does_not_jump_to_clock_prior_at_120_seconds(self):
        prior,sample=fixtures.RouteEtaCoreTests()._morning_history_fixture()
        source=dt.datetime.fromisoformat(sample['gpsLastUpdate']);arrivals=[]
        for age in (119,121,181,301):
            now=source+dt.timedelta(seconds=age)
            sample.update(observedAt=now.isoformat(),gpsAgeSeconds=age,telemetryState='fresh' if age<=180 else 'stale')
            match=match_current_route(sample,prior.learning.journeys,local_timezone=UTC)
            self.assertTrue(match.usable)
            result=self.evaluate(sample,match,now)
            self.assertEqual(result.method,'route_history_current')
            self.assertEqual(result.fix_at,source)
            self.assertEqual(result.evidence_at,source)
            arrivals.append(result.arrival_at)
            if age>180:self.assertEqual(result.evidence_status,'limited')
        self.assertEqual(len(set(arrivals)),1)

    def test_pause_elapsed_and_restart_keep_original_trip_clocks_only(self):
        issued=dt.datetime(2026,9,15,21,tzinfo=UTC)
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'journal.sqlite';journal=Journal(path)
            point=journal_fixtures.outlook(method='route_history_current',opportunity='original',
                low=issued+dt.timedelta(minutes=8),high=issued+dt.timedelta(minutes=12),
                provenance={'identity':{'state':'matched'},'target':{'identityHash':'a'*64},'gps':{'state':'fresh','fixAt':issued.isoformat()}})
            receipt=journal.record_outlook(point,journal_fixtures.decision('original'))
            journal.record_telemetry({'observedAt':(issued+dt.timedelta(minutes=4)).isoformat(),
                'receivedAt':(issued+dt.timedelta(minutes=4)).isoformat(),'serviceDate':'2026-09-15','direction':'fromSchool',
                'journeyId':'journey-1','targetEvent':'geofence','telemetryState':'stale','identityEvidenceState':'matched'})
            journal.record_event('collection_ended',occurred_at=issued+dt.timedelta(minutes=5),journey_id='journey-1',service_date='2026-09-15',direction='fromSchool')
            soft=journal_fixtures.outlook(kind='insufficient_evidence',method='none',estimate=None,issued=(issued+dt.timedelta(minutes=6)).isoformat(),opportunity='paused')
            journal.record_outlook(soft,journal_fixtures.decision('paused'))
            original=journal.outlook_by_id(receipt['id'],now=issued);journal.close()
            journal=Journal(path,read_only=True)
            for minute in (6,30):
                retained=journal.last_useful_eta('journey-1','2026-09-15','fromSchool',now=issued+dt.timedelta(minutes=minute),target_identity_hash='a'*64)
                self.assertIsNotNone(retained)
                for key in ('issuedAt','predictedArrivalAt','predictedArrivalLowAt','predictedArrivalHighAt'):
                    self.assertEqual(retained[key],original[key])
                self.assertTrue(retained['evidenceReused'])
                self.assertEqual(retained['evidenceStatus'],'limited')
            self.assertIsNone(journal.last_useful_eta('journey-1','2026-09-15','fromSchool',now=issued+dt.timedelta(days=1)))
            self.assertIsNone(journal.last_useful_eta('journey-1','2026-09-15','fromSchool',now=issued+dt.timedelta(minutes=6),target_identity_hash='b'*64))
            journal.close();journal=Journal(path)
            journal.record_telemetry({'observedAt':(issued+dt.timedelta(minutes=31)).isoformat(),'receivedAt':(issued+dt.timedelta(minutes=31)).isoformat(),
                'serviceDate':'2026-09-15','direction':'fromSchool','journeyId':'journey-1','targetEvent':'geofence',
                'telemetryState':'stale','identityEvidenceState':'matched','targetChanged':True})
            self.assertIsNone(journal.last_useful_eta('journey-1','2026-09-15','fromSchool',now=issued+dt.timedelta(minutes=32)))
            journal.close()

if __name__=='__main__':unittest.main()
