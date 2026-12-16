import household_support  # noqa: F401
import json
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from stoptime.calibration import (
    DailyCalibrator,
    classify_lifecycle,
    wilson_lower_bound,
)


def row(day, journey, *, actual=10.0, baseline=10.0, evidence=None, target="synthetic", baseline_width=None):
    result = {
        "serviceDate": day,
        "journeyId": journey,
        "direction": "fromSchool",
        "targetEvent": "geofence",
        "targetIdentity": target,
        "evidenceAt": evidence or f"{day}T15:00:00Z",
        "actualMinutes": actual,
        "baselinePrediction": baseline,
    }
    if baseline_width is not None:
        result.update({
            "baselineIntervalWidth": baseline_width,
            "baselineIntervalMethod": "synthetic_noninferior_history",
            "baselineIntervalEligible": True,
        })
    return result


class CalibrationTests(unittest.TestCase):
    def test_legacy_journal_forecasts_use_unique_recorded_target_scope(self):
        class SyntheticJournal:
            def __init__(self):
                self._db = sqlite3.connect(":memory:")
                self._db.row_factory = sqlite3.Row
                self._db.execute(
                    "CREATE TABLE forecasts (issued_at TEXT, estimate_minutes REAL, journey_id TEXT, service_date TEXT, direction TEXT, target_event TEXT, provenance_json TEXT, record_kind TEXT)"
                )

            def _effective_outcomes(self):
                return [{
                    "identity_evidence_state": "matched",
                    "actual_at": "2026-09-02T15:12:00+00:00",
                    "journey_id": "same-journey",
                    "service_date": "2026-09-02",
                    "direction": "toSchool",
                    "target_event": "geofence",
                }], []

            def forecast(self, minute, provenance):
                self._db.execute(
                    "INSERT INTO forecasts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (f"2026-09-02T15:{minute:02d}:00+00:00", 10.0,
                     "same-journey", "2026-09-02", "toSchool", "geofence",
                     json.dumps(provenance), "forecast"),
                )

        journal = SyntheticJournal()
        try:
            destination = "geo:40.8000,-104.8000"
            journal.forecast(0, {"traffic": {"destinationIdentity": destination}})
            journal.forecast(1, {})
            with tempfile.TemporaryDirectory() as folder:
                calibrator = DailyCalibrator(Path(folder) / "calibration", journal=journal)
                rows = calibrator._journal_records()
                expected = hashlib.sha256(destination.encode()).hexdigest()
                self.assertEqual(len(rows), 2)
                self.assertEqual({item["targetIdentity"] for item in rows}, {expected})
                self.assertEqual(calibrator.run_day("2026-09-02", direction="toSchool")["state"], "updated")

            journal.forecast(2, {"traffic": {"destinationIdentity": "geo:40.9000,-104.9000"}})
            with tempfile.TemporaryDirectory() as folder:
                self.assertEqual(
                    DailyCalibrator(Path(folder) / "calibration", journal=journal)._journal_records(),
                    [],
                )
        finally:
            journal._db.close()

    def test_wilson_contract_is_conservative(self):
        self.assertEqual(wilson_lower_bound(0, 0), None)
        self.assertGreater(wilson_lower_bound(30, 30), 0.85)
        self.assertLess(wilson_lower_bound(24, 30), 0.85)

    def test_day_one_is_cold_start_and_repeated_run_is_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            calibrator = DailyCalibrator(Path(folder) / "calibration")
            records = [row("2026-09-01", "day1")]
            first = calibrator.run_day("2026-09-01", records)
            second = calibrator.run_day("2026-09-01", records)
            self.assertEqual(first, second)
            self.assertEqual(first["state"], "updated")
            active = calibrator.store.active()
            bundle = calibrator.store.bundle(active["bundleVersion"])
            self.assertEqual(bundle["components"]["base"]["state"], "cold_start")
            self.assertEqual(bundle["coldStartBehavior"], "schedule_pre_live")
            self.assertEqual(len(list((Path(folder) / "calibration" / "bundles").glob("*.json"))), 1)

    def test_interval_uses_twenty_prior_journeys_and_thirty_separate_evaluations(self):
        with tempfile.TemporaryDirectory() as folder:
            prior = [row("2026-09-01", f"train-{i}") for i in range(20)]
            held_out = [row("2026-09-02", f"eval-{i}", baseline_width=10.0) for i in range(30)]
            calibrator = DailyCalibrator(Path(folder) / "calibration")
            result = calibrator.run_day("2026-09-02", prior + held_out)
            self.assertEqual(result["state"], "updated")
            active = calibrator.store.active()
            bundle = calibrator.store.bundle(active["bundleVersion"])
            interval = bundle["components"]["interval"]
            self.assertEqual(interval["trainingJourneys"], 20)
            self.assertEqual(interval["evaluationJourneys"], 30)
            self.assertEqual(interval["state"], "released_80")
            self.assertEqual(interval["nominalCoveragePercent"], 80.0)
            self.assertEqual(bundle["validation"]["interval"]["fullCoveragePercent"], 100.0)
            self.assertTrue(bundle["validation"]["interval"]["widthGatePassed"])
            self.assertEqual(bundle["validation"]["interval"]["wilsonConfidence"], "one_sided_90_percent")
            self.assertEqual(bundle["validation"]["interval"]["calibrationTrainingJourneys"], 20)
            self.assertEqual(bundle["validation"]["interval"]["independentEvaluationJourneys"], 30)
            self.assertEqual(interval["residualLowMinutes"], 0.0)
            self.assertEqual(interval["residualHighMinutes"], 0.0)
            self.assertEqual(interval["trainingCutoff"], "2026-09-01")
            self.assertEqual(interval["supportJourneys"], 20)

    def test_as_of_cutoff_excludes_later_feature_and_deduplicates_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            prior = [row("2026-09-01", f"train-{i}", evidence="2026-09-02T15:01:00Z") for i in range(20)]
            current = [row("2026-09-02", "eval", evidence="2026-09-02T15:00:00Z")]
            calibrator = DailyCalibrator(Path(folder) / "calibration")
            result = calibrator.run_day("2026-09-02", prior + current)
            bundle = calibrator.store.bundle(calibrator.store.active()["bundleVersion"])
            self.assertEqual(bundle["components"]["interval"]["state"], "provisional")
            self.assertEqual(bundle["validation"]["intervalEvaluations"], [])
            self.assertEqual(result, calibrator.run_day("2026-09-02", prior + current))

    def test_interval_release_fails_closed_without_comparable_width_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            prior = [row("2026-09-01", f"train-{i}") for i in range(20)]
            held_out = [row("2026-09-02", f"eval-{i}") for i in range(30)]
            calibrator = DailyCalibrator(Path(folder) / "calibration")
            calibrator.run_day("2026-09-02", prior + held_out)
            bundle = calibrator.store.bundle(calibrator.store.active()["bundleVersion"])
            interval = bundle["components"]["interval"]
            self.assertEqual(interval["state"], "provisional")
            self.assertFalse(interval["widthGatePassed"])
            self.assertEqual(interval["widthGateReason"], "interval_width_baseline_missing_or_incomparable")

    def test_nested_interval_bounds_ignore_future_extreme_truth_and_keys_include_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            prior = [row("2026-09-01", f"train-{i}", baseline_width=10.0) for i in range(20)]
            day_two = [row("2026-09-02", f"eval2-{i}", actual=10.0, baseline_width=10.0) for i in range(2)]
            future = [row("2026-09-03", "future-extreme", actual=1000.0, baseline=10.0, baseline_width=10.0)]
            first = DailyCalibrator(Path(folder) / "baseline")
            first.run_day("2026-09-02", prior + day_two)
            first_bundle = first.store.bundle(first.store.active()["bundleVersion"])

            second = DailyCalibrator(Path(folder) / "with-future")
            second.run_day("2026-09-02", prior + day_two + future)
            second_bundle = second.store.bundle(second.store.active()["bundleVersion"])
            self.assertEqual(first_bundle["bundleVersion"], second_bundle["bundleVersion"])
            self.assertEqual(first_bundle["validation"]["intervalEvaluations"], second_bundle["validation"]["intervalEvaluations"])

            # The extreme truth becomes eligible only for day three, after day
            # two's evidence has been frozen into the prior bundle.
            second.run_day("2026-09-03", prior + day_two + future)
            day_three = second.store.bundle(second.store.active()["bundleVersion"])
            self.assertEqual(len(day_three["validation"]["intervalEvaluations"]), 3)
            day_three_eval = [item for item in day_three["validation"]["intervalEvaluations"] if item["serviceDate"] == "2026-09-03"][0]
            self.assertEqual(day_three_eval["trainingJourneys"], 22)

            key_a = first._evaluation_key(
                cohort="interval_80", row={"journeyId": "j", "evidenceAt": "2026-09-02T15:00:00+00:00", "direction": "fromSchool", "targetEvent": "geofence", "targetIdentity": "target-a", "targetScope": {"route": "r1"}}, training_cutoff="2026-09-01", paired_baseline="raw",
            )
            key_b = first._evaluation_key(
                cohort="interval_80", row={"journeyId": "j", "evidenceAt": "2026-09-02T15:00:00+00:00", "direction": "toSchool", "targetEvent": "geofence", "targetIdentity": "target-b", "targetScope": {"route": "r2"}}, training_cutoff="2026-09-01", paired_baseline="raw",
            )
            self.assertNotEqual(key_a, key_b)

    def test_failure_and_no_service_do_not_move_active_pointer(self):
        with tempfile.TemporaryDirectory() as folder:
            calibrator = DailyCalibrator(Path(folder) / "calibration")
            calibrator.run_day("2026-09-01", [row("2026-09-01", "day1")])
            pointer = calibrator.store.active()
            failure = calibrator.run_day("2026-09-02", [row("2026-09-02", "day2")], failure="synthetic_failure")
            self.assertEqual(failure["state"], "failure")
            self.assertEqual(calibrator.store.active(), pointer)
            no_service = calibrator.run_day("2026-09-03", [], status="no_service")
            self.assertEqual(no_service["state"], "no_service")
            self.assertEqual(calibrator.store.active(), pointer)

    def test_correction_can_release_independently_from_interval(self):
        with tempfile.TemporaryDirectory() as folder:
            records = [row("2026-09-01", f"train-{i}", actual=12.0, baseline=10.0) for i in range(5)]
            records += [row("2026-09-02", f"eval-{i}", actual=12.0, baseline=10.0) for i in range(8)]
            calibrator = DailyCalibrator(Path(folder) / "calibration")
            calibrator.run_day("2026-09-02", records)
            bundle = calibrator.store.bundle(calibrator.store.active()["bundleVersion"])
            self.assertEqual(bundle["components"]["correction"]["state"], "released")
            self.assertEqual(bundle["components"]["interval"]["state"], "provisional")

    def test_point_correction_is_per_holdout_as_of_and_persists_released_parameter(self):
        with tempfile.TemporaryDirectory() as folder:
            training = [
                row("2026-09-01", f"train-{i}", actual=12.0, baseline=10.0,
                    evidence=f"2026-09-01T15:{i:02d}:00Z")
                for i in range(5)
            ]
            held_out = [
                row("2026-09-02", f"eval-{i}", actual=12.0, baseline=10.0,
                    evidence=f"2026-09-02T15:{i:02d}:00Z")
                for i in range(8)
            ]
            future = row("2026-09-03", "future-extreme", actual=1000.0, baseline=10.0,
                         evidence="2026-09-03T15:00:00Z")
            first = DailyCalibrator(Path(folder) / "without-future")
            first.run_day("2026-09-02", training + held_out)
            first_bundle = first.store.bundle(first.store.active()["bundleVersion"])
            second = DailyCalibrator(Path(folder) / "with-future")
            second.run_day("2026-09-02", training + held_out + [future])
            second_bundle = second.store.bundle(second.store.active()["bundleVersion"])
            self.assertEqual(first_bundle["bundleVersion"], second_bundle["bundleVersion"])
            self.assertEqual(first_bundle["validation"]["pointEvaluations"], second_bundle["validation"]["pointEvaluations"])
            correction = second_bundle["components"]["correction"]
            self.assertEqual(correction["state"], "released")
            self.assertEqual(correction["finalLeg"]["offsetMinutes"], 2.0)
            self.assertEqual(correction["finalLeg"]["supportJourneys"], 5)
            self.assertEqual(correction["finalLeg"]["trainingCutoff"], "2026-09-01")
            self.assertEqual(correction["finalLeg"]["featureCutoff"], "2026-09-01T15:04:00+00:00")
            self.assertTrue(all(item["fittedOffsetMinutes"] == 2.0 for item in second_bundle["validation"]["pointEvaluations"]))

            params = second.store.active_released_parameters({
                "direction": "fromSchool",
                "targetIdentity": "synthetic",
                "targetEvent": "geofence",
            })
            self.assertIsNotNone(params)
            self.assertEqual(params["correction"]["finalLeg"]["offsetMinutes"], 2.0)
            self.assertIsNone(second.store.active_released_parameters(
                {"direction": "fromSchool", "targetIdentity": "other", "targetEvent": "geofence"}
            ))
            self.assertIsNone(second.store.active_released_parameters(
                {"direction": "fromSchool", "targetIdentity": "synthetic", "targetEvent": "geofence"},
                policy_version="other-policy",
            ))

    def test_unreleased_parameters_are_withheld_from_bundle_contract(self):
        with tempfile.TemporaryDirectory() as folder:
            training = [row("2026-09-01", f"train-{i}", actual=12.0, baseline=10.0) for i in range(5)]
            held_out = [row("2026-09-02", f"eval-{i}", actual=12.0, baseline=10.0) for i in range(3)]
            calibrator = DailyCalibrator(Path(folder) / "calibration")
            calibrator.run_day("2026-09-02", training + held_out)
            bundle = calibrator.store.bundle(calibrator.store.active()["bundleVersion"])
            self.assertNotEqual(bundle["components"]["correction"]["state"], "released")
            self.assertNotIn("offsetMinutes", bundle["components"]["correction"]["finalLeg"])
            self.assertNotIn("residualLowMinutes", bundle["components"]["interval"])
            self.assertNotIn("residualHighMinutes", bundle["components"]["interval"])
            params = calibrator.store.active_released_parameters({
                "direction": "fromSchool", "targetIdentity": "synthetic", "targetEvent": "geofence",
            })
            self.assertEqual(params["scope"]["targetEvent"], "geofence")
            self.assertNotIn("correction", params)
            self.assertNotIn("interval", params)

    def test_lifecycle_requires_explicit_terminal_status_and_effective_evidence(self):
        expected = {
            "completed": "completed_eligible",
            "completed_eligible": "completed_eligible",
            "no_service": "no_service",
            "no_data": "no_data",
            "incomplete": "incomplete",
            "no_gps": "no_gps",
            "identity_invalid": "identity_invalid",
            "arrival_unconfirmed": "arrival_unconfirmed",
            "already_processed": "already_processed",
        }
        for status, state in expected.items():
            result = classify_lifecycle(status)
            self.assertEqual(result["state"], state)
            self.assertEqual(result["eligible"], state == "completed_eligible")
        self.assertEqual(classify_lifecycle("completed", effective_evidence=False)["state"], "arrival_unconfirmed")
        with self.assertRaises(ValueError):
            classify_lifecycle("partial_rows")
        with tempfile.TemporaryDirectory() as folder:
            calibrator = DailyCalibrator(Path(folder) / "calibration")
            result = calibrator.run_day(
                "2026-09-02", [row("2026-09-02", "only-row")],
                status="completed", effective_evidence=False,
            )
            self.assertEqual(result["state"], "arrival_unconfirmed")
            self.assertIsNone(calibrator.store.active())

    def test_journal_rows_require_target_hash_and_never_mix_scopes(self):
        class SyntheticJournal:
            def __init__(self):
                self._db = sqlite3.connect(":memory:")
                self._db.row_factory = sqlite3.Row
                self._db.execute(
                    "CREATE TABLE forecasts (issued_at TEXT, estimate_minutes REAL, journey_id TEXT, service_date TEXT, direction TEXT, target_event TEXT, provenance_json TEXT, record_kind TEXT)"
                )
                self.outcomes = []

            def _effective_outcomes(self):
                return self.outcomes, []

            def add(self, day, journey, target_hash, *, actual=12.0, issued_hour=15):
                issued = f"{day}T{issued_hour:02d}:00:00+00:00"
                actual_at = f"{day}T{issued_hour:02d}:{int(actual):02d}:00+00:00"
                self._db.execute(
                    "INSERT INTO forecasts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (issued, 10.0, journey, day, "fromSchool", "geofence", json.dumps({"target": {"identityHash": target_hash}}), "forecast"),
                )
                self.outcomes.append({
                    "identity_evidence_state": "valid", "actual_at": actual_at,
                    "journey_id": journey, "service_date": day,
                    "direction": "fromSchool", "target_event": "geofence",
                })

        target_a, target_b = "a" * 64, "b" * 64
        journal = SyntheticJournal()
        try:
            for target_hash, prefix in ((target_a, "a"), (target_b, "b")):
                for index in range(5):
                    journal.add("2026-09-01", f"{prefix}-train-{index}", target_hash)
                for index in range(8):
                    journal.add("2026-09-02", f"{prefix}-eval-{index}", target_hash)
            with tempfile.TemporaryDirectory() as folder:
                rows = DailyCalibrator(Path(folder) / "unused", journal=journal)._journal_records()
                self.assertEqual({row_item["targetIdentity"] for row_item in rows}, {target_a, target_b})
                first = DailyCalibrator(Path(folder) / "a", journal=journal)
                first.run_day("2026-09-02", direction="fromSchool", target_identity=target_a)
                first_bundle = first.store.bundle(first.store.active()["bundleVersion"])
                second = DailyCalibrator(Path(folder) / "b", journal=journal)
                second.run_day("2026-09-02", direction="fromSchool", target_identity=target_b)
                second_bundle = second.store.bundle(second.store.active()["bundleVersion"])
                self.assertEqual(first_bundle["targetScope"]["targetIdentity"], target_a)
                self.assertEqual(second_bundle["targetScope"]["targetIdentity"], target_b)
                self.assertEqual(first_bundle["components"]["correction"]["state"], "released")
                self.assertEqual(second_bundle["components"]["correction"]["state"], "released")
                self.assertIsNotNone(first.store.active_released_parameters({
                    "direction": "fromSchool", "targetEvent": "geofence", "targetIdentity": target_a,
                }))
                self.assertIsNone(first.store.active_released_parameters({
                    "direction": "fromSchool", "targetEvent": "geofence", "targetIdentity": target_b,
                }))
        finally:
            journal._db.close()

    def test_dense_rows_from_one_journey_do_not_inflate_independent_support(self):
        with tempfile.TemporaryDirectory() as folder:
            prior = [row("2026-09-01", f"train-{i}") for i in range(20)]
            dense = [row("2026-09-02", "same-journey", evidence=f"2026-09-02T15:{i:02d}:00Z") for i in range(40)]
            calibrator = DailyCalibrator(Path(folder) / "calibration")
            calibrator.run_day("2026-09-02", prior + dense)
            bundle = calibrator.store.bundle(calibrator.store.active()["bundleVersion"])
            self.assertEqual(bundle["components"]["interval"]["evaluationJourneys"], 1)
            self.assertEqual(len(bundle["validation"]["intervalEvaluations"]), 1)


if __name__ == "__main__":
    unittest.main()
