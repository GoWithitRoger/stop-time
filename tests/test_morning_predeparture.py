import household_support  # noqa: F401
import datetime as dt
import math
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from stoptime.eta_policy import evaluate_route_eta, outlook_from_evaluation
from stoptime.forecasting import ForecastIssuancePolicy
from stoptime.journal import Journal
from stoptime.parent import project_outlook
from stoptime.predeparture import historical_predeparture
from stoptime.predeparture_service import emit, read_emitted, save_context
from stoptime.route_acquisition import RouteTrafficResult
from stoptime.route_learning import RouteLearner
from stoptime.route_matching import match_current_route
from stoptime.route_plan import RouteSelection, select_route_plan


ZONE = ZoneInfo('America/Chicago')
NOW = dt.datetime(2026, 9, 30, 5, 15, tzinfo=ZONE)
SAMPLE = {
    'route_label': 'synthetic-route', 'run_label': 'synthetic-run', 'tripType': 'to_school',
    '_targetIdentity': 'geo:40.0300,-100.0000', 'targetLatitude': 40.03,
    'targetLongitude': -100., 'targetStopTime': '08:10',
    # This is the later School Anchor, never a pickup journey departure.
    'originLatitude': 40.06, 'originLongitude': -100., 'originStopTime': '08:30',
    'serviceDate': '2026-09-30', 'identityEvidenceState': 'missing',
    'telemetryState': 'no_current_fix',
}


def morning_history(arrival_minutes=None):
    arrival_minutes = arrival_minutes or {
        dt.date(2026, 9, 21) + dt.timedelta(days=n): 8 * 60 + 4 + n
        for n in range(5)
    }
    journeys = {}
    for day, minute in arrival_minutes.items():
        arrival = dt.datetime.combine(day, dt.time(), tzinfo=ZONE) + dt.timedelta(minutes=minute)
        key = (day.isoformat(), 'synthetic-route', 'toschool', 'synthetic-run', SAMPLE['_targetIdentity'])
        points = []
        # The completed event is geofence entry, before reaching the curb or
        # school. Historical remaining times keep exactly that target event.
        for fix, latitude in ((arrival.replace(hour=8, minute=0), 40.01), (arrival, 40.0272)):
            points.append(SimpleNamespace(
                fix_at=fix, observed_at=fix, remaining_minutes=(arrival-fix).total_seconds()/60,
                latitude=latitude, longitude=-100., origin_latitude=40.06, origin_longitude=-100.,
                target_identity=SAMPLE['_targetIdentity'], route_code='synthetic-route', trip_type='toschool',
            ))
        journeys[key] = tuple(points)
    return RouteLearner(journeys, ZONE)


class MorningPredepartureTests(unittest.TestCase):
    def setUp(self):
        weather = patch('stoptime.weather.emit_weather', return_value=0)
        weather.start()
        self.addCleanup(weather.stop)

    def test_0515_has_provisional_geofence_arrival_without_school_departure(self):
        sample = dict(SAMPLE)
        history = morning_history()
        result = historical_predeparture(sample, history, now=NOW)
        self.assertEqual(result.method, 'historical_arrival_baseline')
        self.assertEqual(result.reason, 'historical_arrival_forecast')
        self.assertEqual(result.comparable_journeys, 5)
        self.assertEqual(result.evidence_status, 'conditional')
        self.assertIsNone(result.confidence_percent)
        self.assertEqual(result.low_at, NOW.replace(hour=8, minute=2))
        self.assertEqual(result.high_at, NOW.replace(hour=8, minute=10))
        self.assertLess(result.low_at, result.arrival_at)
        self.assertLess(result.arrival_at, result.high_at)
        self.assertIsNone(result.provenance.estimate['departureAssumedAt'])
        self.assertEqual(dt.datetime.fromisoformat(result.provenance.valid_until), result.high_at)
        # School-origin metadata neither enables nor changes pickup timing.
        other_origin = {**SAMPLE, 'originLatitude': None, 'originLongitude': None}
        self.assertEqual(historical_predeparture(other_origin, history, now=NOW).arrival_at, result.arrival_at)

    def test_weekday_influence_starts_with_one_day_and_never_discards_other_days(self):
        days = {dt.date(2026, 9, 21) + dt.timedelta(days=n): 8 * 60 + 4 for n in range(5)}
        days[dt.date(2026, 9, 23)] += 10
        sample = dict(SAMPLE)
        result = historical_predeparture(sample, morning_history(days), now=NOW)
        recency = [(minute, 2 ** (-(NOW.date()-day).days/28)) for day, minute in days.items()]
        unweighted_weekday = math.fsum(m*w for m, w in recency)/math.fsum(w for _, w in recency)
        actual_minute = (result.arrival_at-NOW.replace(hour=0, minute=0)).total_seconds()/60
        self.assertGreater(actual_minute, unweighted_weekday)
        self.assertEqual(result.provenance.predeparture_history, {'weekdayJourneys': 1, 'weekdayUsed': True})
        self.assertEqual(result.high_at, NOW.replace(hour=8, minute=16))

        days = {NOW.date()-dt.timedelta(days=7*n): 8 * 60 + 14 for n in range(1, 6)}
        days.update({dt.date(2026, 9, 28): 8 * 60 + 4, dt.date(2026, 9, 29): 8 * 60 + 4})
        history = morning_history(days)
        sample = dict(SAMPLE)
        result = historical_predeparture(sample, history, now=NOW)
        self.assertEqual(result.comparable_journeys, 7)
        self.assertEqual(result.provenance.predeparture_history['weekdayJourneys'], 5)
        self.assertLess(result.arrival_at, NOW.replace(hour=8, minute=14))
        self.assertEqual(result.low_at, NOW.replace(hour=8, minute=2))
        reverse = RouteLearner(dict(reversed(list(history.journeys.items()))), ZONE)
        self.assertEqual(historical_predeparture(dict(SAMPLE), reverse, now=NOW), result)

    def test_prior_exact_scope_and_outcome_safeguards_remain(self):
        days = {dt.date(2026, 9, 21)+dt.timedelta(days=n): 8 * 60 + 4+n for n in range(5)}
        days.update({NOW.date(): 8 * 60 + 45, NOW.date()+dt.timedelta(days=1): 8 * 60 + 45})
        history = morning_history(days)
        result = historical_predeparture(dict(SAMPLE), history, now=NOW)
        self.assertEqual(result.comparable_journeys, 5)
        self.assertLess(result.evidence_at, NOW)
        for change in ({'route_label': 'other'}, {'run_label': 'other'}, {'tripType': 'from_school'},
                       {'targetLatitude': 41.}, {'identityEvidenceState': 'mismatch'},
                       {'arrivalConfirmed': True}, {'assignmentChanged': True},
                       {'targetChanged': True}, {'quarantined': True}, {'_normalServiceDay': False}):
            with self.subTest(change=change):
                self.assertIsNone(historical_predeparture({**SAMPLE, **change}, history, now=NOW))

    def test_window_expires_without_claiming_arrival_and_service_date_does_not_roll_over(self):
        history = morning_history()
        bounds = historical_predeparture(dict(SAMPLE), history, now=NOW.replace(hour=8, minute=9))
        self.assertEqual(bounds.status, 'bounds_only')
        self.assertIsNone(bounds.arrival_at)
        self.assertIsNone(historical_predeparture(dict(SAMPLE), history, now=bounds.high_at))
        self.assertIsNone(historical_predeparture(dict(SAMPLE), history, now=NOW+dt.timedelta(days=1)))

    def test_emitted_forecast_roundtrip_expiry_and_immutable_reissue(self):
        from stoptime.parent import snapshot
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            save_context(SAMPLE, 'synthetic-assignment', path, now=NOW)
            with patch('stoptime.predeparture_service.HistoryModel.from_csv',
                       return_value=SimpleNamespace(learning=morning_history())):
                self.assertEqual(emit(path, now=NOW), 1)
                first = read_emitted(path, 'toSchool', now=NOW)
                projected = snapshot(path, now=NOW)['trips']['toSchool']
                self.assertEqual(projected['state'], 'preliminary')
                self.assertEqual(projected['arrival']['target'], 'near_stop')
                self.assertIsNone(projected['assumedDepartureAt'])
                self.assertEqual(emit(path, now=NOW+dt.timedelta(minutes=5)), 1)
                newer = read_emitted(path, 'toSchool', now=NOW+dt.timedelta(minutes=5))
            self.assertNotEqual(first['outlookId'], newer['outlookId'])
            journal = Journal(path/'observations.sqlite3', read_only=True)
            try:
                self.assertEqual(journal.outlook_by_id(first['outlookId'], now=NOW), first)
            finally:
                journal.close()
            self.assertIsNone(read_emitted(path, 'toSchool', now=NOW+dt.timedelta(minutes=15)))
            self.assertIsNone(read_emitted(path, 'toSchool', now=NOW+dt.timedelta(days=1)))
            self.assertIsNone(read_emitted(path, 'toSchool', now=NOW, assignment_hash='other'))

    def test_usable_current_trip_history_takes_over_from_early_arrival_baseline(self):
        history = morning_history()
        live_at = NOW.replace(hour=8, minute=1)
        sample = {**SAMPLE, 'observedAt': live_at.isoformat(), 'gpsLastUpdate': live_at.isoformat(),
                  'busLatitude': 40.01, 'busLongitude': -100., 'telemetryState': 'fresh',
                  'identityEvidenceState': 'matched'}
        match = match_current_route(sample, history.journeys, local_timezone=ZONE)
        self.assertTrue(match.usable)
        result = evaluate_route_eta(sample, RouteSelection(None, source='historical_traffic_proxy'),
                                    RouteTrafficResult(None, None, False, 'traffic_not_requested', None),
                                    now=live_at, max_traffic_age_seconds=180, current_match=match, learner=history)
        self.assertEqual(result.method, 'route_history_current')
        self.assertEqual(result.fix_at, live_at)
        from stoptime.route_matching import weighted_quantile
        seconds=weighted_quantile(match.remaining_seconds,[p.evidence_weight for p in match.positions],.5)
        self.assertEqual(result.arrival_at, live_at+dt.timedelta(seconds=seconds))
        outlook = outlook_from_evaluation(result, sample, journey_id='synthetic-journey', direction='toSchool',
                                         issued_at=live_at, trigger='scheduled', causes=['scheduled'])
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory)/'journal.sqlite3')
            try:
                journal.record_outlook(outlook, ForecastIssuancePolicy().decide(outlook, ['scheduled'], live_at))
                canonical = journal.current_eta_result('synthetic-journey', '2026-09-30', 'toSchool',
                                                       'geofence', now=live_at)['currentOutlook']
            finally:
                journal.close()
        self.assertEqual(project_outlook({}, canonical, live_at)['state'], 'live')

    def test_unpaired_future_traffic_stays_visible_without_replacing_bus_arrival(self):
        history = morning_history()
        baseline = historical_predeparture(dict(SAMPLE), history, now=NOW)
        traffic = SimpleNamespace(
            origin_kind='fixed_stop', waypoint_ids=('preceding_stop', 'student_target'),
            waypoint_coordinates=((40.01, -100.), (40.03, -100.)),
            fetched_at=NOW-dt.timedelta(minutes=10), requested_at=NOW-dt.timedelta(minutes=10),
            departure_hypothesis_at=NOW.replace(hour=8, minute=0),
            provider_departure_at=NOW.replace(hour=8, minute=0), duration_seconds=600,
        )
        sample = dict(SAMPLE)
        result = historical_predeparture(sample, history, now=NOW, traffic_evidence=traffic,
                                         max_traffic_age_seconds=1800)
        self.assertEqual(result.arrival_at, baseline.arrival_at)
        self.assertEqual(result.provenance.traffic['state'], 'fresh')
        self.assertEqual(result.provenance.traffic['disposition'], 'excluded')
        self.assertFalse(result.provenance.estimate['roadTrafficUsed'])
        sample = dict(SAMPLE)
        stale = historical_predeparture(sample, history, now=NOW, traffic_evidence=traffic)
        self.assertEqual(stale.provenance.traffic['state'], 'stale')


ORIGIN = (40.01, -100.)
PLAN_ENTRY = {'route_label': 'synthetic-route', 'run_label': 'synthetic-run', 'tripType': 'to_school',
              'target': {'latitude': 40.03, 'longitude': -100., 'time': '08:10'}, 'stops': [],
              'origin': {'id': 'preceding-stop', 'latitude': ORIGIN[0], 'longitude': ORIGIN[1]}}


def waiting_history(departures=(8*60, 8*60+5, 8*60+10, 8*60+14, 8*60+17), drive=4):
    """Each prior day dwells at the preceding stop, departs at a varied clock, then drives."""
    journeys = {}
    for n, departure in enumerate(departures):
        day = dt.date(2026, 9, 21) + dt.timedelta(days=n)
        start = dt.datetime.combine(day, dt.time(), tzinfo=ZONE)
        at = lambda minutes: start + dt.timedelta(minutes=minutes)
        arrival = at(departure + drive)
        trace = [(at(departure-1.5), 40.01), (at(departure-.5), 40.01), (at(departure+.5), 40.0125),
                 (at(departure+drive/2), 40.019), (arrival, 40.0272)]
        key = (day.isoformat(), 'synthetic-route', 'toschool', 'synthetic-run', SAMPLE['_targetIdentity'])
        journeys[key] = tuple(SimpleNamespace(
            fix_at=fix, observed_at=fix, remaining_minutes=(arrival-fix).total_seconds()/60,
            latitude=latitude, longitude=-100., origin_latitude=40.06, origin_longitude=-100.,
            target_identity=SAMPLE['_targetIdentity'], route_code='synthetic-route', trip_type='toschool',
        ) for fix, latitude in trace)
    return RouteLearner(journeys, ZONE)


def live_poll(history, fix_minute, latitude, *, trip='to_school', plan=True):
    fix = NOW.replace(hour=0, minute=0) + dt.timedelta(minutes=fix_minute)
    sample = {**SAMPLE, 'tripType': trip, 'observedAt': fix.isoformat(), 'gpsLastUpdate': fix.isoformat(),
              'busLatitude': latitude, 'busLongitude': -100., 'telemetryState': 'fresh',
              'identityEvidenceState': 'matched'}
    match = match_current_route(sample, history.journeys, local_timezone=ZONE)
    selection = select_route_plan(sample, journey_id='synthetic-journey', target_id='synthetic-target',
        explicit_entries=[PLAN_ENTRY] if plan else [], learner=history, current_match=match,
        service_timezone=ZONE)
    traffic = RouteTrafficResult(None, None, False, 'traffic_not_requested', None)
    def evaluate(chosen):
        return evaluate_route_eta(sample, chosen, traffic, now=fix, max_traffic_age_seconds=180,
                                  current_match=match, learner=history)
    return sample, fix, selection, evaluate


class PrecedingStopWaitTests(unittest.TestCase):
    def test_replay_widens_only_high_edge_while_bus_waits_then_matches_baseline(self):
        history = waiting_history()
        arrival = NOW.replace(hour=8, minute=17)
        waiting_polls = misses = 0
        # Arrives 07:55, waits 18 minutes, leaves at 08:13, arrives 08:17.
        trace = [(7*60+55+n*.5, 40.01) for n in range(36)]
        trace += [(8*60+13.5, 40.0125), (8*60+14.5, 40.019), (8*60+15.5, 40.024)]
        for minute, latitude in trace:
            sample, fix, selection, evaluate = live_poll(history, minute, latitude)
            baseline = evaluate(replace(selection, preceding_origin=None))
            widened = evaluate(selection)
            self.assertEqual(baseline.method, 'route_history_current')
            if latitude == 40.01:
                self.assertEqual(selection.preceding_origin, ORIGIN)
                waiting_polls += 1
                for name in ('arrival_at', 'low_at', 'status', 'reason', 'method', 'evidence_status', 'model_version'):
                    self.assertEqual(getattr(widened, name), getattr(baseline, name))
                self.assertGreaterEqual(widened.high_at, baseline.high_at)
                self.assertLessEqual(arrival, widened.high_at)
                misses += arrival > baseline.high_at
                wait = widened.provenance.estimate['precedingStopWait']
                self.assertEqual(wait['departureJourneys'], 5)
                outlook = outlook_from_evaluation(widened, sample, journey_id='j', direction='toSchool',
                    issued_at=fix, trigger='scheduled', causes=['scheduled'])
                self.assertEqual(outlook.interval_state, 'waiting_at_preceding_stop')
            else:
                self.assertEqual(widened, baseline)
                self.assertNotIn('precedingStopWait', widened.provenance.estimate)
                outlook = outlook_from_evaluation(widened, sample, journey_id='j', direction='toSchool',
                    issued_at=fix, trigger='scheduled', causes=['scheduled'])
                self.assertEqual(outlook.interval_state, 'provisional')
        self.assertEqual(waiting_polls, 36)
        self.assertGreater(misses, 0)

    def test_fallback_when_every_historical_departure_is_before_the_fix(self):
        history = waiting_history()
        sample, fix, selection, evaluate = live_poll(history, 8*60+30, 40.01)
        widened = evaluate(selection)
        wait = widened.provenance.estimate['precedingStopWait']
        self.assertEqual((wait['fallback'], wait['laterDepartureJourneys']), ('fix_plus_3_minutes', 0))
        self.assertEqual(widened.high_at, fix + dt.timedelta(minutes=3 + 4))

    def test_sparse_history_from_school_and_departed_bus_are_unchanged(self):
        sparse = waiting_history(departures=(8*60, 8*60+5))
        sample, fix, selection, evaluate = live_poll(sparse, 8*60+2, 40.01)
        self.assertNotIn('precedingStopWait', evaluate(selection).provenance.estimate)
        history = waiting_history()
        sample, fix, selection, evaluate = live_poll(history, 8*60+2, 40.01, trip='from_school')
        self.assertIsNone(selection.preceding_origin)
        self.assertNotIn('precedingStopWait', evaluate(selection).provenance.estimate)

    def test_waiting_outlook_is_live_in_parent_projection_and_journal_rejects_malformed_marker(self):
        history = waiting_history()
        sample, fix, selection, evaluate = live_poll(history, 8*60+2, 40.01)
        widened = evaluate(selection)
        outlook = outlook_from_evaluation(widened, sample, journey_id='synthetic-journey', direction='toSchool',
                                         issued_at=fix, trigger='scheduled', causes=['scheduled'])
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory)/'journal.sqlite3')
            try:
                journal.record_outlook(outlook, ForecastIssuancePolicy().decide(outlook, ['scheduled'], fix))
                canonical = journal.current_eta_result('synthetic-journey', '2026-09-30', 'toSchool',
                                                       'geofence', now=fix)['currentOutlook']
                self.assertEqual(canonical['intervalState'], 'waiting_at_preceding_stop')
                projected = project_outlook({}, canonical, fix)
                self.assertEqual(projected['state'], 'live')
                self.assertEqual(dt.datetime.fromisoformat(projected['arrival']['highAt'].replace('Z', '+00:00')), widened.high_at)
                bad = replace(widened, provenance=replace(widened.provenance, estimate={
                    **widened.provenance.estimate,
                    'precedingStopWait': {**widened.provenance.estimate['precedingStopWait'], 'driveHighMinutes': 999}}))
                bad_outlook = outlook_from_evaluation(bad, sample, journey_id='synthetic-journey',
                    direction='toSchool', issued_at=fix + dt.timedelta(minutes=1), trigger='scheduled',
                    causes=['scheduled'])
                with self.assertRaises(ValueError):
                    journal.record_outlook(bad_outlook, ForecastIssuancePolicy().decide(
                        bad_outlook, ['scheduled'], fix + dt.timedelta(minutes=1)))
            finally:
                journal.close()


if __name__ == '__main__':
    unittest.main()


class PlanningAttemptIsolationTests(unittest.TestCase):
    def test_service_records_attempt_without_importing_tracker(self):
        import subprocess
        import sys
        script = (
            "import contextlib, sys, tempfile, sqlite3\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "from types import SimpleNamespace\n"
            "import test_morning_predeparture as m\n"
            "from stoptime.predeparture_service import emit, save_context\n"
            "with tempfile.TemporaryDirectory() as d:\n"
            "    path = Path(d)\n"
            "    save_context(m.SAMPLE, 'synthetic-assignment', path, now=m.NOW)\n"
            "    with patch('stoptime.predeparture_service.HistoryModel.from_csv',\n"
            "               return_value=SimpleNamespace(learning=m.morning_history())):\n"
            "        assert emit(path, now=m.NOW) == 1\n"
            "    with contextlib.closing(sqlite3.connect(str(path / 'observations.sqlite3'))) as con:\n"
            "        tables = [r[0] for r in con.execute(\"select name from sqlite_master where name like '%attempt%'\")]\n"
            "        assert tables and any(con.execute('select count(*) from ' + t).fetchone()[0] for t in tables), tables\n"
            "assert 'stoptime.tracker' not in sys.modules\n"
        )
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run([sys.executable, "-c", script], cwd=str(root), capture_output=True, text=True,
                                env={**__import__("os").environ, "PYTHONPATH": os_path(root)})
        self.assertEqual(result.returncode, 0, result.stderr[-800:])


def os_path(root):
    import os
    return os.pathsep.join([str(root), str(root / "tests")])
