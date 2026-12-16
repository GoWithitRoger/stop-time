import household_support  # noqa: F401
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from stoptime.anchor_events import AnchorEventStore
from stoptime.parent import snapshot

UTC=dt.timezone.utc
NOW=dt.datetime(2026,10,1,21,0,tzinfo=UTC)
DAY='2026-10-01'
def stamp(seconds): return (NOW+dt.timedelta(seconds=seconds)).isoformat().replace('+00:00','Z')
def sample(seconds,lat=40.,**extra):
    return {'gpsLastUpdate':stamp(seconds),'observedAt':stamp(seconds),'busLatitude':lat,'busLongitude':-90.,
      'originLatitude':40.,'originLongitude':-90.,'targetLatitude':40.1,'targetLongitude':-90.,
      'telemetryState':'fresh','identityEvidenceState':'matched',**extra}
class AfternoonStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.store=AnchorEventStore(self.root/'observations.sqlite3',initialize=True)
    def tearDown(self):self.store.close();self.temp.cleanup()
    def record(self,seconds,lat=40.,**extra):
        return self.store.record_sample(sample(seconds,lat,**extra),direction='fromSchool',service_date=DAY,
          journey_id='journey',assignment_hash='assignment',now=NOW+dt.timedelta(seconds=seconds))
    def status(self,seconds,**extra):
        return self.store.afternoon_status(service_date=DAY,journey_id='journey',assignment_hash='assignment',
          now=NOW+dt.timedelta(seconds=seconds),**extra)
    def test_away_at_school_departure_approach(self):
        self.record(0,39.99);self.assertEqual(self.status(0)['state'],'not_at_school')
        self.record(30);self.assertEqual(self.status(30)['state'],'at_school')
        self.record(150,40.003);self.record(180,40.004)
        self.assertEqual(self.status(180),{'state':'departed_school','updatedAt':stamp(150)})
        self.record(210,40.092);self.record(240,40.094)
        self.assertEqual(self.status(240),{'state':'approaching_dropoff','updatedAt':stamp(240)})
        self.assertNotIn('40.',json.dumps(self.status(240)))
        self.assertEqual(len(self.store.pending_events(NOW+dt.timedelta(seconds=240))),1)
    def test_stale_invalid_and_duplicate_fixes_do_not_move_observation_clock(self):
        self.record(0);before=self.status(0)
        self.record(30,40.02,telemetryState='stale');self.assertEqual(self.status(30),before)
        self.record(60,40.02,identityEvidenceState='mismatch');self.assertEqual(self.status(60),before)
        self.record(90,40.02,gpsLastUpdate=stamp(0));self.assertEqual(self.status(90),before)
        self.assertEqual(self.status(600),before)
    def test_departure_clock_survives_telemetry_gap(self):
        self.record(0);self.record(30,40.);self.record(60,40.)
        self.record(90,40.004,telemetryState='missing');self.record(150,40.05);self.record(180,40.05)
        self.assertEqual(self.status(180),{'state':'departed_school','updatedAt':stamp(150)})
    def test_proximity_without_observed_school_departure_is_not_approaching(self):
        self.record(0,40.094);self.record(30,40.095)
        self.assertEqual(self.status(30)['state'],'not_at_school')
    def test_status_scope_day_and_journey_exact(self):
        self.record(0)
        for key,value in [('service_date','2026-10-02'),('journey_id','other'),('assignment_hash','other')]:
            kwargs=dict(service_date=DAY,journey_id='journey',assignment_hash='assignment',now=NOW)
            kwargs[key]=value;self.assertIsNone(self.store.afternoon_status(**kwargs))
    def test_moving_away_from_target_removes_approaching_label(self):
        self.record(0);self.record(30,40.);self.record(60,40.)
        self.record(150,40.094);self.record(180,40.095);self.record(210,40.094)
        self.assertEqual(self.status(210)['state'],'departed_school')
    def test_restart_preserves_status_and_original_clock(self):
        self.record(0);self.store.close();self.store=AnchorEventStore(self.root/'observations.sqlite3')
        self.assertEqual(self.status(600),{'state':'at_school','updatedAt':stamp(0)})
    def test_parent_projects_literal_status_and_arrival_remains_authoritative(self):
        from stoptime.journal import Journal
        from unittest.mock import patch
        journal=Journal(self.root/'observations.sqlite3')
        self.record(0)
        run=dict(direction='fromSchool',serviceDate=DAY,journeyId='journey',assignmentTargetHash='assignment',
          arrivalConfirmed=False,phase='tracking',updatedAt=stamp(0),lastSuccessfulApiAt=stamp(0))
        with patch('stoptime.parent.read_run_state',return_value=run):
            output=snapshot(self.root,NOW)
            self.assertEqual(output['trips']['fromSchool']['afternoonStatus'],{'state':'at_school','updatedAt':stamp(0)})
            self.assertNotIn('afternoonStatus',output['trips']['toSchool'])
            self.assertNotIn('40.',json.dumps(output))
            journal.record_outcome(NOW,service_date=DAY,direction='fromSchool',journey_id='journey',target_event='geofence',source='gps',identity_evidence_state='matched')
            run['arrivalConfirmed']=True
            final=snapshot(self.root,NOW)['trips']['fromSchool']
            self.assertEqual(final['state'],'arrived');self.assertNotIn('afternoonStatus',final)
        journal.close()
    def test_adjudicated_journey_status_is_not_published(self):
        from stoptime.adjudication import JourneyAdjudicationLedger
        self.record(0)
        JourneyAdjudicationLedger(self.root/'adjudications.jsonl').append(status='invalid',reason='user_confirmed_identity_anomaly',journey_id='journey')
        self.assertIsNone(self.status(0))
    def test_departure_after_dropoff_is_projected_without_any_onward_route(self):
        from stoptime.journal import Journal
        from unittest.mock import patch
        journal=Journal(self.root/'observations.sqlite3')
        for event,seconds in [('geofence',0),('departure',60)]:
            journal.record_outcome(NOW+dt.timedelta(seconds=seconds),service_date=DAY,direction='fromSchool',journey_id='journey',target_event=event,source='gps',identity_evidence_state='matched')
        run=dict(direction='fromSchool',serviceDate=DAY,journeyId='journey',assignmentTargetHash='assignment',arrivalConfirmed=True,phase='completed',updatedAt=stamp(120))
        with patch('stoptime.parent.read_run_state',return_value=run):
            value=snapshot(self.root,NOW+dt.timedelta(seconds=120))['trips']['fromSchool']
        self.assertEqual(value['state'],'arrived');self.assertEqual(value['updatedAt'],stamp(0))
        self.assertEqual(value['afternoonStatus'],{'state':'dropoff_departed','updatedAt':stamp(60)})
        self.assertIsNone(value['arrival']);journal.close()

    def school_departed(self, seconds=600, **changes):
        arguments=dict(service_date=DAY,journey_id='journey',assignment_hash='assignment',
                       now=NOW+dt.timedelta(seconds=seconds))
        arguments.update(changes)
        return self.store.school_departed_at(**arguments)

    def test_school_departure_uses_confirmed_event_not_assumed_or_cursor_clock(self):
        self.record(0)
        self.record(30,40.)
        self.assertIsNone(self.school_departed(30))
        row=self.store.db.execute("SELECT state_json FROM anchor_states").fetchone()
        state=json.loads(row[0]);state['afternoonDepartedAt']=stamp(20)
        state['assumedDepartureAt']=stamp(20)
        self.store.db.execute("UPDATE anchor_states SET state_json=?",(json.dumps(state),))
        self.assertIsNone(self.school_departed(30))
        self.record(150,40.004);self.record(180,40.004)
        self.assertIsNone(self.school_departed(165))  # Exit was not confirmed yet.
        self.assertEqual(self.school_departed(180),stamp(150))

    def test_school_departure_survives_approach_restart_acknowledgment_and_expiry(self):
        self.record(0);self.record(30,40.);self.record(150,40.004);events=self.record(180,40.004)
        self.store.acknowledge([event['id'] for event in events],NOW+dt.timedelta(seconds=180))
        self.record(210,40.094);self.record(240,40.095)
        self.assertEqual(self.status(240)['state'],'approaching_dropoff')
        self.store.close();self.store=AnchorEventStore(self.root/'observations.sqlite3')
        self.assertEqual(self.school_departed(600),stamp(150))
        self.assertEqual(self.store.pending_events(NOW+dt.timedelta(seconds=600)),[])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM anchor_events").fetchone()[0],1)

    def test_school_departure_scope_and_adjudication_are_exact(self):
        self.record(0);self.record(30,40.);self.record(150,40.004);self.record(180,40.004)
        for key,value in [('service_date','2026-10-02'),('journey_id','other'),('assignment_hash','other')]:
            self.assertIsNone(self.school_departed(**{key:value}))
        from stoptime.adjudication import JourneyAdjudicationLedger
        JourneyAdjudicationLedger(self.root/'adjudications.jsonl').append(
            status='invalid',reason='user_confirmed_identity_anomaly',journey_id='journey')
        self.assertIsNone(self.school_departed())

    def test_completed_trip_retains_school_departure_alongside_stop_events(self):
        from stoptime.journal import Journal
        from unittest.mock import patch
        journal=Journal(self.root/'observations.sqlite3');self.addCleanup(journal.close)
        self.record(0);self.record(30,40.);self.record(150,40.004);self.record(180,40.004)
        self.record(210,40.094);self.record(240,40.095)
        run=dict(direction='fromSchool',serviceDate=DAY,journeyId='journey',assignmentTargetHash='assignment',
                 arrivalConfirmed=False,phase='tracking',updatedAt=stamp(240),lastSuccessfulApiAt=stamp(240))
        with patch('stoptime.parent.read_run_state',return_value=run):
            active=snapshot(self.root,NOW+dt.timedelta(seconds=240))
            self.assertEqual(active['trips']['fromSchool']['schoolDepartedAt'],stamp(150))
            self.assertNotIn('schoolDepartedAt',active['trips']['toSchool'])
            journal.record_outcome(NOW+dt.timedelta(seconds=300),service_date=DAY,direction='fromSchool',
                journey_id='journey',target_event='geofence',source='gps',identity_evidence_state='matched')
            run.update(arrivalConfirmed=True,phase='completed',lastTelemetryState='invalid')
            arrived=snapshot(self.root,NOW+dt.timedelta(seconds=330))['trips']['fromSchool']
            self.assertEqual(arrived['schoolDepartedAt'],stamp(150))
            self.assertEqual(arrived['state'],'arrived');self.assertEqual(arrived['updatedAt'],stamp(300))
            self.assertNotIn('afternoonStatus',arrived);self.assertNotIn('routeProgress',arrived)
            journal.record_outcome(NOW+dt.timedelta(seconds=360),service_date=DAY,direction='fromSchool',
                journey_id='journey',target_event='departure',source='gps',identity_evidence_state='matched')
            completed=snapshot(self.root,NOW+dt.timedelta(seconds=600))['trips']['fromSchool']
            self.assertEqual(completed['schoolDepartedAt'],stamp(150))
            self.assertEqual(completed['updatedAt'],stamp(300))
            self.assertEqual(completed['afternoonStatus'],{'state':'dropoff_departed','updatedAt':stamp(360)})
            for private in ('40.','-90.','assignment','journey'):
                self.assertNotIn(private,json.dumps(completed))
            run['exitReason']='no_service'
            self.assertNotIn('schoolDepartedAt',snapshot(self.root,NOW+dt.timedelta(seconds=600))['trips']['fromSchool'])

    def test_school_departure_after_recorded_stop_arrival_is_not_published(self):
        from stoptime.journal import Journal
        from unittest.mock import patch
        journal=Journal(self.root/'observations.sqlite3');self.addCleanup(journal.close)
        self.record(0);self.record(30,40.);self.record(150,40.004);self.record(180,40.004)
        journal.record_outcome(NOW+dt.timedelta(seconds=20),service_date=DAY,direction='fromSchool',
            journey_id='journey',target_event='geofence',source='gps',identity_evidence_state='matched')
        run=dict(direction='fromSchool',serviceDate=DAY,journeyId='journey',assignmentTargetHash='assignment',
                 arrivalConfirmed=True,phase='completed',updatedAt=stamp(180))
        with patch('stoptime.parent.read_run_state',return_value=run):
            self.assertNotIn('schoolDepartedAt',snapshot(self.root,NOW+dt.timedelta(seconds=180))['trips']['fromSchool'])
