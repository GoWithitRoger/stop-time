import household_support  # noqa: F401
import csv
import datetime as dt
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import stoptime.tracker as tracker
from stoptime.anchor_events import AnchorEventStore, KINDS
from stoptime.journal import Journal
from stoptime.launch_agents import collector_plist
from stoptime.morning_status import MorningStatusStore, school_anchor
from stoptime.parent import iso, snapshot
from stoptime.run_state import CollectorRunState, read_run_state

UTC = dt.timezone.utc
BASE = dt.datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
DAY = '2026-10-01'
SCOPE = dict(service_date=DAY, journey_id='synthetic-journey', assignment_hash='synthetic-assignment')


def sample(seconds, latitude=0, longitude=1, **changes):
    stamp = BASE + dt.timedelta(seconds=seconds)
    result = dict(observedAt=iso(stamp), gpsLastUpdate=iso(stamp),
                  busLatitude=latitude, busLongitude=longitude,
                  originLatitude=0, originLongitude=1, originStopTime='07:30',
                  targetLatitude=0, targetLongitude=0, targetStopTime='07:00',
                  telemetryState='fresh', identityEvidenceState='matched')
    result.update(changes)
    return result


class MorningStatusTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.path = self.root / 'observations.sqlite3'
        self.journal = Journal(self.path)
        self.store = MorningStatusStore(self.path, initialize=True)
        self.deadline = BASE + dt.timedelta(hours=2)
        self.store.begin(sample(0), **SCOPE, deadline=self.deadline)

    def tearDown(self):
        self.store.close()
        self.journal.close()
        self.temporary.cleanup()

    def observe(self, seconds, pickup_at=BASE, departure_at=BASE + dt.timedelta(minutes=1), **changes):
        return self.store.record_sample(sample(seconds, **changes), **SCOPE,
                                        pickup_at=pickup_at, departure_at=departure_at,
                                        now=BASE + dt.timedelta(seconds=seconds))

    def outcome(self, event, seconds, **changes):
        return self.journal.record_outcome(BASE + dt.timedelta(seconds=seconds),
            service_date=DAY, direction='toSchool', journey_id=SCOPE['journey_id'],
            target_event=event, source='gps', identity_evidence_state='matched', **changes)

    def test_ordered_school_arrival_after_five_minutes_keeps_first_observed_clock(self):
        self.assertIsNone(self.observe(480))
        self.assertEqual(self.observe(510), iso(BASE + dt.timedelta(seconds=480)))
        self.assertEqual(self.observe(540), iso(BASE + dt.timedelta(seconds=480)))

    def test_school_before_pickup_and_before_departure_is_ignored(self):
        for seconds in (0, 30):
            self.assertIsNone(self.observe(seconds, pickup_at=None, departure_at=None))
        self.assertIsNone(self.observe(45))
        self.assertIsNone(self.observe(90))
        self.assertEqual(self.observe(120), iso(BASE + dt.timedelta(seconds=90)))

    def test_duplicate_and_reversed_fixes_cannot_confirm_school(self):
        self.assertIsNone(self.observe(480))
        self.assertIsNone(self.observe(480))
        self.assertIsNone(self.observe(470))
        self.assertEqual(self.observe(510), iso(BASE + dt.timedelta(seconds=480)))

    def test_skipped_or_incomplete_fix_preserves_visit_but_hard_scope_changes_reset(self):
        for change in ({'telemetryState': 'stale'}, {'identityEvidenceState': 'missing'}):
            with self.subTest(change=change):
                scope = {**SCOPE, 'journey_id': 'soft-' + str(change)}
                self.store.begin(sample(0), **scope, deadline=self.deadline)
                self.store.record_sample(sample(480), **scope, pickup_at=BASE,
                    departure_at=BASE + dt.timedelta(minutes=1), now=BASE + dt.timedelta(seconds=480))
                self.store.record_sample(sample(510, **change), **scope, pickup_at=BASE,
                    departure_at=BASE + dt.timedelta(minutes=1), now=BASE + dt.timedelta(seconds=510))
                self.assertEqual(self.store.record_sample(sample(540), **scope, pickup_at=BASE,
                    departure_at=BASE + dt.timedelta(minutes=1), now=BASE + dt.timedelta(seconds=540)),
                    iso(BASE + dt.timedelta(seconds=480)))
        for change in ({'identityEvidenceState': 'mismatch'}, {'identityEvidenceState': 'mismatched'},
                       {'assignmentChanged': True}, {'quarantined': True}, {'gpsLastUpdate': iso(BASE)}):
            with self.subTest(change=change):
                self.store.begin(sample(0), **{**SCOPE, 'journey_id': 'case-' + str(change)}, deadline=self.deadline)
                scope = {**SCOPE, 'journey_id': 'case-' + str(change)}
                self.store.record_sample(sample(480), **scope, pickup_at=BASE,
                    departure_at=BASE + dt.timedelta(minutes=1), now=BASE + dt.timedelta(seconds=480))
                self.store.record_sample(sample(510, **change), **scope, pickup_at=BASE,
                    departure_at=BASE + dt.timedelta(minutes=1), now=BASE + dt.timedelta(seconds=510))
                self.assertIsNone(self.store.record_sample(sample(540), **scope, pickup_at=BASE,
                    departure_at=BASE + dt.timedelta(minutes=1), now=BASE + dt.timedelta(seconds=540)))
                self.assertEqual(self.store.record_sample(sample(570), **scope, pickup_at=BASE,
                    departure_at=BASE + dt.timedelta(minutes=1), now=BASE + dt.timedelta(seconds=570)),
                    iso(BASE + dt.timedelta(seconds=540)))
    def test_campus_envelope_requires_three_fixes_and_retains_first_clock(self):
        from stoptime.morning_status import observe_school_campus
        from stoptime.morning_status import school_anchor
        state = {"campusVisit": None}
        anchor = school_anchor(sample(0))
        # 0.001 degrees is inside the .10mi campus envelope and outside the
        # tight .06mi school anchor, so only witnessed campus dwell can confirm.
        first = sample(480, latitude=0.001)
        self.assertIsNone(observe_school_campus(state, anchor, first, BASE + dt.timedelta(seconds=480)))
        second = sample(540, latitude=0.001)
        self.assertIsNone(observe_school_campus(state, anchor, second, BASE + dt.timedelta(seconds=540)))
        third = sample(600, latitude=0.001)
        self.assertEqual(observe_school_campus(state, anchor, third, BASE + dt.timedelta(seconds=600)),
                         BASE + dt.timedelta(seconds=480))



    def test_restart_preserves_status_and_never_extends_deadline(self):
        self.observe(480)
        self.store.close()
        self.store = MorningStatusStore(self.path)
        self.assertEqual(self.store.begin(sample(0), **SCOPE, deadline=self.deadline + dt.timedelta(hours=1)), self.deadline)
        self.assertEqual(self.observe(510), iso(BASE + dt.timedelta(seconds=480)))
        self.assertEqual(self.store.begin(sample(0), **SCOPE, deadline=self.deadline - dt.timedelta(minutes=1)),
                         self.deadline - dt.timedelta(minutes=1))

    def test_scope_and_service_day_changes_reset_school_cursor(self):
        self.observe(480)
        self.observe(510)
        for scope in ({**SCOPE, 'assignment_hash': 'replacement'},
                      {**SCOPE, 'service_date': '2026-10-02'}, {**SCOPE, 'journey_id': 'replacement'}):
            with self.subTest(scope=scope):
                self.store.begin(sample(0), **scope, deadline=self.deadline)
                self.assertIsNone(self.store.school_arrival(**scope, pickup_at=BASE,
                    departure_at=BASE + dt.timedelta(minutes=1), now=BASE + dt.timedelta(hours=1)))

    def test_fixed_deadline_rejects_school_confirmation_even_with_fresh_fix(self):
        self.store.begin(sample(0), **SCOPE, deadline=BASE + dt.timedelta(seconds=500))
        self.assertIsNone(self.observe(480))
        self.assertIsNone(self.observe(510))

    def test_school_anchor_requires_authenticated_separate_dropoff(self):
        self.assertIsNone(school_anchor(sample(0, originLatitude=None)))
        self.assertIsNone(school_anchor(sample(0, originLongitude=0)))
        self.assertIsNotNone(school_anchor(sample(0)))

    def test_separate_cursor_never_changes_alert_anchor_or_emits_new_push_kind(self):
        alerts = AnchorEventStore(self.path)
        alerts.record_sample(sample(0), direction='toSchool', service_date=DAY,
                             journey_id=SCOPE['journey_id'], assignment_hash=SCOPE['assignment_hash'])
        before = dict(alerts.db.execute("SELECT * FROM anchor_states WHERE direction='toSchool'").fetchone())
        self.observe(480)
        self.observe(510)
        self.assertEqual(dict(alerts.db.execute("SELECT * FROM anchor_states WHERE direction='toSchool'").fetchone()), before)
        self.assertEqual(alerts.pending_events(BASE + dt.timedelta(seconds=510)), [])
        self.assertEqual(len(KINDS), 3)
        self.assertEqual(self.journal.outcomes(), [])
        alerts.close()

    def test_public_projection_order_original_clocks_privacy_and_noon_switch(self):
        self.outcome('geofence', 0)
        run = dict(direction='toSchool', serviceDate=DAY, assignmentTargetHash=SCOPE['assignment_hash'],
                   journeyId=SCOPE['journey_id'], arrivalConfirmed=True, phase='tracking',
                   updatedAt=iso(BASE), lastSuccessfulApiAt=iso(BASE))
        with patch('stoptime.parent.read_run_state', return_value=run):
            first = snapshot(self.root, BASE + dt.timedelta(minutes=2))
            self.assertEqual(first['selectedDirection'], 'toSchool')
            trip = first['trips']['toSchool']
            self.assertEqual(trip['morningStatus'], {'state': 'pickup_arrived', 'updatedAt': iso(BASE)})
            self.outcome('departure', 60)
            departed = snapshot(self.root, BASE + dt.timedelta(minutes=2))['trips']['toSchool']
            self.assertEqual(departed['morningStatus'], {'state': 'pickup_departed', 'updatedAt': iso(BASE + dt.timedelta(minutes=1))})
            self.observe(480)
            self.observe(510)
            complete = snapshot(self.root, BASE + dt.timedelta(hours=4))
            self.assertEqual(complete['trips']['toSchool']['morningStatus'],
                             {'state': 'school_arrived', 'updatedAt': iso(BASE + dt.timedelta(minutes=8))})
            self.assertEqual(complete['trips']['toSchool']['updatedAt'], iso(BASE))
            self.assertEqual(snapshot(self.root, BASE.replace(hour=17))['selectedDirection'], 'fromSchool')
            self.assertNotIn('morningStatus', complete['trips']['fromSchool'])
            self.assertNotIn('synthetic-', json.dumps(complete))
            self.assertIsNone(complete['trips']['toSchool']['arrival'])

    def test_departure_outcome_reader_applies_corrections_adjudication_and_both_mismatch_spellings(self):
        first = self.outcome('departure', 60)
        corrected = self.outcome('departure', 90, correction_of=first)
        self.assertEqual(self.journal.confirmed_transition_outcome(SCOPE['journey_id'], DAY, 'toSchool', 'departure')['id'], corrected)
        self.journal._adjudications.append(status='invalid', reason='user_confirmed_identity_anomaly', journey_id=SCOPE['journey_id'])
        self.assertIsNone(self.journal.confirmed_transition_outcome(SCOPE['journey_id'], DAY, 'toSchool', 'departure'))
        for state in ('mismatch', 'mismatched'):
            for event in ('geofence', 'departure'):
                self.journal.record_outcome(BASE, service_date=DAY, direction='toSchool', journey_id=state + event,
                                            target_event=event, identity_evidence_state=state)
                self.assertIsNone(self.journal.confirmed_transition_outcome(state + event, DAY, 'toSchool', event))

    def test_legacy_departure_needs_exact_matched_fix_corroboration(self):
        event = self.journal.record_outcome(BASE + dt.timedelta(seconds=60), service_date=DAY,
            direction='toSchool', journey_id=SCOPE['journey_id'], target_event='departure', source='gps')
        self.assertIsNone(self.journal.confirmed_transition_outcome(SCOPE['journey_id'], DAY, 'toSchool', 'departure'))
        observed = sample(60)
        observed.update(collectionPhase='post_arrival_tail', arrivalConfirmed=True)
        self.journal.record_telemetry(tracker.canonical_telemetry(observed, direction='toSchool',
            journey_id=SCOPE['journey_id'], service_date=DAY, received_at=BASE + dt.timedelta(seconds=60)))
        self.assertEqual(self.journal.confirmed_transition_outcome(SCOPE['journey_id'], DAY, 'toSchool', 'departure')['id'], event)

    def test_school_event_time_adjudication_suppresses_only_school_status(self):
        self.outcome('geofence', 0)
        self.outcome('departure', 60)
        self.observe(480)
        self.observe(510)
        self.journal._adjudications.append(status='invalid', reason='user_confirmed_identity_anomaly',
            service_date=DAY, direction='toSchool', started_at=iso(BASE + dt.timedelta(seconds=470)),
            ended_at=iso(BASE + dt.timedelta(seconds=490)))
        self.assertIsNone(self.store.school_arrival(**SCOPE, pickup_at=BASE,
            departure_at=BASE + dt.timedelta(minutes=1), now=BASE + dt.timedelta(hours=1)))
        run = dict(direction='toSchool', serviceDate=DAY, assignmentTargetHash=SCOPE['assignment_hash'],
                   journeyId=SCOPE['journey_id'], arrivalConfirmed=True)
        with patch('stoptime.parent.read_run_state', return_value=run):
            self.assertEqual(snapshot(self.root, BASE + dt.timedelta(hours=1))['trips']['toSchool']['morningStatus']['state'], 'pickup_departed')

    def test_reversed_corrected_departure_does_not_promote_later_status(self):
        self.outcome('geofence', 120)
        self.outcome('departure', 60)
        run = dict(direction='toSchool', serviceDate=DAY, assignmentTargetHash=SCOPE['assignment_hash'],
                   journeyId=SCOPE['journey_id'], arrivalConfirmed=True)
        with patch('stoptime.parent.read_run_state', return_value=run):
            self.assertEqual(snapshot(self.root, BASE + dt.timedelta(hours=1))['trips']['toSchool']['morningStatus']['state'], 'pickup_arrived')


class MorningCollectorTests(unittest.TestCase):
    def test_launch_configuration_is_bounded_and_morning_only(self):
        for name, schedule in [('morning', (6, 20)), ('afternoon', (15, 15))]:
            args = collector_plist(name=name, schedule=schedule, project_dir=Path('/synthetic/project'),
                                   data_dir=Path('/synthetic/data'), email='synthetic@example.test', student='Synthetic')['ProgramArguments']
            self.assertEqual('--observe-through-school' in args, name == 'morning')
            self.assertEqual(args[args.index('--max-minutes') + 1], '160' if name == 'morning' else '120')
            self.assertNotIn('--notify', args)
            if name == 'morning':
                self.assertIn('--journal', args)

    def test_opt_in_arrival_restart_keeps_journey_and_original_start(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            first = CollectorRunState(path, now=lambda: iso(BASE), observe_through_school=True)
            journey = first.start(service_date=DAY, direction='toSchool', assignment_target_hash='synthetic')
            first.record_arrival_confirmation()
            first.finish('interrupted')
            resumed = CollectorRunState(path, now=lambda: iso(BASE + dt.timedelta(minutes=8)), observe_through_school=True)
            self.assertEqual(resumed.start(service_date=DAY, direction='toSchool', assignment_target_hash='synthetic'), journey)
            self.assertEqual(read_run_state(path)['startedAt'], iso(BASE))
            ordinary = CollectorRunState(path, now=lambda: iso(BASE + dt.timedelta(minutes=9)))
            self.assertNotEqual(ordinary.start(service_date=DAY, direction='toSchool', assignment_target_hash='synthetic'), journey)

    def test_assignment_change_mints_new_journey_and_clears_arrival_latch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            state = CollectorRunState(path, now=lambda: iso(BASE), observe_through_school=True)
            first = state.start(service_date=DAY, direction='toSchool', assignment_target_hash='old')
            state.record_arrival_confirmation()
            changed = state.bind_identity(service_date=DAY, direction='toSchool', assignment_target_hash='new')
            self.assertNotEqual(changed, first)
            self.assertFalse(read_run_state(path)['arrivalConfirmed'])

    def test_missing_response_breaks_departure_continuity(self):
        detector = tracker.GeofenceDepartureDetector()
        outside = dict(straightLineMiles=1, telemetryState='fresh', identityEvidenceState='matched')
        self.assertFalse(detector.update({**outside, **sample(0)}))
        self.assertFalse(detector.update({**outside, **sample(30, telemetryState='no_current_fix')}))
        self.assertFalse(detector.update({**outside, **sample(60)}))
        self.assertTrue(detector.update({**outside, **sample(90)}))

    def test_departure_requires_fresh_matched_distinct_ordered_fixes(self):
        for state in ('mismatch', 'mismatched', 'missing'):
            detector = tracker.GeofenceDepartureDetector()
            base = dict(straightLineMiles=1, telemetryState='fresh', identityEvidenceState='matched')
            self.assertFalse(detector.update({**base, **sample(0)}))
            self.assertFalse(detector.update({**base, **sample(30, identityEvidenceState=state)}))
            self.assertFalse(detector.update({**base, **sample(60)}))
            self.assertFalse(detector.update({**base, **sample(60)}))
            self.assertFalse(detector.update({**base, **sample(45)}))
            self.assertTrue(detector.update({**base, **sample(90)}))

    def test_collector_observes_school_beyond_five_minute_tail_without_eta_history_contamination(self):
        current = [BASE]
        real_datetime = dt.datetime
        class ClockDateTime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(current[0].timestamp(), tz)
        trip = dict(direction='to_school', route_label='SYNTHETIC', run_label='SYNTHETIC',
                    bus={'bus_id': 'synthetic-bus'},
                    family_stop={'latitude': 0, 'longitude': 0, 'scheduled_time': '07:00'},
                    school_stop={'latitude': 0, 'longitude': 1, 'scheduled_time': '07:30'})
        client = MagicMock()
        fixes = iter([(0, 0), (30, 0), (60, .01), (90, .01), (480, 1), (510, 1)])
        def get_live(*_):
            seconds, longitude = next(fixes)
            current[0] = BASE + dt.timedelta(seconds=seconds)
            return dict(latitude=0, longitude=longitude, bus_id='synthetic-bus', reported_at=iso(current[0]))
        client.get_live_bus.side_effect = get_live
        student = {'name': 'Synthetic'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            arguments = ['--email', 'synthetic@example.test', '--student', 'Synthetic', '--trip', 'to_school',
                         '--watch', '--until-arrival', '--observe-through-school', '--post-arrival-minutes', '5',
                         '--max-minutes', '120', '--interval', '30', '--journal', str(root / 'observations.sqlite3'),
                         '--state-file', str(root / 'state.json'), '--log', str(root / 'history.csv'),
                         '--post-arrival-log', str(root / 'tail.csv'), '--json']
            with patch.object(tracker.dt, 'datetime', ClockDateTime), \
                 patch.object(tracker, 'keychain_get_password', return_value='synthetic-password'), \
                 patch.object(tracker, 'account_context', return_value=(client, student, [trip])), \
                 patch.object(tracker.time, 'monotonic', side_effect=lambda: (current[0] - BASE).total_seconds()), \
                 patch.object(tracker.time, 'sleep'), redirect_stdout(io.StringIO()):
                self.assertEqual(tracker.main(arguments), 0)
                restarted = list(arguments)
                restarted[restarted.index('--max-minutes') + 1] = '180'
                self.assertEqual(tracker.main(restarted), 0)
            self.assertEqual(client.get_live_bus.call_count, 6)
            run = read_run_state(root / 'state.json')
            self.assertTrue(run['arrivalConfirmed'])
            self.assertEqual(run['exitReason'], 'arrival_confirmed')
            with (root / 'history.csv').open() as handle:
                main_rows = list(csv.DictReader(handle))
            with (root / 'tail.csv').open() as handle:
                tail_rows = list(csv.DictReader(handle))
            self.assertEqual(len(main_rows), 2)
            self.assertEqual(len(tail_rows), 4)
            self.assertTrue(all(row['collectionPhase'] == 'post_arrival_tail' for row in tail_rows))
            journal = Journal(root / 'observations.sqlite3', read_only=True)
            telemetry = list(journal._db.execute("SELECT * FROM forecasts WHERE record_kind='telemetry' ORDER BY rowid"))
            self.assertEqual(len(telemetry), 6)
            self.assertTrue(all(row['collection_phase'] == 'post_arrival_tail' and row['arrival_confirmed'] == 1 for row in telemetry[2:]))
            self.assertEqual({row['target_event'] for row in journal.outcomes()}, {'geofence', 'departure'})
            journey = run['journeyId']
            for row in journal._db.execute("SELECT * FROM forecasts WHERE record_kind='forecast' AND issued_at>?", (iso(BASE + dt.timedelta(seconds=30)),)):
                self.assertEqual(row['outlook_kind'], 'observed_arrival')
                self.assertIsNone(row['predicted_arrival_at'])
            journal.close()
            status = MorningStatusStore(root / 'observations.sqlite3', read_only=True)
            self.assertEqual(status.observation_deadline(service_date=DAY, journey_id=journey,
                assignment_hash=run['assignmentTargetHash']), BASE + dt.timedelta(hours=2))
            self.assertEqual(status.school_arrival(service_date=DAY, journey_id=journey,
                assignment_hash=run['assignmentTargetHash'], pickup_at=BASE + dt.timedelta(seconds=30),
                departure_at=BASE + dt.timedelta(seconds=90), now=BASE + dt.timedelta(minutes=20)), BASE + dt.timedelta(minutes=8))
            status.close()

    def test_unclean_calendar_tail_resume_keeps_partial_school_cursor(self):
        current = [BASE + dt.timedelta(seconds=510)]
        real_datetime = dt.datetime
        class ClockDateTime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(current[0].timestamp(), tz)
        trip = dict(direction='to_school', route_label='SYNTHETIC', run_label='SYNTHETIC',
                    bus={'bus_id': 'synthetic-bus'},
                    family_stop={'latitude': 0, 'longitude': 0, 'scheduled_time': '07:00'},
                    school_stop={'latitude': 0, 'longitude': 1, 'scheduled_time': '07:30'})
        client = MagicMock()
        client.get_live_bus.return_value = dict(latitude=0, longitude=1, bus_id='synthetic-bus',
                                               reported_at=iso(current[0]))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path, journal_path = root / 'state.json', root / 'observations.sqlite3'
            assignment = tracker.assignment_target_hash(trip)
            started = BASE - dt.timedelta(minutes=40)
            state = CollectorRunState(state_path, now=lambda: iso(started), observe_through_school=True)
            journey = state.start(service_date=DAY, direction='toSchool', assignment_target_hash=assignment)
            state.record_api_response(has_live=True, telemetry_state='fresh')
            state.record_arrival_confirmation()
            journal = Journal(journal_path)
            for event, seconds in [('geofence', 30), ('departure', 90)]:
                journal.record_outcome(BASE + dt.timedelta(seconds=seconds), service_date=DAY,
                    direction='toSchool', journey_id=journey, target_event=event,
                    source='gps', identity_evidence_state='matched')
            journal.close()
            store = MorningStatusStore(journal_path, initialize=True)
            scope = dict(service_date=DAY, journey_id=journey, assignment_hash=assignment)
            deadline = started + dt.timedelta(hours=2)
            store.begin(sample(0), **scope, deadline=deadline)
            store.record_sample(sample(480), **scope, pickup_at=BASE + dt.timedelta(seconds=30),
                                departure_at=BASE + dt.timedelta(seconds=90), now=BASE + dt.timedelta(seconds=480))
            store.close()
            calendar = root / 'calendar.json'
            calendar.write_text(json.dumps({'dates': {DAY: {'status': 'normal'}}}))
            calendar.chmod(0o600)
            arguments = ['--email', 'synthetic@example.test', '--student', 'Synthetic', '--trip', 'to_school',
                         '--watch', '--until-arrival', '--observe-through-school', '--max-minutes', '180',
                         '--interval', '30', '--journal', str(journal_path), '--state-file', str(state_path),
                         '--service-calendar', str(calendar), '--json']
            with patch.object(tracker.dt, 'datetime', ClockDateTime), \
                 patch.object(tracker, 'keychain_get_password', return_value='synthetic-password'), \
                 patch.object(tracker, 'account_context', return_value=(client, {'name': 'Synthetic'}, [trip])), \
                 patch.object(tracker.time, 'monotonic', side_effect=lambda: (current[0] - BASE).total_seconds()), \
                 patch.object(tracker.time, 'sleep'), redirect_stdout(io.StringIO()):
                self.assertEqual(tracker.main(arguments), 0)
            self.assertEqual(client.get_live_bus.call_count, 1)
            self.assertEqual(read_run_state(state_path)['journeyId'], journey)
            store = MorningStatusStore(journal_path, read_only=True)
            self.assertEqual(store.observation_deadline(**scope), deadline)
            self.assertEqual(store.school_arrival(**scope, pickup_at=BASE + dt.timedelta(seconds=30),
                departure_at=BASE + dt.timedelta(seconds=90), now=BASE + dt.timedelta(minutes=20)),
                BASE + dt.timedelta(minutes=8))
            store.close()

    def test_inflight_school_fix_after_original_cap_cannot_confirm_or_extend(self):
        current = [BASE]
        real_datetime = dt.datetime
        class ClockDateTime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(current[0].timestamp(), tz)
        trip = dict(direction='to_school', route_label='SYNTHETIC', run_label='SYNTHETIC',
                    bus={'bus_id': 'synthetic-bus'},
                    family_stop={'latitude': 0, 'longitude': 0, 'scheduled_time': '07:00'},
                    school_stop={'latitude': 0, 'longitude': 1, 'scheduled_time': '07:30'})
        client = MagicMock()
        fixes = iter([(0, 0), (30, 0), (60, .01), (90, .01), (240, 1), (330, 1)])
        def get_live(*_):
            seconds, longitude = next(fixes)
            current[0] = BASE + dt.timedelta(seconds=seconds)
            return dict(latitude=0, longitude=longitude, bus_id='synthetic-bus', reported_at=iso(current[0]))
        client.get_live_bus.side_effect = get_live
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            arguments = ['--email', 'synthetic@example.test', '--student', 'Synthetic', '--trip', 'to_school',
                         '--watch', '--until-arrival', '--observe-through-school', '--max-minutes', '5',
                         '--interval', '30', '--journal', str(root / 'observations.sqlite3'),
                         '--state-file', str(root / 'state.json'), '--json']
            with patch.object(tracker.dt, 'datetime', ClockDateTime), \
                 patch.object(tracker, 'keychain_get_password', return_value='synthetic-password'), \
                 patch.object(tracker, 'account_context', return_value=(client, {'name': 'Synthetic'}, [trip])), \
                 patch.object(tracker.time, 'monotonic', side_effect=lambda: (current[0] - BASE).total_seconds()), \
                 patch.object(tracker.time, 'sleep'), redirect_stdout(io.StringIO()):
                self.assertEqual(tracker.main(arguments), 0)
            self.assertEqual(client.get_live_bus.call_count, 6)
            run = read_run_state(root / 'state.json')
            scope = dict(service_date=DAY, journey_id=run['journeyId'], assignment_hash=run['assignmentTargetHash'])
            store = MorningStatusStore(root / 'observations.sqlite3', read_only=True)
            self.assertEqual(store.observation_deadline(**scope), BASE + dt.timedelta(minutes=5))
            self.assertIsNone(store.school_arrival(**scope, pickup_at=BASE + dt.timedelta(seconds=30),
                departure_at=BASE + dt.timedelta(seconds=90), now=BASE + dt.timedelta(minutes=20)))
            store.close()

    def test_observe_option_requires_morning_bounded_journal_watch(self):
        for arguments in (['--observe-through-school'],
                          ['--observe-through-school', '--watch', '--until-arrival', '--max-minutes', '120'],
                          ['--observe-through-school', '--watch', '--until-arrival', '--max-minutes', '120', '--journal', '/tmp/synthetic-validation/observations.sqlite3', '--trip', 'from_school']):
            with self.subTest(arguments=arguments), self.assertRaises(tracker.StopTimeError):
                with patch.object(tracker, '_close_open_collection_events'):
                    tracker.main(arguments)


if __name__ == '__main__':
    unittest.main()
