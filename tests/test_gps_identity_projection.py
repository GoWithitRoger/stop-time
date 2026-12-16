"""Synthetic regression coverage for GPS identity projection."""
import household_support  # noqa: F401
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import stoptime.dashboard as dashboard
from stoptime.journal import Journal


class GpsIdentityProjectionTests(unittest.TestCase):
    def test_latest_gps_fix_does_not_project_fresh_mismatch_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                journal.record_telemetry({
                    "observedAt": "2026-10-18T12:00:00Z",
                    "receivedAt": "2026-10-18T12:00:01Z",
                    "fixAt": "2026-10-18T12:00:00Z",
                    "serviceDate": "2026-10-18",
                    "direction": "fromSchool",
                    "journeyId": "synthetic-wrong-journey",
                    "targetEvent": "geofence",
                    "telemetryState": "fresh",
                    "identityEvidenceState": "mismatch",
                    "busLatitude": 40.1,
                    "busLongitude": -104.1,
                })

                result = journal.latest_gps_fix(
                    "fromSchool", service_date="2026-10-18"
                )

                self.assertIsNone(result)

                journal.record_telemetry({
                    "observedAt": "2026-10-18T12:01:00Z",
                    "receivedAt": "2026-10-18T12:01:01Z",
                    "fixAt": "2026-10-18T12:01:00Z",
                    "serviceDate": "2026-10-18",
                    "direction": "fromSchool",
                    "journeyId": "synthetic-matched-journey",
                    "targetEvent": "geofence",
                    "telemetryState": "fresh",
                    "identityEvidenceState": "matched",
                    "busLatitude": 40.2,
                    "busLongitude": -104.2,
                })
                matched = journal.latest_gps_fix(
                    "fromSchool", service_date="2026-10-18"
                )
                self.assertEqual(matched["journey_id"], "synthetic-matched-journey")
            finally:
                journal.close()

    def test_current_identity_rejects_latest_mismatched_observation_without_run(self):
        observation = {
            "direction": "fromSchool",
            "journey_id": "synthetic-wrong-journey",
            "telemetry_state": "fresh",
            "identity_evidence_state": "mismatch",
            "arrival_confirmed": False,
        }
        with patch.object(dashboard, "_run_state", return_value=None), \
             patch.object(Journal, "latest_received_observation", return_value=observation):
            result = dashboard._current_identity(
                Journal.__new__(Journal), Path("/unused"), "fromSchool", "2026-10-18"
            )

        self.assertIsNone(result)

        observation["identity_evidence_state"] = "matched"
        with patch.object(dashboard, "_run_state", return_value=None), \
             patch.object(Journal, "latest_received_observation", return_value=observation):
            matched = dashboard._current_identity(
                Journal.__new__(Journal), Path("/unused"), "fromSchool", "2026-10-18"
            )
        self.assertEqual(matched, {"journeyId": observation["journey_id"], "run": None})


if __name__ == "__main__":
    unittest.main()
