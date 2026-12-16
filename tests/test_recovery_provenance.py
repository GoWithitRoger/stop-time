import household_support  # noqa: F401
import datetime as dt
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import stoptime.tracker as tracker
import stoptime.vehicle_recovery as recovery


UTC = dt.timezone.utc


class FakeClient:
    email = "parent@example.test"

    def __init__(self, response, students=None):
        self.response = response
        self.live_calls = 0
        self.students = students if students is not None else [{
            "access": "granted", "student_id": "student-private-1",
            "display_name": "Jordan Student",
        }]

    def get_students(self):
        return self.students

    def get_live_bus(self, _student, _trip):
        self.live_calls += 1
        return self.response


class RecoveryProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.now = dt.datetime.now(UTC).replace(microsecond=0)
        self.student = {
            "access": "granted", "student_id": "student-private-1",
            "display_name": "Jordan Student",
        }
        self.trip = {
            "trip_id": "trip-private-1", "direction": "toSchool", "route_label": "R-7",
            "run_label": "RUN-2", "bus": {"bus_id": "vehicle-private-1",
                                                 "bus_label": "42"},
            "family_stop": {"latitude": 41.88, "longitude": -87.63, "scheduled_time": "07:30"},
            "school_stop": {"latitude": 41.90, "longitude": -87.65, "scheduled_time": "07:00"},
        }
        self.live = self._live(self.now - dt.timedelta(seconds=10))
        self.sample = tracker.build_sample(self.trip, self.live)
        self.sample["assignmentTargetHash"] = tracker.assignment_target_hash(self.trip)
        self.verified_at = dt.datetime.fromisoformat(self.sample["observedAt"])
        self.email = "parent@example.test"
        self.selector = "Jordan Student"

    def _live(self, fix_at):
        return {
            "latitude": 41.91, "longitude": -87.66,
            "reported_at": fix_at.isoformat(),
            "_vehicle_identity": {
                "state": "matched", "assigned_vehicle_id": "vehicle-private-1",
                "observed_vehicle_id": "vehicle-private-1",
            },
        }

    def save(self):
        self.assertTrue(recovery.save_verified_provenance(
            self.data_dir, self.student, self.trip, self.sample, self.verified_at,
            account_email=self.email, student_selector=self.selector,
        ))
        return recovery._record_path(self.data_dir, "toSchool")

    def test_historical_matched_sample_saves_private_scope_without_secret(self):
        path = self.save()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["direction"], "toSchool")
        self.assertEqual(record["student_id"], "student-private-1")
        self.assertEqual(record["bus_id"], "vehicle-private-1")
        self.assertNotIn("password", " ".join(record))
        loaded = recovery.load_verified_provenance(
            self.data_dir, "toSchool", self.student,
            account_email=self.email, student_selector=self.selector, now=self.now,
        )
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["verifiedAt"], self.verified_at.astimezone(UTC).isoformat(timespec="seconds"))

    def test_wrong_student_account_selector_and_direction_do_not_load(self):
        self.save()
        for changed in (
            {**self.student, "student_id": "another-student"},
            {**self.student, "access": "pending"},
        ):
            self.assertIsNone(recovery.load_verified_provenance(
                self.data_dir, "toSchool", changed, account_email=self.email,
                student_selector=self.selector, now=self.now,
            ))
        self.assertIsNone(recovery.load_verified_provenance(
            self.data_dir, "toSchool", self.student, account_email="other@example.test",
            student_selector=self.selector, now=self.now,
        ))
        self.assertIsNone(recovery.load_verified_provenance(
            self.data_dir, "toSchool", self.student, account_email=self.email,
            student_selector="another selector", now=self.now,
        ))
        self.assertIsNone(recovery.load_verified_provenance(
            self.data_dir, "fromSchool", self.student, account_email=self.email,
            student_selector=self.selector, now=self.now,
        ))

    def test_expired_old_and_future_verification_records_are_rejected(self):
        path = self.save()
        record = json.loads(path.read_text(encoding="utf-8"))
        record["verifiedAt"] = (self.now - dt.timedelta(days=8)).isoformat()
        record["expiresAt"] = (self.now - dt.timedelta(days=1)).isoformat()
        path.write_text(json.dumps(record), encoding="utf-8")
        path.chmod(0o600)
        self.assertIsNone(recovery.load_verified_provenance(
            self.data_dir, "toSchool", self.student, account_email=self.email,
            student_selector=self.selector, now=self.now,
        ))
        record["verifiedAt"] = (self.now + dt.timedelta(minutes=1)).isoformat()
        record["expiresAt"] = (self.now + dt.timedelta(days=1)).isoformat()
        path.write_text(json.dumps(record), encoding="utf-8")
        path.chmod(0o600)
        self.assertIsNone(recovery.load_verified_provenance(
            self.data_dir, "toSchool", self.student, account_email=self.email,
            student_selector=self.selector, now=self.now,
        ))

    def test_tampered_target_or_vehicle_breaks_assignment_scope_hash(self):
        path = self.save()
        original = json.loads(path.read_text(encoding="utf-8"))
        for field, value in (("bus_id", "different-vehicle"),
                             ("target", {"latitude": 41.89, "longitude": -87.63})):
            changed = dict(original)
            changed[field] = value
            path.write_text(json.dumps(changed), encoding="utf-8")
            path.chmod(0o600)
            self.assertIsNone(recovery.load_verified_provenance(
                self.data_dir, "toSchool", self.student, account_email=self.email,
                student_selector=self.selector, now=self.now,
            ))

    def test_stale_and_future_live_fixes_write_unavailable_markers(self):
        self.save()
        for fix, expected in (
            (self.now - dt.timedelta(seconds=181), "gps_not_fresh"),
            (self.now + dt.timedelta(minutes=2), "gps_not_fresh"),
        ):
            result = recovery.observe_prior_vehicle(
                self.data_dir, FakeClient(self._live(fix)), self.student, "toSchool",
                now=self.now, account_email=self.email, student_selector=self.selector,
            )
            self.assertIsNone(result)
            marker = recovery.read_recovery_marker(
                self.data_dir / "morning-vehicle-recovery.json", now=self.now,
            )
            self.assertEqual(marker["state"], "unavailable")
            self.assertEqual(marker["reason"], expected)

    def test_live_identity_conflict_invalidates_prior_vehicle(self):
        self.save()
        bad = self._live(self.now - dt.timedelta(seconds=10))
        bad["_vehicle_identity"]["state"] = "mismatch"
        result = recovery.observe_prior_vehicle(
            self.data_dir, FakeClient(bad), self.student, "toSchool", now=self.now,
            account_email=self.email, student_selector=self.selector,
        )
        self.assertIsNone(result)
        marker = recovery.read_recovery_marker(
            self.data_dir / "morning-vehicle-recovery.json", now=self.now,
        )
        self.assertEqual(marker["reason"], "vehicle_identity_unconfirmed")

    def test_revoked_or_changed_current_student_never_reuses_vehicle_gps(self):
        self.save()
        for students in (
            [],
            [{"access": "pending", "student_id": "student-private-1",
                "display_name": "Jordan Student"}],
            [{"access": "granted", "student_id": "changed-student",
              "display_name": "Jordan Student"}],
        ):
            client = FakeClient(self._live(self.now - dt.timedelta(seconds=10)), students=students)
            result = recovery.observe_prior_vehicle(
                self.data_dir, client, self.student, "toSchool", now=self.now,
                account_email=self.email, student_selector=self.selector,
            )
            self.assertIsNone(result)
            self.assertEqual(client.live_calls, 0)
            marker = recovery.read_recovery_marker(
                self.data_dir / "morning-vehicle-recovery.json", now=self.now,
            )
            self.assertEqual(marker["state"], "unavailable")
            self.assertEqual(marker["reason"], "authenticated_observation_failed")

    def test_fresh_policy_context_avoids_redundant_student_lookup(self):
        self.save()
        client = FakeClient(self._live(self.now - dt.timedelta(seconds=10)), students=[])
        result = recovery.observe_prior_vehicle(
            self.data_dir, client, self.student, "toSchool", now=self.now,
            account_email=self.email, student_selector=self.selector,
            current_context_fresh=True, write_projection=False,
        )
        self.assertIsNotNone(result)

    def test_restart_loads_provenance_and_returns_fresh_projection(self):
        self.save()
        new_process_client = FakeClient(self._live(self.now - dt.timedelta(seconds=10)))
        projection = recovery.observe_prior_vehicle(
            self.data_dir, new_process_client, self.student, "toSchool", now=self.now,
            account_email=self.email, student_selector=self.selector,
        )
        self.assertIsNotNone(projection)
        self.assertEqual(projection["state"], "fresh")
        self.assertFalse(projection["assignmentConfirmed"])
        self.assertEqual(projection["reason"], "assignment_unconfirmed")
        self.assertNotIn("vehicle-private-1", json.dumps(projection))
        self.assertNotIn("41.91", json.dumps(projection))
        self.assertEqual(recovery.read_projection(
            self.data_dir / "morning-vehicle-recovery.json", now=self.now,
        )["state"], "fresh")

    def test_current_assignment_conflict_and_marker_lifecycle(self):
        self.save()
        recovery.mark_assignment_pending(self.data_dir, "toSchool", now=self.now)
        marker = recovery.read_recovery_marker(
            self.data_dir / "morning-vehicle-recovery.json", now=self.now,
        )
        self.assertEqual(marker["reason"], "assignment_unconfirmed")
        trips = [{
            "direction": "toSchool", "bus": {"bus_id": "new-vehicle"},
            "family_stop": {"latitude": 41.88, "longitude": -87.63},
        }]
        result = recovery.observe_prior_vehicle(
            self.data_dir, FakeClient(self._live(self.now)), self.student, "toSchool",
            now=self.now, account_email=self.email, student_selector=self.selector,
            current_trips=trips,
        )
        self.assertIsNone(result)
        marker = recovery.read_recovery_marker(
            self.data_dir / "morning-vehicle-recovery.json", now=self.now,
        )
        self.assertEqual(marker["reason"], "assignment_changed")
        recovery.retire_projection(self.data_dir, "toSchool")
        self.assertFalse((self.data_dir / "morning-vehicle-recovery.json").exists())
        self.assertTrue(recovery._record_path(self.data_dir, "toSchool").exists())

    def test_policy_probe_selects_fresh_allowed_direction_without_writing(self):
        self.save()
        policy_path = self.data_dir / "recovery-policy.json"
        policy_path.write_text(json.dumps({
            "schemaVersion": 1, "mode": "automatic_vehicle_observation",
            "directions": ["toSchool", "fromSchool"],
        }), encoding="utf-8")
        policy_path.chmod(0o600)
        health_config = self.data_dir / "deployment-health.local.json"
        health_config.write_text(json.dumps({"email": self.email, "student": self.selector}),
                                 encoding="utf-8")
        health_config.chmod(0o600)
        client = FakeClient(self._live(self.now - dt.timedelta(seconds=10)))
        with mock.patch.object(recovery, "keychain_get_password", return_value="secret"), \
                mock.patch.object(recovery, "_recovery_account_context",
                                  return_value=(client, self.student, [])):
            result = recovery.probe_policy(policy_path, self.data_dir, health_config)
        self.assertEqual(result["direction"], "toSchool")
        self.assertEqual(result["gps"], "fresh")
        self.assertFalse(result["assignmentConfirmed"])
        self.assertTrue(result["authenticatedVehicleVerified"])
        self.assertFalse((self.data_dir / "morning-vehicle-recovery.json").exists())

    def test_policy_probe_distinguishes_verified_stale_gps_from_untrusted_gps(self):
        policy_path = self.data_dir / "recovery-policy.json"
        policy_path.write_text(json.dumps({
            "schemaVersion": 1, "mode": "automatic_vehicle_observation",
            "directions": ["toSchool"],
        }), encoding="utf-8")
        policy_path.chmod(0o600)
        health_config = self.data_dir / "deployment-health.local.json"
        health_config.write_text(json.dumps({"email": self.email, "student": self.selector}),
                                 encoding="utf-8")
        health_config.chmod(0o600)
        self.save()
        cases = (
            (self._live(self.now - dt.timedelta(seconds=181)), "stale", True),
            (self._live(self.now + dt.timedelta(minutes=2)), "unavailable", False),
            ({**self._live(self.now - dt.timedelta(seconds=10)), "latitude": "invalid"},
             "unavailable", False),
            ({**self._live(self.now - dt.timedelta(seconds=181)),
              "_vehicle_identity": {"state": "mismatch"}}, "unavailable", False),
        )
        for live, expected_gps, verified in cases:
            with self.subTest(expected_gps=expected_gps, verified=verified), \
                    mock.patch.object(recovery, "keychain_get_password", return_value="secret"), \
                    mock.patch.object(recovery, "_recovery_account_context",
                                      return_value=(FakeClient(live), self.student, [])):
                result = recovery.probe_policy(policy_path, self.data_dir, health_config)
            self.assertEqual(result["gps"], expected_gps)
            self.assertEqual(result["authenticatedVehicleVerified"], verified)
            self.assertFalse(result["healthy"])
            self.assertFalse(result["assignmentConfirmed"])
            self.assertEqual(result["direction"], "toSchool" if verified else None)
            self.assertFalse((self.data_dir / "morning-vehicle-recovery.json").exists())


if __name__ == "__main__":
    unittest.main()
