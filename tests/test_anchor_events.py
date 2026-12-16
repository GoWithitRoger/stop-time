import household_support  # noqa: F401
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stoptime.anchor_events import AnchorEventStore, KINDS, select_anchor, initialize_capabilities, verified_contexts
from stoptime.journal import Journal
from stoptime.parent import publish, publish_snapshot, snapshot
from stoptime.tracker import record_anchor_sample
from stoptime.predeparture_service import save_context
from stoptime.run_state import CollectorRunState

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 9, 30, 21, tzinfo=UTC)
DAY = "2026-09-30"


def stamp(seconds):
    return (NOW + dt.timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def sample(seconds=0, latitude=40.0, **changes):
    value = {"gpsLastUpdate": stamp(seconds), "observedAt": stamp(seconds),
             "busLatitude": latitude, "busLongitude": -90.0,
             "originLatitude": 40.0, "originLongitude": -90.0,
             "targetLatitude": 40.1, "targetLongitude": -90.0, "targetStopTime": "16:00",
             "route_label": "synthetic-route", "run_label": "synthetic-run", "tripType": "from_school",
             "telemetryState": "fresh", "identityEvidenceState": "matched"}
    value.update(changes)
    return value


def morning_plan():
    return {"route_label": "synthetic-route", "run_label": "synthetic-run", "tripType": "to_school",
            "target": {"latitude": 40.1, "longitude": -90.0, "time": "16:00"},
            "origin": {"id": "earliest-stop", "latitude": 39.9, "longitude": -90.0},
            "stops": [{"id": "actual-previous-stop", "latitude": 40.0, "longitude": -90.0}],
            "alerts": {"previousStopId": "actual-previous-stop", "immediatelyPrecedesTarget": True}}


class AnchorEventTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "observations.sqlite3"
        self.store = AnchorEventStore(self.path, initialize=True)

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def record(self, seconds, latitude=40.0, *, direction="fromSchool", journey="private-journey",
               assignment="private-assignment", entries=(), now_seconds=None, **changes):
        return self.store.record_sample(
            sample(seconds, latitude, **changes), direction=direction, service_date=DAY,
            journey_id=journey, assignment_hash=assignment, explicit_entries=entries,
            now=NOW + dt.timedelta(seconds=seconds if now_seconds is None else now_seconds))

    def test_school_departure_uses_origin_never_student_target(self):
        self.record(0, 40.1)
        self.record(30, 40.1)
        self.assertEqual(self.record(60, 40.105), [])
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=60)), [])
        self.record(90, 40.0)
        self.record(120, 40.0005)
        self.record(150, 40.0005)
        self.record(180, 40.0005)
        self.assertEqual(self.record(210, 40.002), [])
        events = self.record(240, 40.003)
        self.assertEqual(events[0]["kind"], KINDS[0])
        self.assertEqual(events[0]["observedAt"], stamp(210))
        self.assertEqual(events[0]["expiresAt"], stamp(510))

    def test_restart_distinct_fix_dedupe_and_single_transition(self):
        self.record(0, 40.0005)
        self.record(30, 40.0005)
        self.store.close()
        self.store = AnchorEventStore(self.path, initialize=True)
        self.assertEqual(self.record(30, 40.0005), [])
        self.assertEqual(self.record(60, 40.0005), [])
        self.record(90, 40.0005)
        self.assertEqual(self.record(120, 40.002), [])
        first = self.record(150, 40.003)
        self.assertEqual(len(first), 1)
        self.assertEqual(self.record(180, 40.004), [])
        self.store.close()
        self.store = AnchorEventStore(self.path, initialize=True)
        pending = self.store.pending_events(NOW + dt.timedelta(seconds=180))
        self.assertEqual(pending, first)
        self.assertRegex(first[0]["id"], r"^[a-f0-9]{64}$")
        self.assertEqual(set(first[0]), {"id", "kind", "observedAt", "expiresAt"})
        self.assertNotIn("private", json.dumps(pending))
        self.assertNotIn("90.0", json.dumps(pending))

    def test_initial_short_visit_is_retained_without_dwell_or_calibration_gate(self):
        entries = (morning_plan(),)
        self.record(0, direction="toSchool", entries=entries, tripType="to_school")
        self.record(30, 40.002, direction="toSchool", entries=entries, tripType="to_school")
        events = self.record(60, 40.003, direction="toSchool", entries=entries, tripType="to_school")
        self.assertEqual([event["kind"] for event in events], list(KINDS[1:]))
        self.assertEqual([event["observedAt"] for event in events], [stamp(0), stamp(30)])

    def test_entry_from_witnessed_outside_is_one_inside_fix(self):
        entries = (morning_plan(),)
        self.record(0, 40.003, direction="toSchool", entries=entries, tripType="to_school")
        events = self.record(30, direction="toSchool", entries=entries, tripType="to_school")
        self.assertEqual(events[0]["kind"], KINDS[1])
        self.assertEqual(events[0]["observedAt"], stamp(30))

    def test_approaching_school_does_not_emit_departure(self):
        self.record(0, 40.02)
        self.record(30, 40.01)
        self.record(60, 40.001)
        self.record(90, 40.0005)
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=90)), [])

    def test_school_drive_by_without_pickup_dwell_does_not_emit_departure(self):
        self.record(0, 40.01)
        self.record(30, 40.0005)
        self.record(60, 40.0005)
        self.assertEqual(self.record(90, 40.002), [])
        self.assertEqual(self.record(120, 40.003), [])
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=120)), [])

    def test_missing_fix_does_not_invent_departure(self):
        self.record(0)
        self.record(30, telemetryState="no_current_fix", busLatitude=None)
        self.record(60, 40.003)
        self.assertEqual(self.record(90, 40.004), [])
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=90)), [])

    def test_gap_budget_and_mismatched_identity_break_visits(self):
        for interruption in ({"identityEvidenceState": "mismatch"}, {"telemetryState": "stale"},
                             {"invalidTelemetry": True}, {"quarantined": True}):
            self.record(0, journey=str(interruption))
            self.record(30, journey=str(interruption), **interruption)
            self.record(60, 40.003, journey=str(interruption))
            self.assertEqual(self.record(90, 40.003, journey=str(interruption)), [])
        self.record(0, journey="within-gap-budget")
        self.record(300, 40.003, journey="within-gap-budget")
        self.assertEqual(len(self.record(330, 40.003, journey="within-gap-budget")), 1)
        self.record(0, journey="beyond-gap-budget")
        self.record(301, 40.003, journey="beyond-gap-budget")
        self.assertEqual(self.record(331, 40.003, journey="beyond-gap-budget"), [])

    def test_source_age_future_and_reversed_fixes_cannot_advance(self):
        self.record(0)
        self.assertEqual(self.record(30, 40.003, now_seconds=121), [])
        self.assertEqual(self.record(60, 40.003, now_seconds=59), [])
        self.assertEqual(self.record(-10, 40.003), [])
        self.assertEqual(self.record(90, 40.003), [])
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=90)), [])

    def test_assignment_change_invalidates_pending_and_cursor(self):
        self.record(0, 40.0005)
        self.record(30, 40.0005)
        self.record(60, 40.0005)
        self.record(120, 40.002)
        old = self.record(150, 40.003)
        self.assertEqual(len(old), 1)
        self.record(160, 40.003, assignment="replacement-assignment")
        self.assertEqual(self.record(190, 40.003, assignment="replacement-assignment"), [])
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=190)), [])
        self.record(200, 40.0005, assignment="replacement-assignment")
        self.record(230, 40.0005, assignment="replacement-assignment")
        self.record(260, 40.0005, assignment="replacement-assignment")
        self.record(320, 40.002, assignment="replacement-assignment")
        new = self.record(350, 40.003, assignment="replacement-assignment")
        self.assertEqual(len(new), 1)
        self.assertNotEqual(old[0]["id"], new[0]["id"])

    def test_hysteresis_does_not_count_boundary_jitter_as_departure(self):
        self.record(0, 40.0005)
        self.record(30, 40.0005)
        self.record(60, 40.00125)  # hysteresis band: not an outside confirmation
        self.record(90, 40.0005)
        self.record(120, 40.0005)
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=120)), [])
        self.assertEqual(self.record(150, 40.002), [])
        self.assertEqual(len(self.record(180, 40.003)), 1)

    def test_expiry_comes_from_source_not_upload_or_confirmation(self):
        self.record(0, 40.0005)
        self.record(30, 40.0005)
        self.record(60, 40.0005)
        self.record(120, 40.002)
        event = self.record(150, 40.003)[0]
        self.assertEqual(event["expiresAt"], stamp(420))
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=419)), [event])
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=420)), [])
        self.assertEqual(self.record(300, 40.003), [])

    def test_late_short_visit_arrival_is_not_replayed(self):
        entries = (morning_plan(),)
        self.record(0, direction="toSchool", entries=entries, tripType="to_school")
        self.record(160, 40.002, direction="toSchool", entries=entries, tripType="to_school")
        events = self.record(320, 40.003, direction="toSchool", entries=entries, tripType="to_school")
        self.assertEqual(len(events), 2)
        pending = self.store.pending_events(NOW + dt.timedelta(seconds=320))
        self.assertEqual([event["kind"] for event in pending], [KINDS[2]])
        self.assertEqual(pending[0]["observedAt"], stamp(160))

    def test_morning_requires_exact_explicit_verified_adjacency(self):
        current = sample(tripType="to_school")
        entry = morning_plan()
        self.assertIsNotNone(select_anchor(current, "toSchool", (entry,)))
        self.assertIsNone(select_anchor(current, "toSchool"))
        for change in ({"alerts": {}}, {"stops": None}, {"run_label": "other-run"},
                       {"alerts": {"previousStopId": "earliest-stop", "immediatelyPrecedesTarget": True}},
                       {"alerts": {"previousStopId": "actual-previous-stop", "immediatelyPrecedesTarget": False}}):
            changed = {**entry, **change}
            self.assertIsNone(select_anchor(current, "toSchool", (changed,)))
        self.record(0, direction="toSchool", tripType="to_school")
        self.assertEqual(self.store.availability(DAY), dict.fromkeys(KINDS, False))

    def test_event_journal_immutable_but_acknowledgment_idempotent(self):
        self.record(0, 40.0005)
        self.record(30, 40.0005)
        self.record(60, 40.0005)
        self.record(120, 40.002)
        event = self.record(150, 40.003)[0]
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.db.execute("UPDATE anchor_events SET kind='changed'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.db.execute("DELETE FROM anchor_events")
        self.store.acknowledge([event["id"]], NOW + dt.timedelta(seconds=150))
        self.store.acknowledge([event["id"]], NOW + dt.timedelta(seconds=180))
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=180)), [])

    def test_anchor_events_do_not_collide_with_arrival_outcomes(self):
        journal = Journal(self.path)
        identifier = journal.record_outcome("16:00", service_date=DAY, direction="fromSchool",
                                            target_event="geofence", journey_id="private-journey")
        journal.close()
        self.record(0)
        self.record(30, 40.003)
        self.record(60, 40.003)
        journal = Journal(self.path, read_only=True)
        self.assertEqual(journal.confirmed_arrival_outcome("private-journey", DAY, "fromSchool")["id"], identifier)
        journal.close()

    def test_collector_helper_keeps_alert_failure_independent_of_eta(self):
        with patch("stoptime.tracker.AnchorEventStore", side_effect=sqlite3.OperationalError("synthetic")):
            self.assertEqual(record_anchor_sample(self.path, sample(), service_date=DAY,
                             direction="fromSchool", journey_id="synthetic", assignment_hash="synthetic"), [])

    def test_offline_capability_initialization_has_no_fix_or_event(self):
        save_context(sample(), "private-assignment", self.path.parent, now=NOW)
        flags = initialize_capabilities(self.path.parent, now=NOW)
        self.assertEqual(flags, {KINDS[0]: True, KINDS[1]: False, KINDS[2]: False})
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM anchor_events").fetchone()[0], 0)
        state = json.loads(self.store.db.execute("SELECT state_json FROM anchor_states").fetchone()[0])
        self.assertIsNone(state["lastFixAt"])
        self.assertIsNone(state["insideAt"])
        journal = Journal(self.path)
        journal.close()
        tomorrow = NOW + dt.timedelta(days=1)
        self.assertTrue(snapshot(self.path.parent, tomorrow)["alertAvailability"][KINDS[0]])
        self.assertEqual(snapshot(self.path.parent, tomorrow)["trips"]["fromSchool"]["state"], "waiting")

    def test_capability_expires_with_saved_context_and_changed_assignment(self):
        save_context(sample(), "private-assignment", self.path.parent, now=NOW)
        initialize_capabilities(self.path.parent, now=NOW)
        self.assertEqual(verified_contexts(self.path.parent, NOW + dt.timedelta(days=8)), {})
        with patch("stoptime.run_state.read_run_state", return_value={"direction": "fromSchool", "assignmentTargetHash": "other-assignment"}):
            self.assertEqual(verified_contexts(self.path.parent, NOW), {})

    def test_capability_refresh_preserves_same_exact_active_visit(self):
        save_context(sample(), "private-assignment", self.path.parent, now=NOW)
        self.record(0, 40.0005)
        initialize_capabilities(self.path.parent, now=NOW + dt.timedelta(seconds=10))
        self.record(30, 40.0005)
        self.record(60, 40.0005)
        self.record(120, 40.002)
        self.assertEqual(len(self.record(150, 40.003)), 1)

    def test_morning_capability_requires_private_anchor_confirmation(self):
        saved = sample(tripType="to_school")
        save_context(saved, "private-assignment", self.path.parent, now=NOW)
        flags = initialize_capabilities(self.path.parent, now=NOW)
        self.assertFalse(flags[KINDS[1]])
        flags = initialize_capabilities(self.path.parent, explicit_entries=(morning_plan(),), now=NOW)
        self.assertTrue(flags[KINDS[1]])
        self.assertTrue(flags[KINDS[2]])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM anchor_events").fetchone()[0], 0)

    def completed_morning_run(self, *, seconds=-3600, assignment="private-assignment"):
        run = CollectorRunState(self.path.parent / "morning-state.json", now=lambda: stamp(seconds))
        run.start(service_date=DAY, direction="toSchool", assignment_target_hash=assignment, resume=False)
        run.record_api_response(has_live=True)
        run.finish("one_shot")
        return self.path.parent / "morning-state.json"

    def test_confirmed_config_readiness_before_first_morning_context(self):
        run_path = self.completed_morning_run()
        before = run_path.read_bytes()
        entry = morning_plan()
        entry["alerts"]["assignmentTargetHash"] = "private-assignment"
        flags = initialize_capabilities(self.path.parent, explicit_entries=(entry,), now=NOW)
        self.assertTrue(flags[KINDS[1]])
        self.assertTrue(flags[KINDS[2]])
        self.assertEqual(run_path.read_bytes(), before)
        self.assertFalse((self.path.parent / "morning-prediction-context.json").exists())
        state = json.loads(self.store.db.execute("SELECT state_json FROM anchor_states").fetchone()[0])
        self.assertEqual(state["readinessSource"], "confirmed_private_anchor")
        self.assertIsNone(state["lastFixAt"])
        self.assertIsNone(state["insideAt"])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM anchor_events").fetchone()[0], 0)
        journal = Journal(self.path)
        journal.close()
        tomorrow = snapshot(self.path.parent, NOW + dt.timedelta(days=1))
        self.assertTrue(tomorrow["alertAvailability"][KINDS[1]])
        self.assertEqual(tomorrow["trips"]["toSchool"]["state"], "waiting")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM forecasts").fetchone()[0], 0)

    def test_config_only_readiness_rejects_wrong_binding_ambiguous_or_stale_run(self):
        self.completed_morning_run()
        entry = morning_plan()
        for binding in (None, "other-assignment"):
            entry["alerts"]["assignmentTargetHash"] = binding
            flags = initialize_capabilities(self.path.parent, explicit_entries=(entry,), now=NOW)
            self.assertFalse(flags[KINDS[1]])
        entry["alerts"]["assignmentTargetHash"] = "private-assignment"
        self.assertFalse(initialize_capabilities(self.path.parent, explicit_entries=(entry, entry), now=NOW)[KINDS[1]])
        entry["alerts"]["immediatelyPrecedesTarget"] = False
        self.assertFalse(initialize_capabilities(self.path.parent, explicit_entries=(entry,), now=NOW)[KINDS[1]])
        entry["alerts"]["immediatelyPrecedesTarget"] = True
        self.assertTrue(initialize_capabilities(self.path.parent, explicit_entries=(entry,), now=NOW)[KINDS[1]])
        journal = Journal(self.path)
        journal.close()
        self.assertFalse(snapshot(self.path.parent, NOW + dt.timedelta(days=8))["alertAvailability"][KINDS[1]])
        self.completed_morning_run(assignment="replacement-assignment")
        self.assertFalse(snapshot(self.path.parent, NOW)["alertAvailability"][KINDS[1]])

    def test_config_only_readiness_does_not_relax_live_event_identity_guards(self):
        self.completed_morning_run()
        entry = morning_plan()
        entry["alerts"]["assignmentTargetHash"] = "private-assignment"
        initialize_capabilities(self.path.parent, explicit_entries=(entry,), now=NOW)
        self.record(0, direction="toSchool", entries=(entry,), tripType="to_school", identityEvidenceState="mismatch")
        self.record(30, 40.003, direction="toSchool", entries=(entry,), tripType="to_school")
        self.assertEqual(self.record(60, 40.003, direction="toSchool", entries=(entry,), tripType="to_school"), [])
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=60)), [])

    def test_publisher_retries_until_ack_with_identical_canonical_payload(self):
        self.record(0, 40.0005)
        self.record(30, 40.0005)
        self.record(60, 40.0005)
        self.record(120, 40.002)
        event = self.record(150, 40.003)[0]
        config = {"endpoint": "https://bus-status.example.com/api/publish", "publisherSecret": "synthetic" * 5}
        with patch("stoptime.parent.snapshot", return_value={"synthetic": True}), patch("stoptime.parent.publish", side_effect=OSError("offline")) as relay:
            with self.assertRaises(OSError):
                publish_snapshot(config, self.path.parent, NOW + dt.timedelta(seconds=160))
            self.assertEqual(relay.call_args.args[1]["events"], [event])
        with patch("stoptime.parent.snapshot", return_value={"synthetic": True}), patch("stoptime.parent.publish", return_value=[event["id"]]) as relay:
            publish_snapshot(config, self.path.parent, NOW + dt.timedelta(seconds=180))
            self.assertEqual(relay.call_args.args[1]["events"], [event])
        self.assertEqual(self.store.pending_events(NOW + dt.timedelta(seconds=190)), [])

    def test_publisher_rejects_unknown_ack_and_never_renews_expired_event(self):
        config = {"endpoint": "https://bus-status.example.com/api/publish", "publisherSecret": "synthetic" * 5}
        event = {"id": "a"*64, "kind": KINDS[0], "observedAt": stamp(0), "expiresAt": stamp(120)}
        with patch("stoptime.parent.urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps({"acceptedEventIds": ["b"*64]}).encode()
            with self.assertRaises(OSError):
                publish(config, {"snapshot": {}, "events": [event]})
            response.read.return_value = json.dumps({"acceptedEventIds": [event["id"]]}).encode()
            self.assertEqual(publish(config, {"snapshot": {}, "events": [event]}), [event["id"]])
        self.record(0, 40.0005)
        self.record(30, 40.0005)
        self.record(60, 40.0005)
        self.record(120, 40.002)
        self.record(150, 40.003)
        with patch("stoptime.parent.snapshot", return_value={}), patch("stoptime.parent.publish", return_value=[]) as relay:
            publish_snapshot(config, self.path.parent, NOW + dt.timedelta(seconds=450))
            self.assertEqual(relay.call_args.args[1]["events"], [])


if __name__ == "__main__":
    unittest.main()

class PreviousStopDisplayTests(unittest.TestCase):
    setUp = AnchorEventTests.setUp
    tearDown = AnchorEventTests.tearDown
    record = AnchorEventTests.record
    def test_previous_stop_display_survives_notification_expiry(self):
        entries=[morning_plan()]
        self.record(0,direction='toSchool',entries=entries,tripType='to_school')
        self.record(30,direction='toSchool',entries=entries,tripType='to_school')
        def view(seconds,journey='private-journey'):
            return self.store.previous_stop_status(service_date=DAY,journey_id=journey,assignment_hash='private-assignment',now=NOW+dt.timedelta(seconds=seconds))
        self.assertEqual(view(30),{'state':'previous_stop_arrived','updatedAt':stamp(0)})
        self.record(60,40.003,direction='toSchool',entries=entries,tripType='to_school')
        self.record(90,40.004,direction='toSchool',entries=entries,tripType='to_school')
        self.assertEqual(view(600),{'state':'previous_stop_departed','updatedAt':stamp(60)})
        self.assertIsNone(view(600,'other-journey'))
        self.assertEqual(self.store.pending_events(NOW+dt.timedelta(seconds=600)),[])
