"""Repeated-position matching and retained public clocks, using synthetic data."""
import household_support  # noqa: F401
import datetime as dt
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from stoptime.eta_policy import evaluate_route_eta, outlook_from_evaluation
from stoptime.forecasting import ForecastIssuancePolicy
from stoptime.journal import Journal
from stoptime.parent import snapshot
from stoptime.route_acquisition import RouteTrafficResult
from stoptime.route_learning import RouteLearner
from stoptime.route_matching import match_current_route
from stoptime.route_plan import select_route_plan

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 19, 12, 25, tzinfo=UTC)
TARGET = 'geo:0.0000,0.0300'


def fixture(direction='toschool', moments=None):
    moments = moments or [(0, 0, 33), (1, 0, 32), (2, .003, 31),
                          (15, .01, 18), (23, .02, 10), (25, .01, 8), (33, .03, 0)]
    journeys = {}
    for day in [dt.date(2026, 10, 14), dt.date(2026, 10, 15), dt.date(2026, 10, 16)]:
        key = (day.isoformat(), 'synthetic-route', direction, 'synthetic-run', TARGET)
        base = dt.datetime.combine(day, dt.time(12), tzinfo=UTC)
        journeys[key] = tuple(SimpleNamespace(
            fix_at=base+dt.timedelta(minutes=minute), observed_at=base+dt.timedelta(minutes=minute),
            latitude=0, longitude=lon, remaining_minutes=remaining, route_code=key[1],
            trip_type=key[2], target_identity=TARGET, origin_latitude=0, origin_longitude=0,
        ) for minute, lon, remaining in moments)
    sample = dict(serviceDate='2026-10-19', route_label='synthetic-route', run_label='synthetic-run',
                  tripType=direction, _targetIdentity=TARGET, targetLatitude=0, targetLongitude=.03,
                  originLatitude=0, originLongitude=0, busLatitude=0, busLongitude=.01,
                  gpsLastUpdate=NOW.isoformat(), observedAt=NOW.isoformat(),
                  telemetryState='fresh', identityEvidenceState='matched')
    return sample, journeys


def preceding(sample, longitude=.01):
    return {**sample, 'busLongitude': longitude,
            'gpsLastUpdate': (NOW-dt.timedelta(seconds=30)).isoformat(),
            'observedAt': (NOW-dt.timedelta(seconds=30)).isoformat()}


class RouteMatchAmbiguityTests(unittest.TestCase):
    def test_stationary_previous_does_not_resolve_repeated_position(self):
        sample, journeys = fixture()
        for previous in [None, preceding(sample)]:
            self.assertFalse(match_current_route(sample, journeys, previous_sample=previous).usable)

    def test_unique_ordered_moving_loop_still_matches(self):
        sample, journeys = fixture(moments=[(15, .01, 18), (24, .02, 9), (25, .01, 8), (33, .03, 0)])
        result = match_current_route(sample, journeys, previous_sample=preceding(sample, .02))
        self.assertTrue(result.usable)
        self.assertEqual(result.remaining_seconds, (480.,)*3)

    def test_moving_repeated_loop_remains_ambiguous(self):
        sample, journeys = fixture(moments=[(14, .02, 19), (15, .01, 18), (24, .02, 9), (25, .01, 8), (33, .03, 0)])
        self.assertFalse(match_current_route(sample, journeys, previous_sample=preceding(sample, .02)).usable)

    def test_unambiguous_stationary_and_existing_tolerance_survive(self):
        for moments in [[(25, .01, 8), (33, .03, 0)], [(23, .01, 10), (25, .01, 8), (33, .03, 0)]]:
            sample, journeys = fixture(moments=moments)
            self.assertTrue(match_current_route(sample, journeys, previous_sample=preceding(sample)).usable)

    def test_wait_to_movement_survives(self):
        sample, journeys = fixture(moments=[(15, .01, 18), (25, .01, 8), (26, .014, 7), (33, .03, 0)])
        moved = {**sample, 'busLongitude': .014, 'observedAt': (NOW+dt.timedelta(minutes=1)).isoformat(),
                 'gpsLastUpdate': (NOW+dt.timedelta(minutes=1)).isoformat()}
        result = match_current_route(moved, journeys, previous_sample=sample)
        self.assertTrue(result.usable)
        self.assertEqual(result.remaining_seconds, (420.,)*3)

    def test_policy_journal_and_public_retention_after_ambiguity(self):
        for direction in ['toschool', 'fromschool']:
            with self.subTest(direction=direction), tempfile.TemporaryDirectory() as folder:
                sample, journeys = fixture(direction)
                canonical = 'toSchool' if direction == 'toschool' else 'fromSchool'
                learning = RouteLearner(journeys, UTC)
                policy = ForecastIssuancePolicy()
                path = Path(folder)
                journal = Journal(path/'observations.sqlite3')
                views = []
                decisions = []
                for index, (now, longitude, fix_at, previous) in enumerate([
                    (NOW-dt.timedelta(minutes=2), .02, NOW-dt.timedelta(minutes=2), None),
                    (NOW, .01, NOW, preceding(sample)),
                    (NOW+dt.timedelta(seconds=30), .01, NOW, preceding(sample)),
                ]):
                    live = {**sample, 'observedAt': now.isoformat(), 'gpsLastUpdate': fix_at.isoformat(), 'busLongitude': longitude}
                    match = match_current_route(live, journeys, previous_sample=previous)
                    selected = select_route_plan(live, journey_id='synthetic-live', target_id='synthetic-target',
                                                 learner=learning, current_match=match, service_timezone=UTC)
                    ev = evaluate_route_eta(live, selected, RouteTrafficResult(None, None, False, 'traffic_not_requested', None),
                                            now=now, max_traffic_age_seconds=180, current_match=match, learner=learning)
                    outlook = outlook_from_evaluation(ev, live, journey_id='synthetic-live', direction=canonical,
                        issued_at=now, trigger='scheduled', causes=['scheduled'], opportunity_key=f'synthetic:{int(now.timestamp()//300)}')
                    decision = policy.decide(outlook, ['scheduled'], now)
                    journal.record_outlook(outlook, decision)
                    decisions.append(decision)
                    run = dict(serviceDate=sample['serviceDate'], direction=canonical, journeyId='synthetic-live',
                               assignmentTargetHash='synthetic-assignment', phase='tracking',
                               updatedAt=now.isoformat(), lastSuccessfulApiAt=now.isoformat())
                    filename = 'morning-state.json' if direction == 'toschool' else 'afternoon-state.json'
                    with patch('stoptime.parent.read_run_state', side_effect=lambda p: run if Path(p).name == filename else None):
                        views.append(snapshot(path, now=now)['trips'][canonical])
                self.assertTrue(decisions[-1].evidence_reused)
                self.assertFalse(decisions[-1].should_issue)
                self.assertEqual(decisions[-1].status_reason, 'duplicate_opportunity')
                self.assertEqual(views[0]['basis'], 'movement_history')
                if direction == 'toschool':
                    self.assertEqual(views[1]['basis'], 'past_trips')
                    self.assertEqual(views[1]['state'], 'preliminary')
                    self.assertEqual(views[1]['updatedAt'], views[2]['updatedAt'])
                    self.assertEqual(views[1]['expiresAt'], views[2]['expiresAt'])
                    self.assertEqual(views[1]['arrival'], views[2]['arrival'])
                else:
                    self.assertEqual(views[1]['state'], 'stale')
                    self.assertEqual(views[2]['state'], 'stale')
                    self.assertEqual(views[0]['arrival'], views[2]['arrival'])
                    self.assertEqual(views[0]['updatedAt'], views[2]['updatedAt'])
                    self.assertEqual(views[0]['expiresAt'], views[2]['expiresAt'])
                later = NOW+dt.timedelta(minutes=15)
                run['updatedAt'] = later.isoformat()
                with patch('stoptime.parent.read_run_state', side_effect=lambda p: run if Path(p).name == filename else None):
                    expired = snapshot(path, now=later)['trips'][canonical]
                self.assertEqual(expired['state'], 'stale')
                self.assertEqual(expired['notice'], 'arrival_unknown')
                self.assertEqual(expired['arrival'], views[-1]['arrival'])
                self.assertEqual(expired['expiresAt'], views[-1]['expiresAt'])
                journal.close()
