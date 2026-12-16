import household_support  # noqa: F401
import json
import stat
import tempfile
import unittest
from pathlib import Path

from stoptime.run_state import (
    CollectorLease,
    CollectorLeaseUnavailable,
    CollectorRunState,
    read_run_state,
)


class CollectorRunStateTests(unittest.TestCase):
    def test_zero_response_startup_timeout_preserves_original_clock_for_24_hours(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            started = CollectorRunState(path, now=lambda: "2026-09-03T06:20:00+00:00")
            started.start(service_date="2026-09-03", direction="toSchool",
                          assignment_target_hash="target", journey_id="startup")
            started.finish("startup_timeout")

            resumed = CollectorRunState(
                path, now=lambda: "2026-09-03T18:20:00+00:00",
                service_date="2026-09-03", direction="toSchool",
                assignment_target_hash="target",
            )
            resumed_id = resumed.start()
            after_resume = read_run_state(path)

            expired_path = Path(temp_dir) / "expired.json"
            expired_started = CollectorRunState(
                expired_path, now=lambda: "2026-09-03T06:20:00+00:00"
            )
            expired_started.start(service_date="2026-09-03", direction="toSchool",
                                  assignment_target_hash="target", journey_id="expired")
            expired_started.finish("startup_timeout")
            expired = CollectorRunState(
                expired_path, now=lambda: "2026-09-04T06:20:01+00:00",
                service_date="2026-09-03", direction="toSchool",
                assignment_target_hash="target",
            )
            expired_id = expired.start()

        self.assertEqual(resumed_id, "startup")
        self.assertEqual(after_resume["startedAt"], "2026-09-03T06:20:00+00:00")
        self.assertNotEqual(expired_id, "expired")

    def test_resumed_direct_traffic_budget_uses_new_cadence_without_resetting_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path, now=lambda: "2026-09-03T20:00:00+00:00")
            state.start(service_date="2026-09-03", direction="fromSchool",
                        assignment_target_hash="target", journey_id="journey")
            state.record_traffic_request(succeeded=True, request_at="2026-09-03T20:00:30+00:00")
            resumed = CollectorRunState(path, now=lambda: "2026-09-03T20:01:00+00:00",
                                        service_date="2026-09-03", direction="fromSchool",
                                        assignment_target_hash="target")
            self.assertEqual(resumed.start(), "journey")
            due = resumed.configure_direct_traffic_budget(interval_seconds=120, max_attempts=72)
            saved = read_run_state(path)["requestBudget"]
            self.assertEqual(due, "2026-09-03T20:02:30+00:00")
            self.assertEqual((saved["attempts"], saved["maxAttempts"]), (1, 72))

    def test_failed_and_interrupted_restart_preserve_journey_guards(self) -> None:
        for exit_reason in ("fatal_error", "interrupted"):
            with self.subTest(exit_reason=exit_reason), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "state.json"
                state = CollectorRunState(path, now=lambda: "2026-09-03T20:00:00+00:00")
                journey = state.start(
                    service_date="2026-09-03", direction="fromSchool",
                    assignment_target_hash="target", journey_id="journey",
                )
                state.record_traffic_request(
                    succeeded=True, request_at="2026-09-03T20:00:30+00:00"
                )
                state.set_issuance_state({"lastOpportunityKey": "demand:journey"})
                if exit_reason == "fatal_error":
                    state.fail()
                else:
                    state.finish("interrupted")
                resumed = CollectorRunState(
                    path, now=lambda: "2026-09-03T20:15:00+00:00",
                    service_date="2026-09-03", direction="fromSchool",
                    assignment_target_hash="target",
                )
                resumed_journey = resumed.start()
                saved = read_run_state(path)

                self.assertEqual(resumed_journey, journey)
                self.assertEqual(saved["phase"], "starting")
                self.assertIsNone(saved["exitReason"])
                self.assertEqual(saved["requestBudget"]["attempts"], 1)
                self.assertEqual(saved["issuanceState"], {"lastOpportunityKey": "demand:journey"})

    def test_exact_identity_resumes_and_changed_identity_starts_new_journey(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(
                path, now=lambda: "2026-09-03T06:20:00+00:00"
            )
            first = state.start(
                service_date="2026-09-03", direction="toSchool",
                assignment_target_hash="target-a", journey_id="journey-a",
            )
            resumed = CollectorRunState(
                path, now=lambda: "2026-09-03T06:20:30+00:00",
                service_date="2026-09-03", direction="toSchool",
                assignment_target_hash="target-a",
            ).start()
            changed = CollectorRunState(
                path, now=lambda: "2026-09-03T06:20:31+00:00",
                service_date="2026-09-03", direction="toSchool",
                assignment_target_hash="target-b",
            ).start()

        self.assertEqual(first, "journey-a")
        self.assertEqual(resumed, first)
        self.assertNotEqual(changed, first)

    def test_same_journey_reset_preserves_budget_backoff_and_crossing_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path)
            state.start(service_date="2026-09-03", direction="fromSchool", assignment_target_hash="target")
            for index in range(20):
                state.record_traffic_request(
                    succeeded=False,
                    request_at=f"2026-09-03T06:{20 + index // 60:02d}:{index % 60:02d}+00:00",
                )
            state.set_threshold_state({"confirmed": [10]})
            state.set_issuance_state({"lastOpportunityKey": "demand:j"})
            before = read_run_state(path)
            state.reset_prediction_state("identity_mismatch")
            quarantined = read_run_state(path)
            state.set_prediction("eligible", "identity_recovered")
            saved = read_run_state(path)

            new_journey = CollectorRunState(
                path, service_date="2026-09-03", direction="fromSchool",
                assignment_target_hash="new-target",
            )
            new_id = new_journey.start()
            new_saved = read_run_state(path)

        self.assertEqual(quarantined["predictionState"], "blocked")
        self.assertEqual(saved["predictionState"], "eligible")
        self.assertEqual(saved["trafficRequests"], before["trafficRequests"])
        self.assertEqual(saved["trafficConsecutiveFailures"], before["trafficConsecutiveFailures"])
        self.assertEqual(saved["trafficNextAllowedAt"], before["trafficNextAllowedAt"])
        self.assertEqual(saved["requestBudget"]["attempts"], 20)
        self.assertEqual(saved["requestBudget"]["consecutiveFailures"], 20)
        self.assertEqual(saved["requestBudget"]["lastAttemptAt"], before["requestBudget"]["lastAttemptAt"])
        self.assertEqual(saved["requestBudget"]["nextAllowedAt"], before["requestBudget"]["nextAllowedAt"])
        self.assertEqual(saved["thresholdState"], {"confirmed": [10]})
        self.assertEqual(saved["issuanceState"], {"lastOpportunityKey": "demand:j"})
        self.assertNotEqual(new_id, saved["journeyId"])
        self.assertEqual(new_saved["requestBudget"]["attempts"], 0)
        self.assertIsNone(new_saved["requestBudget"]["lastAttemptAt"])
        self.assertEqual(new_saved["thresholdState"], {})
        self.assertEqual(new_saved["issuanceState"], {})

    def test_failure_backoff_and_arrival_latch_survive_crash_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(
                path, now=lambda: "2026-09-03T06:20:00+00:00"
            )
            state.start(
                service_date="2026-09-03", direction="fromSchool",
                assignment_target_hash="target", journey_id="journey",
            )
            state.record_traffic_request(
                succeeded=False, request_at="2026-09-03T06:20:00+00:00"
            )
            state.record_arrival_confirmation()
            reloaded = CollectorRunState(path)
            snapshot = reloaded.current_state()

        self.assertIsNotNone(snapshot)
        self.assertTrue(snapshot["arrivalConfirmed"])
        self.assertEqual(snapshot["requestBudget"]["attempts"], 1)
        self.assertEqual(snapshot["requestBudget"]["consecutiveFailures"], 1)
        self.assertEqual(snapshot["requestBudget"]["lastAttemptAt"], "2026-09-03T06:20:00+00:00")
        self.assertEqual(snapshot["requestBudget"]["nextAllowedAt"], "2026-09-03T06:26:00+00:00")

    def test_adopt_active_is_read_only_and_requires_five_minute_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path, now=lambda: "2026-09-03T06:20:00+00:00")
            state.start(service_date="2026-09-03", direction="fromSchool", assignment_target_hash="target", journey_id="journey")
            before = read_run_state(path)
            adopter = CollectorRunState(path, now=lambda: "2026-09-03T06:21:00+00:00")
            adopted = adopter.adopt_active(service_date="2026-09-03", direction="fromSchool", assignment_target_hash="target")
            after = read_run_state(path)
            stale = CollectorRunState(path, now=lambda: "2026-09-03T06:25:01+00:00").adopt_active(
                service_date="2026-09-03", direction="fromSchool", assignment_target_hash="target"
            )

        self.assertEqual(adopted, "journey")
        self.assertEqual(before, after)
        self.assertIsNone(stale)

    def test_records_operational_counts_without_route_or_account_data(self) -> None:
        timestamps = iter(
            (
                "2026-09-03T06:20:00-05:00",
                "2026-09-03T06:20:30-05:00",
                "2026-09-03T06:21:00-05:00",
                "2026-09-03T06:21:30-05:00",
                "2026-09-03T07:58:00-05:00",
                "2026-09-03T07:58:15-05:00",
                "2026-09-03T07:58:30-05:00",
                "2026-09-03T07:58:45-05:00",
                "2026-09-03T07:59:00-05:00",
                "2026-09-03T07:59:15-05:00",
            )
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "morning-state.json"
            state = CollectorRunState(path, now=lambda: next(timestamps))
            state.start()
            state.record_transient_failure("startup")
            state.record_api_response(has_live=False)
            state.record_api_response(has_live=True)
            state.record_sample(arrival_confirmed=True)
            state.record_notification(delivered=True)
            state.record_notification(delivered=False)
            state.record_traffic_request(succeeded=True)
            state.record_traffic_request(succeeded=False)
            state.finish("arrival_confirmed")

            saved = read_run_state(path)
            mode = stat.S_IMODE(path.stat().st_mode)

        rendered = json.dumps(saved)
        self.assertEqual(mode, 0o600)
        self.assertEqual(saved["phase"], "completed")
        self.assertEqual(saved["transientFailures"], 1)
        self.assertEqual(saved["apiResponses"], 2)
        self.assertEqual(saved["noLiveResponses"], 1)
        self.assertEqual(saved["liveGpsResponses"], 1)
        self.assertEqual(saved["samplesLogged"], 1)
        self.assertEqual(saved["notificationsAttempted"], 2)
        self.assertEqual(saved["notificationsDelivered"], 1)
        self.assertEqual(saved["trafficRequests"], 2)
        self.assertEqual(saved["trafficResponses"], 1)
        self.assertTrue(saved["arrivalConfirmed"])
        for forbidden in ("email", "student", "route", "vehicle", "latitude", "longitude"):
            self.assertNotIn(forbidden, rendered.casefold())

    def test_failure_before_start_does_not_create_a_state_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path)
            state.fail()
            self.assertFalse(path.exists())

    def test_route_stage_state_survives_same_identity_restart_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path, now=lambda: "2026-09-03T06:20:00+00:00")
            state.start(service_date="2026-09-03", direction="fromSchool", assignment_target_hash="target", journey_id="j")
            state.set_route_stage_state({
                "identityHash": "opaque", "modelVersion": "route-stage-v1",
                "stage": "at_preceding_stop", "stopKey": "stop-1",
                "outsideFixCount": 1, "insideFixCount": 2,
            })
            resumed = CollectorRunState(path, now=lambda: "2026-09-03T06:20:30+00:00", service_date="2026-09-03", direction="fromSchool", assignment_target_hash="target")
            self.assertEqual(resumed.start(), "j")
            self.assertEqual(resumed.route_stage_state()["stage"], "at_preceding_stop")
            changed = CollectorRunState(path, now=lambda: "2026-09-03T06:20:31+00:00", service_date="2026-09-03", direction="fromSchool", assignment_target_hash="other")
            changed.start()
            self.assertEqual(changed.route_stage_state(), {})

    def test_accepts_specific_incomplete_collection_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            for reason in ("no_live_gps", "arrival_unconfirmed"):
                path = Path(temp_dir) / f"{reason}.json"
                state = CollectorRunState(path)
                state.start()
                state.finish(reason)

                saved = read_run_state(path)

                self.assertEqual(saved["phase"], "timed_out")
                self.assertEqual(saved["exitReason"], reason)

    def test_reader_rejects_unknown_fields_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            path.write_text('{"phase":"tracking","email":"private@example.test"}', encoding="utf-8")
            path.chmod(0o600)
            self.assertIsNone(read_run_state(path))
            path.write_text("not-json", encoding="utf-8")
            self.assertIsNone(read_run_state(path))

    def test_reader_rejects_legacy_version_one_state_for_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path)
            state.start()
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["version"] = 1
            path.write_text(json.dumps(raw), encoding="utf-8")
            path.chmod(0o600)

            saved = read_run_state(path)

        self.assertIsNone(saved)

    def test_reader_rejects_legacy_version_two_state_for_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path)
            state.start()
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["version"] = 2
            path.write_text(json.dumps(raw), encoding="utf-8")
            path.chmod(0o600)

            saved = read_run_state(path)

        self.assertIsNone(saved)

    def test_reader_rejects_more_deliveries_than_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path)
            state.start()
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["notificationsAttempted"] = 0
            raw["notificationsDelivered"] = 1
            path.write_text(json.dumps(raw), encoding="utf-8")
            path.chmod(0o600)

            self.assertIsNone(read_run_state(path))

    def test_reader_rejects_more_traffic_responses_than_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            state = CollectorRunState(path)
            state.start()
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["trafficRequests"] = 0
            raw["trafficResponses"] = 1
            path.write_text(json.dumps(raw), encoding="utf-8")
            path.chmod(0o600)

            self.assertIsNone(read_run_state(path))

    def test_collector_lease_is_private_and_rejects_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "morning-state.json"
            first = CollectorLease(state_path)
            second = CollectorLease(state_path)
            first.acquire()
            try:
                self.assertEqual(first.path.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(CollectorLeaseUnavailable):
                    second.acquire()
            finally:
                first.release()

            second.acquire()
            second.release()


if __name__ == "__main__":
    unittest.main()
