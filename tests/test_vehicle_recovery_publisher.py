import household_support  # noqa: F401
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stoptime.parent import _apply_recovery_marker, _finish_snapshot, iso, publish_snapshot, snapshot
from stoptime.vehicle_recovery import retire_projection

NOW = dt.datetime(2026, 9, 30, 21, 0, tzinfo=dt.timezone.utc)


def projection(now=NOW, *, service_date="2026-09-30", direction="fromSchool"):
    fix = now - dt.timedelta(seconds=10)
    return {
        "schemaVersion": 1, "serviceDate": service_date, "direction": direction,
        "mode": "verified_vehicle_recovery", "assignmentConfirmed": False,
        "assignmentVerifiedAt": iso(now - dt.timedelta(hours=1)),
        "updatedAt": iso(now), "sourceFixAt": iso(fix),
        "expiresAt": iso(fix + dt.timedelta(seconds=180)),
        "gpsAgeSeconds": 10.0, "straightLineMiles": 2.3,
        "state": "fresh", "reason": "assignment_unconfirmed",
    }


def write_projection(directory, value):
    path = Path(directory) / "afternoon-vehicle-recovery.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def eta_trip(state="live"):
    return {"state": state, "updatedAt": iso(NOW - dt.timedelta(minutes=1)),
            "expiresAt": iso(NOW + dt.timedelta(minutes=5)),
            "arrival": {"pointAt": iso(NOW + dt.timedelta(minutes=4)),
                        "lowAt": iso(NOW + dt.timedelta(minutes=3)),
                        "highAt": iso(NOW + dt.timedelta(minutes=6))},
            "assumedDepartureAt": None, "basis": "movement_history",
            "notice": None, "collectorHealth": {"state": "healthy"},
            "morningStatus": {"state": "pickup_departed"}}


class VehicleRecoveryPublisherTests(unittest.TestCase):
    def test_snapshot_attaches_only_separate_sanitized_fresh_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            write_projection(directory, projection())
            result = snapshot(Path(directory), NOW)
            self.assertEqual(result["vehicleObservation"]["reason"], "assignment_unconfirmed")
            self.assertNotIn("bus_id", json.dumps(result))
            self.assertNotIn("latitude", json.dumps(result))
            self.assertIsNone(result["trips"]["fromSchool"]["arrival"])

    def test_projection_written_during_build_uses_same_final_snapshot_clock(self):
        with tempfile.TemporaryDirectory() as directory:
            completed = NOW + dt.timedelta(seconds=30)
            current_projection = projection(completed)
            write_projection(directory, current_projection)
            value = {"schemaVersion": 1, "generatedAt": iso(NOW),
                     "serviceDate": "2026-09-30", "selectedDirection": "fromSchool",
                     "trips": {"fromSchool": {"state": "waiting", "arrival": None}}}
            result = _finish_snapshot(value, Path(directory), NOW, False,
                                     completed_at=completed)
            self.assertEqual(result["generatedAt"], iso(completed))
            self.assertEqual(result["vehicleObservation"], current_projection)
            self.assertLessEqual(result["vehicleObservation"]["updatedAt"], result["generatedAt"])

    def test_unconfirmed_fresh_observation_never_becomes_eta(self):
        with tempfile.TemporaryDirectory() as directory:
            write_projection(directory, projection())
            result = snapshot(Path(directory), NOW)
            self.assertNotIn("arrival", result["vehicleObservation"])
            self.assertIsNone(result["trips"]["fromSchool"]["arrival"])

    def test_only_revalidated_matching_fresh_projection_can_bypass_selected_error(self):
        base = {"schemaVersion": 1, "generatedAt": iso(NOW), "serviceDate": "2026-09-30",
                "selectedDirection": "fromSchool", "trips": {"fromSchool": {"state": "error"}}}

        class Store:
            def __init__(self, *args, **kwargs): pass
            def pending_events(self, now): return []
            def close(self): pass

        with tempfile.TemporaryDirectory() as directory:
            valid = projection()
            write_projection(directory, valid)
            accepted = []
            with patch("stoptime.parent.AnchorEventStore", Store), \
                    patch("stoptime.parent._write_publisher_state"), \
                    patch("stoptime.parent.snapshot", return_value={**base, "vehicleObservation": valid}), \
                    patch("stoptime.parent.publish", side_effect=lambda _c, payload: accepted.append(payload) or []):
                publish_snapshot({}, Path(directory), NOW)
            self.assertEqual(len(accepted), 1)

            for invalid in (None, {**valid, "serviceDate": "2026-09-29"},
                            {**valid, "sourceFixAt": iso(NOW - dt.timedelta(minutes=4))}):
                accepted.clear()
                if invalid is None:
                    (Path(directory) / "afternoon-vehicle-recovery.json").unlink()
                else:
                    write_projection(directory, invalid)
                with patch("stoptime.parent.AnchorEventStore", Store), \
                        patch("stoptime.parent._write_publisher_state"), \
                        patch("stoptime.parent.snapshot", return_value={**base, "vehicleObservation": valid}), \
                        patch("stoptime.parent.publish", side_effect=lambda _c, payload: accepted.append(payload) or []):
                    with self.assertRaises(Exception):
                        publish_snapshot({}, Path(directory), NOW)
                self.assertEqual(accepted, [])

    def test_untrusted_extra_observation_cannot_bypass_error(self):
        base = {"schemaVersion": 1, "generatedAt": iso(NOW), "serviceDate": "2026-09-30",
                "selectedDirection": "fromSchool", "trips": {"fromSchool": {"state": "error"}},
                "vehicleObservation": projection()}
        with tempfile.TemporaryDirectory() as directory:
            class Store:
                def __init__(self, *args, **kwargs): pass
                def pending_events(self, now): return []
                def close(self): pass
            with patch("stoptime.parent.AnchorEventStore", Store), \
                    patch("stoptime.parent._write_publisher_state"), \
                    patch("stoptime.parent.snapshot", return_value=base), \
                    patch("stoptime.parent.publish") as transport:
                with self.assertRaises(Exception):
                    publish_snapshot({}, Path(directory), NOW)
            transport.assert_not_called()

    def test_active_fresh_recovery_withholds_retained_eta_but_keeps_real_status(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = projection()
            write_projection(directory, marker)
            value = {"selectedDirection": "fromSchool", "trips": {"fromSchool": eta_trip()}}
            _apply_recovery_marker(value, Path(directory), NOW)
            trip = value["trips"]["fromSchool"]
            self.assertIsNone(trip["arrival"])
            self.assertEqual(trip["state"], "unavailable")
            self.assertEqual(trip["notice"], "source_unavailable")
            self.assertEqual(trip["collectorHealth"], {"state": "healthy"})
            self.assertEqual(trip["morningStatus"], {"state": "pickup_departed"})

    def test_unavailable_stale_gps_marker_still_withholds_old_eta(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = projection()
            marker.update(state="unavailable", reason="gps_not_fresh", sourceFixAt=None,
                          expiresAt=iso(NOW + dt.timedelta(minutes=2)),
                          gpsAgeSeconds=None, straightLineMiles=None)
            write_projection(directory, marker)
            value = {"selectedDirection": "fromSchool", "trips": {"fromSchool": eta_trip("stale")}}
            _apply_recovery_marker(value, Path(directory), NOW)
            self.assertIsNone(value["trips"]["fromSchool"]["arrival"])

    def test_retired_marker_restores_estimate_and_confirmed_outcomes_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            write_projection(directory, projection())
            value = {"selectedDirection": "fromSchool", "trips": {"fromSchool": eta_trip()}}
            _apply_recovery_marker(value, Path(directory), NOW)
            self.assertIsNone(value["trips"]["fromSchool"]["arrival"])
            retire_projection(directory, "fromSchool")
            normal = {"selectedDirection": "fromSchool", "trips": {"fromSchool": eta_trip()}}
            _apply_recovery_marker(normal, Path(directory), NOW)
            self.assertIsNotNone(normal["trips"]["fromSchool"]["arrival"])
            for state in ("arrived", "no_service"):
                preserved = {"selectedDirection": "fromSchool", "trips": {"fromSchool": eta_trip(state)}}
                _apply_recovery_marker(preserved, Path(directory), NOW)
                self.assertEqual(preserved["trips"]["fromSchool"]["state"], state)

    def test_malformed_or_wrong_day_marker_does_not_trigger_suppression(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = projection(service_date="2026-09-29")
            write_projection(directory, marker)
            wrong_day = {"selectedDirection": "fromSchool", "trips": {"fromSchool": eta_trip()}}
            _apply_recovery_marker(wrong_day, Path(directory), NOW)
            self.assertIsNotNone(wrong_day["trips"]["fromSchool"]["arrival"])
            marker = projection()
            marker["unexpected"] = True
            write_projection(directory, marker)
            malformed = {"selectedDirection": "fromSchool", "trips": {"fromSchool": eta_trip()}}
            _apply_recovery_marker(malformed, Path(directory), NOW)
            self.assertIsNotNone(malformed["trips"]["fromSchool"]["arrival"])


if __name__ == "__main__":
    unittest.main()
