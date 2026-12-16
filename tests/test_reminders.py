import household_support  # noqa: F401
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from stoptime.anchor_events import AnchorEventStore, KINDS, REMINDER_KINDS
from stoptime.parent import iso, publish_snapshot, snapshot
from stoptime.predeparture_service import emit, write_private
from stoptime.reminders import capture_eta, emit_reminders
from stoptime.forecasting import ForecastIssuancePolicy, OutlookResult
from stoptime.journal import Journal
from stoptime.run_state import CollectorRunState

ZONE = ZoneInfo("America/Chicago")
NOW = dt.datetime(2026, 9, 30, 16, tzinfo=ZONE)


def trip(now=NOW, *, state="live", basis="movement_history", age=0):
    return {"state": state, "basis": basis, "updatedAt": iso(now-dt.timedelta(seconds=age)),
            "expiresAt": iso(now+dt.timedelta(seconds=120)),
            "arrival": {"pointAt": iso(now+dt.timedelta(minutes=20)),
                        "lowAt": iso(now+dt.timedelta(minutes=18)),
                        "highAt": iso(now+dt.timedelta(minutes=23)),
                        "target": "near_stop", "provisional": True},
            "assumedDepartureAt": iso(now) if state in {"conditional", "preliminary"} else None,
            "notice": None, "privateRoute": "must-never-escape"}


class ScheduledReminderTests(unittest.TestCase):
    def setUp(self):
        weather = patch('stoptime.weather.emit_weather', return_value=0)
        weather.start()
        self.addCleanup(weather.stop)
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def emit(self, now=NOW, current=None):
        projection = {"trips": {"toSchool": current or trip(now), "fromSchool": current or trip(now)}}
        with patch("stoptime.parent.snapshot", return_value=projection):
            return emit_reminders(self.path, now=now)

    def test_both_fixed_clocks_and_dst_follow_chicago_not_machine_clock(self):
        for now, kind, utc_clock in (
            (NOW.replace(hour=7, minute=15), REMINDER_KINDS[0], "12:15:00Z"),
            (NOW, REMINDER_KINDS[1], "21:00:00Z"),
            (dt.datetime(2026, 12, 1, 7, 15, tzinfo=ZONE), REMINDER_KINDS[0], "13:15:00Z"),
            (dt.datetime(2026, 12, 1, 16, tzinfo=ZONE), REMINDER_KINDS[1], "22:00:00Z"),
        ):
            event = self.emit(now)[0]
            self.assertEqual(event["kind"], kind)
            self.assertTrue(event["observedAt"].endswith(utc_clock))
            self.assertEqual(event["eta"]["arrival"]["pointAt"], iso(now+dt.timedelta(minutes=20)))

    def test_bounded_first_heartbeat_and_no_late_catchup(self):
        self.assertEqual(self.emit(NOW-dt.timedelta(seconds=1)), [])
        event = self.emit(NOW+dt.timedelta(seconds=60))[0]
        self.assertEqual(event["observedAt"], iso(NOW))
        self.assertEqual(event["expiresAt"], iso(NOW+dt.timedelta(seconds=120)))
        tomorrow = NOW+dt.timedelta(days=1)
        self.assertEqual(self.emit(tomorrow+dt.timedelta(seconds=90)), [])
        self.assertEqual(self.emit(tomorrow+dt.timedelta(minutes=20)), [])

    def test_restart_retains_one_immutable_capture_and_acknowledgment(self):
        event = self.emit()[0]
        self.assertEqual(self.emit(NOW+dt.timedelta(seconds=60), trip(NOW+dt.timedelta(seconds=60))), [])
        store = AnchorEventStore(self.path/"observations.sqlite3", initialize=True)
        try:
            self.assertEqual(store.pending_events(NOW+dt.timedelta(seconds=119)), [event])
            with self.assertRaises(sqlite3.IntegrityError):
                store.db.execute("UPDATE scheduled_reminder_events SET eta_json='{}'")
            with self.assertRaises(sqlite3.IntegrityError):
                store.db.execute("DELETE FROM scheduled_reminder_events")
            store.acknowledge([event["id"]], NOW)
            store.acknowledge([event["id"]], NOW)
            self.assertEqual(store.pending_events(NOW), [])
        finally:
            store.close()
        self.assertEqual(self.emit(NOW+dt.timedelta(seconds=75)), [])

    def test_expiry_is_original_schedule_and_not_renewed_by_relay(self):
        self.emit(NOW+dt.timedelta(seconds=80))
        store = AnchorEventStore(self.path/"observations.sqlite3", read_only=True)
        try:
            self.assertEqual(len(store.pending_events(NOW+dt.timedelta(seconds=119))), 1)
            self.assertEqual(store.pending_events(NOW+dt.timedelta(seconds=120)), [])
            self.assertEqual(store.pending_events(NOW+dt.timedelta(days=1)), [])
        finally:
            store.close()

    def test_no_service_unknown_weekend_and_explicit_weekend_service(self):
        write_private(self.path/"service-calendar.json", {"dates": {"2026-09-30": {"status": "no_service"}}})
        self.assertEqual(self.emit(), [])
        saturday = dt.datetime(2026, 10, 3, 16, tzinfo=ZONE)
        self.assertEqual(self.emit(saturday), [])
        write_private(self.path/"service-calendar.json", {"dates": {"2026-10-03": {"status": "normal"}}})
        self.assertEqual(len(self.emit(saturday)), 1)

    def test_confirmed_trip_and_arrived_projection_are_suppressed(self):
        run = {"serviceDate": "2026-09-30", "direction": "fromSchool", "phase": "completed", "exitReason": "arrival_confirmed"}
        with patch("stoptime.reminders.read_run_state", return_value=run):
            self.assertEqual(self.emit(), [])
        run.update(phase="tracking", exitReason=None, arrivalConfirmed=True)
        with patch("stoptime.reminders.read_run_state", return_value=run):
            self.assertEqual(self.emit(), [])
        self.assertEqual(self.emit(current={"state": "arrived"}), [])

    def test_completed_collection_without_confirmed_arrival_still_reminds(self):
        run = {"serviceDate": "2026-09-30", "direction": "fromSchool", "phase": "completed", "exitReason": "one_shot"}
        with patch("stoptime.reminders.read_run_state", return_value=run):
            self.assertEqual(self.emit(current={"state": "unavailable"})[0]["eta"]["state"], "unavailable")

    def test_early_release_skips_normal_afternoon_but_keeps_morning(self):
        write_private(self.path/"service-calendar.json", {"dates": {"2026-09-30": {"status": "early_release"}}})
        self.assertEqual(self.emit(), [])
        self.assertEqual(self.emit(NOW.replace(hour=7, minute=15))[0]["kind"], REMINDER_KINDS[0])

    def test_missing_stale_or_declared_schedule_eta_is_honestly_unavailable(self):
        for source in ({"state": "waiting"}, {"state": "stale"},
                       trip(state="live", basis="declared_schedule"),
                       {**trip(), "expiresAt": iso(NOW)}, {**trip(), "updatedAt": iso(NOW-dt.timedelta(minutes=11))}):
            capture = capture_eta(source, NOW)
            self.assertEqual(capture["state"], "unavailable")
            self.assertEqual(capture["basis"], "none")
            self.assertIsNone(capture["arrival"])
        event = self.emit(current={"state": "waiting"})[0]
        self.assertEqual(event["eta"]["state"], "unavailable")

    def test_preliminary_and_conditional_keep_basis_original_clocks_and_assumption(self):
        for state, basis in (("preliminary", "past_trips"), ("conditional", "history_traffic_scenario")):
            source = trip(state=state, basis=basis, age=300 if state == "preliminary" else 30)
            capture = capture_eta(source, NOW)
            self.assertEqual(capture["state"], state)
            self.assertEqual(capture["basis"], basis)
            self.assertEqual(capture["updatedAt"], source["updatedAt"])
            self.assertEqual(capture["assumedDepartureAt"], source["assumedDepartureAt"])
            self.assertEqual(set(capture), {"state", "basis", "updatedAt", "expiresAt", "arrival", "assumedDepartureAt", "timezone"})
            self.assertNotIn("private", json.dumps(capture))
        self.assertEqual(capture_eta(trip(state="preliminary", basis="movement_traffic"), NOW)["state"], "unavailable")

    def test_application_existing_heartbeat_owns_emission_without_provider_requests(self):
        with patch("stoptime.predeparture_service.HistoryModel.from_csv") as model, patch("stoptime.reminders.emit_reminders", return_value=[]) as reminder:
            self.assertEqual(emit(self.path, now=NOW), 0)
            model.assert_not_called()
            reminder.assert_called_once_with(self.path, now=NOW.astimezone(dt.timezone.utc))

    def test_latest_current_journal_outlook_wins_over_older_traffic_and_is_read_only(self):
        run = CollectorRunState(self.path/"afternoon-state.json", now=lambda: iso(NOW))
        run.start(journey_id="synthetic-journey", service_date="2026-09-30", direction="fromSchool",
                  assignment_target_hash="synthetic-assignment", resume=False)
        run.record_api_response(has_live=True, observed_fix_at=iso(NOW))
        journal = Journal(self.path/"observations.sqlite3")
        try:
            for offset, method, minutes in ((-30, "route_traffic_current", 25), (0, "route_history_current", 18)):
                issued = NOW+dt.timedelta(seconds=offset)
                traffic = ({"state": "fresh", "disposition": "used", "method": "traffic_aware", "reasonCodes": [], "fetchedAt": iso(issued)}
                           if "traffic" in method else {"state": "unavailable", "disposition": "unavailable", "reasonCodes": ["traffic_not_collected"]})
                outlook = OutlookResult(service_date="2026-09-30", direction="fromSchool", journey_id="synthetic-journey",
                    issued_at=issued, evidence_at=issued, outlook_kind="point_forecast", estimate_minutes=minutes,
                    predicted_arrival_at=issued+dt.timedelta(minutes=minutes), method=method, evidence_status="current", status_reason="selected",
                    provenance={"gps": {"fixAt": iso(issued)}, "identity": {"state": "matched"}, "traffic": traffic})
                journal.record_outlook(outlook, ForecastIssuancePolicy().decide(outlook, ["scheduled"], issued))
            count = journal._db.execute("SELECT count(*) FROM forecasts").fetchone()[0]
            event = emit_reminders(self.path, now=NOW)[0]
            self.assertEqual(event["eta"]["state"], "live")
            self.assertEqual(event["eta"]["basis"], "movement_history")
            self.assertEqual(event["eta"]["arrival"]["pointAt"], iso(NOW+dt.timedelta(minutes=18)))
            self.assertNotIn("synthetic", json.dumps(event))
            self.assertEqual(journal._db.execute("SELECT count(*) FROM forecasts").fetchone()[0], count)
        finally:
            journal.close()

    def test_publisher_only_relays_same_capture_and_acknowledges(self):
        event = self.emit()[0]
        # Publisher relay tests need a coherent, contract-valid source snapshot;
        # an empty fixture correctly trips the source-unavailable write guard.
        source_snapshot = {
            "generatedAt": iso(NOW), "serviceDate": NOW.date().isoformat(),
            "timezoneOffsetMinutes": -300, "selectedDirection": "fromSchool",
            "trips": {"toSchool": {"state": "not_started"},
                      "fromSchool": {"state": "not_started"}},
            "alertAvailability": {},
        }
        with patch("stoptime.parent.snapshot", return_value=source_snapshot), \
             patch("stoptime.parent.publish", side_effect=OSError("offline")) as publish:
            with self.assertRaises(OSError):
                publish_snapshot({}, self.path, NOW+dt.timedelta(seconds=30))
            self.assertEqual(publish.call_args.args[1]["events"], [event])
        with patch("stoptime.parent.snapshot", return_value=source_snapshot), \
             patch("stoptime.reminders.emit_reminders") as emit_again, \
             patch("stoptime.parent.publish", return_value=[event["id"]]) as publish:
            publish_snapshot({}, self.path, NOW+dt.timedelta(seconds=60))
            emit_again.assert_not_called()
            self.assertEqual(publish.call_args.args[1]["events"], [event])
        store = AnchorEventStore(self.path/"observations.sqlite3", read_only=True)
        self.assertEqual(store.pending_events(NOW+dt.timedelta(seconds=70)), [])
        store.close()

    def test_readiness_survives_sleep_and_legacy_flags_are_preserved(self):
        store = AnchorEventStore(self.path/"observations.sqlite3", initialize=True)
        self.assertEqual(store.reminder_availability(NOW), {})
        store.close()
        emit_reminders(self.path, now=NOW-dt.timedelta(hours=1))
        result = snapshot(self.path, NOW-dt.timedelta(hours=1))
        self.assertEqual({key: result["alertAvailability"][key] for key in KINDS}, dict.fromkeys(KINDS, False))
        self.assertEqual({key: result["alertAvailability"][key] for key in REMINDER_KINDS}, dict.fromkeys(REMINDER_KINDS, True))
        self.assertEqual(snapshot(self.path, NOW)["alertAvailability"][REMINDER_KINDS[0]], True)
        self.assertEqual(snapshot(self.path, NOW+dt.timedelta(days=8))["alertAvailability"][REMINDER_KINDS[0]], False)


if __name__ == "__main__":
    unittest.main()
