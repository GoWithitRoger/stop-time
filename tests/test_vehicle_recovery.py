import household_support  # noqa: F401
import datetime as dt
import json
import tempfile
import types
import unittest
from unittest import mock
from pathlib import Path
from zoneinfo import ZoneInfo

import stoptime.vehicle_recovery as recovery
from stoptime.errors import DataSourceError, StopTimeError


UTC = dt.timezone.utc
CHICAGO = ZoneInfo("America/Chicago")


def make_config(now=None):
    now = now or dt.datetime.now(UTC)
    local = now.astimezone(CHICAGO)
    return {
        "schemaVersion": 1,
        "serviceDate": local.date().isoformat(),
        "direction": "toSchool",
        "expiresAt": (local.replace(hour=23, minute=59, second=59, microsecond=0)).isoformat(),
        "email": "parent@example.test",
        "student": "approved-student-selector",
        "passwordFile": "/tmp/recovery-password",
        "bus_id": "private-vehicle-id",
        "verifiedAt": (now - dt.timedelta(hours=1)).isoformat(),
        "scopeHash": "opaque-prior-assignment-scope",
        "target": {"latitude": 41.88, "longitude": -87.63},
    }


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.student_seen = None

    def get_live_bus(self, student, trip):
        self.student_seen = student
        self.trip_seen = trip
        return self.response


class VehicleRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = dt.datetime.now(UTC)
        self.config = make_config(self.now)

    def test_current_matched_fix_is_projected_without_identifiers(self):
        fix = self.now - dt.timedelta(seconds=20)
        live = {
            "latitude": 41.90,
            "longitude": -87.65,
            "reported_at": fix.isoformat(),
            "_vehicle_identity": {"state": "matched", "observed_vehicle_id": "private-vehicle-id"},
        }
        client = FakeClient(live)
        approved_student = {"access": "granted", "student_id": "private-student-id"}

        def context_loader(email, password, selector, *, debug):
            self.assertEqual((email, password, selector),
                             ("parent@example.test", "secret", "approved-student-selector"))
            return client, approved_student, []  # current trip discovery is empty

        with mock.patch.object(recovery, "read_password_file", return_value="secret"):
            result = recovery.observe(self.config, now=self.now, context_loader=context_loader)
        self.assertEqual(result["state"], "fresh")
        self.assertFalse(result["assignmentConfirmed"])
        self.assertEqual(result["reason"], "assignment_unconfirmed")
        self.assertEqual(client.student_seen, approved_student)
        self.assertEqual(client.trip_seen["bus"]["bus_id"], "private-vehicle-id")
        encoded = json.dumps(result)
        self.assertNotIn("private-vehicle-id", encoded)
        self.assertNotIn("private-student-id", encoded)
        self.assertNotIn("busLatitude", result)
        self.assertNotIn("busLongitude", result)
        self.assertNotIn("latitude", result)
        self.assertNotIn("longitude", result)

    def test_wrong_day_and_old_verification_are_rejected(self):
        tomorrow = dt.date.fromisoformat(self.config["serviceDate"]) + dt.timedelta(days=1)
        wrong_day = dict(self.config, serviceDate=tomorrow.isoformat())
        with self.assertRaisesRegex(recovery.RecoveryError, "wrong_service_date"):
            recovery.validate_config(wrong_day, now=self.now)
        stale = dict(self.config, verifiedAt=(self.now - dt.timedelta(days=8)).isoformat())
        with self.assertRaisesRegex(recovery.RecoveryError, "stale_verification"):
            recovery.validate_config(stale, now=self.now)

    def test_stale_fix_and_vehicle_mismatch_are_unavailable(self):
        client = FakeClient({
            "latitude": 41.90, "longitude": -87.65,
            "reported_at": (self.now - dt.timedelta(seconds=181)).isoformat(),
            "_vehicle_identity": {"state": "matched"},
        })
        with mock.patch.object(recovery, "read_password_file", return_value="secret"):
            stale = recovery.observe(
                self.config, now=self.now,
                context_loader=lambda *_args, **_kwargs: (client, {"access": "granted"}, []),
            )
            client.response["reported_at"] = self.now.isoformat()
            client.response["_vehicle_identity"]["state"] = "mismatch"
            mismatch = recovery.observe(
                self.config, now=self.now,
                context_loader=lambda *_args, **_kwargs: (client, {"access": "granted"}, []),
            )
        self.assertEqual(stale["state"], "unavailable")
        self.assertEqual(stale["reason"], "gps_not_fresh")
        self.assertIsNone(stale["straightLineMiles"])
        self.assertEqual(mismatch["state"], "unavailable")
        self.assertEqual(mismatch["reason"], "vehicle_identity_unconfirmed")

    def test_current_student_revocation_and_auth_failure_are_unavailable(self):
        with mock.patch.object(recovery, "read_password_file", return_value="secret"):
            revoked = recovery.observe(
                self.config, now=self.now,
                context_loader=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    StopTimeError("no approved students")),
            )
        self.assertEqual(revoked["state"], "unavailable")
        self.assertEqual(revoked["reason"], "authenticated_observation_failed")

    def test_retryable_trip_discovery_failure_keeps_authenticated_vehicle_recovery(self):
        live = {
            "latitude": 41.90, "longitude": -87.65,
            "reported_at": (self.now - dt.timedelta(seconds=20)).isoformat(),
            "_vehicle_identity": {"state": "matched"},
        }

        class DiscoveryUnavailableClient(FakeClient):
            def sign_in(self):
                pass

            def get_students(self):
                return [{"access": "granted", "student_id": "approved-student-selector"}]

            def get_trips(self, _student):
                raise DataSourceError("transient trips outage", 503)

        client = DiscoveryUnavailableClient(live)
        with mock.patch.object(recovery, "read_password_file", return_value="secret"), \
                mock.patch.object(recovery, "load_data_source", return_value=client):
            result = recovery.observe(self.config, now=self.now)
        self.assertEqual(result["state"], "fresh")
        self.assertFalse(result["assignmentConfirmed"])

    def test_nonretryable_trip_discovery_failure_is_not_ignored(self):
        class ForbiddenTripsClient:
            def sign_in(self):
                pass

            def get_students(self):
                return [{"access": "granted", "student_id": "approved-student-selector"}]

            def get_trips(self, _student):
                raise DataSourceError("forbidden", 403)

        with mock.patch.object(recovery, "load_data_source", return_value=ForbiddenTripsClient()):
            with self.assertRaises(DataSourceError):
                recovery._recovery_account_context("parent@example.test", "secret",
                                                   "approved-student-selector")

    def test_real_clock_after_slow_request_rejects_stale_and_expired_fixes(self):
        real_datetime = dt.datetime
        start = real_datetime.now(UTC)
        real_module = recovery.dt

        def observe_after(delay_seconds, *, expires_after=None):
            class Clock(real_datetime):
                calls = 0

                @classmethod
                def now(cls, tz=None):
                    cls.calls += 1
                    offset = delay_seconds if cls.calls >= 3 else 0
                    value = start + dt.timedelta(seconds=offset)
                    return value.astimezone(tz) if tz else value.replace(tzinfo=None)

            recovery.dt = types.SimpleNamespace(
                datetime=Clock, date=dt.date, timezone=dt.timezone, timedelta=dt.timedelta,
            )
            config = make_config(start)
            if expires_after is not None:
                config["expiresAt"] = (start + dt.timedelta(seconds=expires_after)).isoformat()
            client = FakeClient({
                "latitude": 41.90, "longitude": -87.65,
                "reported_at": (real_datetime.now(UTC) - dt.timedelta(seconds=20)).isoformat(),
                "_vehicle_identity": {"state": "matched"},
            })
            try:
                with mock.patch.object(recovery, "read_password_file", return_value="secret"):
                    return recovery.observe(
                        config,
                        context_loader=lambda *_args, **_kwargs: (client, {"access": "granted"}, []),
                    )
            finally:
                recovery.dt = real_module

        slow = observe_after(181)
        self.assertEqual(slow["reason"], "gps_not_fresh")
        expiring = observe_after(61, expires_after=60)
        self.assertEqual(expiring["reason"], "expired_config")

    def test_nonempty_current_assignment_is_checked_without_confirming_scope(self):
        live = {
            "latitude": 41.90, "longitude": -87.65,
            "reported_at": (self.now - dt.timedelta(seconds=15)).isoformat(),
            "_vehicle_identity": {"state": "matched"},
        }
        client = FakeClient(live)
        current_trip = {
            "direction": "toSchool", "bus": {"bus_id": "private-vehicle-id"},
            "family_stop": {"latitude": 41.88, "longitude": -87.63},
        }
        context = lambda trips: lambda *_args, **_kwargs: (client, {"access": "granted"}, trips)
        with mock.patch.object(recovery, "read_password_file", return_value="secret"):
            same_assignment = recovery.observe(self.config, now=self.now, context_loader=context([current_trip]))
            current_trip["bus"]["bus_id"] = "a-different-current-vehicle"
            changed_vehicle = recovery.observe(self.config, now=self.now, context_loader=context([current_trip]))
            current_trip["bus"]["bus_id"] = "private-vehicle-id"
            current_trip["family_stop"]["latitude"] = 41.89
            changed_target = recovery.observe(self.config, now=self.now, context_loader=context([current_trip]))
        self.assertEqual(same_assignment["state"], "fresh")
        self.assertFalse(same_assignment["assignmentConfirmed"])
        self.assertEqual(changed_vehicle["reason"], "assignment_changed")
        self.assertEqual(changed_target["reason"], "assignment_changed")

    def test_projection_reader_rejects_expired_or_stale_data_and_accepts_fresh(self):
        fix = self.now - dt.timedelta(seconds=25)
        projection = {
            "schemaVersion": 1, "serviceDate": self.now.astimezone(CHICAGO).date().isoformat(),
            "direction": "toSchool", "mode": "verified_vehicle_recovery",
            "assignmentConfirmed": False, "assignmentVerifiedAt": self.config["verifiedAt"],
            "updatedAt": self.now.isoformat(), "sourceFixAt": fix.isoformat(),
            "expiresAt": (fix + dt.timedelta(seconds=180)).isoformat(),
            "gpsAgeSeconds": 25.0, "straightLineMiles": 2.1,
            "state": "fresh", "reason": "assignment_unconfirmed",
        }
        path = Path(self.temp.name) / "projection.json"
        path.write_text(json.dumps(projection), encoding="utf-8")
        path.chmod(0o600)
        self.assertEqual(recovery.read_projection(path, now=self.now)["state"], "fresh")
        with self.assertRaisesRegex(recovery.RecoveryError, "projection_unavailable"):
            recovery.read_projection(path, now=fix + dt.timedelta(seconds=181))
        projection["gpsAgeSeconds"] = True
        path.write_text(json.dumps(projection), encoding="utf-8")
        with self.assertRaisesRegex(recovery.RecoveryError, "invalid_projection"):
            recovery.read_projection(path, now=self.now)
        projection["gpsAgeSeconds"] = 25.0
        projection["expiresAt"] = (fix + dt.timedelta(seconds=181)).isoformat()
        path.write_text(json.dumps(projection), encoding="utf-8")
        with self.assertRaisesRegex(recovery.RecoveryError, "projection_unavailable"):
            recovery.read_projection(path, now=self.now)
        projection["expiresAt"] = (fix + dt.timedelta(seconds=180)).isoformat()
        projection["assignmentConfirmed"] = True
        path.write_text(json.dumps(projection), encoding="utf-8")
        with self.assertRaisesRegex(recovery.RecoveryError, "invalid_projection"):
            recovery.read_projection(path, now=self.now)

    def test_output_is_atomically_private(self):
        output = Path(self.temp.name) / "subdir" / "projection.json"
        projection = recovery._unavailable(recovery.validate_config(self.config, now=self.now), self.now,
                                           "vehicle_identity_unconfirmed")
        recovery._atomic_private_json(output, projection)
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(recovery.RecoveryError, "projection_unavailable"):
            recovery.read_projection(output, now=self.now)


if __name__ == "__main__":
    unittest.main()
