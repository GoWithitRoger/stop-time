"""Issuance decisions survive coordinate-free JSON checkpoints and run resume."""

import household_support  # noqa: F401
import datetime as dt
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from stoptime.forecasting import ForecastIssuancePolicy, OutlookResult
from stoptime.journal import Journal
from stoptime.run_state import CollectorRunState, read_run_state


UTC = dt.timezone.utc
START = dt.datetime(2026, 9, 15, 21, tzinfo=UTC)


def outlook(seconds=0, *, target="geofence", remaining=18.0, distance=2.5,
            fix_seconds=None, opportunity=None, **changes):
    now = START + dt.timedelta(seconds=seconds)
    fix = START + dt.timedelta(seconds=seconds if fix_seconds is None else fix_seconds)
    arrival = now + dt.timedelta(minutes=remaining)
    values = dict(
        outlook_kind="point_forecast", service_date="2026-09-15",
        service_timezone="America/Chicago", direction="fromSchool",
        journey_id="journey", target_event=target, issued_at=now, evidence_at=fix,
        estimate_minutes=remaining, predicted_arrival_at=arrival,
        predicted_arrival_low_at=arrival - dt.timedelta(minutes=2),
        predicted_arrival_high_at=arrival + dt.timedelta(minutes=2),
        method="route_history_current", evidence_status="current", status_reason="selected",
        provenance={
            "gps": {"fixAt": fix.isoformat(), "distanceMiles": distance,
                    "sourceLatitude": 40.25, "sourceLongitude": -90.75},
            "route": {"distanceMiles": distance, "encodedPolyline": "private-geometry"},
            "schedule": {"targetClock": "16:15", "stopAddress": "private-address"},
            "baseline": {"targetClockMinutes": 975.0},
            "traffic": {"state": "unavailable", "disposition": "unavailable",
                        "reasonCodes": ["traffic_not_collected"]},
        },
        trigger={"opportunityKey": opportunity or f"sched:journey:{target}:{seconds // 60}",
                 "targetClock": "16:15", "private": "private-trigger"},
    )
    values.update(changes)
    return OutlookResult(**values)


def resumed(policy):
    restored = ForecastIssuancePolicy()
    restored.restore_checkpoint(json.loads(json.dumps(policy.checkpoint())))
    return restored


class PolicyCheckpointTests(unittest.TestCase):
    def test_run_resume_keeps_journal_receipt_and_original_clocks(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            state = CollectorRunState(path, now=lambda: START.isoformat())
            state.start(journey_id="journey", service_date="2026-09-15",
                        direction="fromSchool", assignment_target_hash="target")
            policy = ForecastIssuancePolicy()
            item = outlook()
            decision = policy.decide(item, ["scheduled"], START)
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                # The collector enriches its private policy comparison copy
                # with distance/clock fields separately from journal provenance.
                persisted = replace(item, provenance={
                    "gps": {"fixAt": START.isoformat(), "state": "fresh"},
                    "traffic": item.provenance["traffic"],
                }, trigger={"opportunityKey": decision.opportunity_key})
                receipt = journal.record_outlook(persisted, decision)
                policy.bind_persisted_outlook_id(decision.opportunity_key, receipt["id"])
            finally:
                journal.close()
            checkpoint = policy.checkpoint()
            state.set_issuance_state({"policyState": checkpoint})
            state.finish("interrupted")

            run = CollectorRunState(
                path, now=lambda: (START + dt.timedelta(seconds=30)).isoformat(),
                service_date="2026-09-15", direction="fromSchool",
                assignment_target_hash="target",
            )
            self.assertEqual(run.start(), "journey")
            restored = ForecastIssuancePolicy()
            restored.restore_checkpoint(run.current_state()["issuanceState"]["policyState"])
            self.assertEqual(restored.checkpoint(), checkpoint)
            duplicate = restored.decide(outlook(30, opportunity=decision.opportunity_key),
                                        ["scheduled"], START + dt.timedelta(seconds=30))
            self.assertFalse(duplicate.should_issue)
            self.assertEqual(duplicate.status_reason, "duplicate_opportunity")
            self.assertEqual(duplicate.existing_outlook_id, receipt["id"])
            self.assertEqual(checkpoint["lastIssuedAt"], START.isoformat())
            self.assertEqual(checkpoint["lastFixAt"], START.isoformat())

            # The actual active and archived files contain only the continuation
            # fields. Route geometry, coordinates and arbitrary trigger data
            # belong in the private journal, never in run-state checkpoints.
            for saved_path in [path, *path.parent.joinpath("runs").glob("*.json")]:
                serialized = saved_path.read_text()
                for sensitive in ("sourceLatitude", "sourceLongitude", "private-geometry",
                                  "private-address", "private-trigger", "40.25", "-90.75"):
                    self.assertNotIn(sensitive, serialized)
            previous = checkpoint["previousOutlook"]
            self.assertEqual(previous["provenance"], {
                "gps": {"fixAt": START.isoformat(), "distanceMiles": 2.5},
                "route": {"distanceMiles": 2.5},
                "schedule": {"targetClock": "16:15"},
                "baseline": {"targetClockMinutes": 975.0},
            })
            self.assertEqual(previous["trigger"], {"targetClock": "16:15"})

    def test_every_restart_boundary_preserves_thresholds_revisions_and_duplicates(self):
        for target in ("geofence", "curb"):
            sequence = [
                outlook(0, target=target),
                outlook(30, target=target, remaining=14.0, distance=1.9),
                outlook(60, target=target, remaining=13.0, distance=1.8),
                outlook(90, target=target, remaining=9.0, distance=.9),
                outlook(120, target=target, remaining=9.0, distance=.8),
                outlook(150, target=target, remaining=8.0, distance=.7, fix_seconds=120),
                outlook(180, target=target, remaining=7.0, distance=.6, fix_seconds=90),
                outlook(210, target=target, remaining=6.0, distance=.4),
                outlook(240, target=target, remaining=4.0, distance=.3),
            ]

            def replay(split=None):
                policy = ForecastIssuancePolicy()
                decisions = []
                for index, item in enumerate(sequence):
                    if index == split:
                        policy = resumed(policy)
                    decision = policy.decide(item, ["scheduled"], item.issued_at)
                    decisions.append(decision.as_dict())
                    if decision.should_issue:
                        policy.bind_persisted_outlook_id(decision.opportunity_key,
                                                        f"receipt-{target}-{index}")
                return decisions, policy.checkpoint()

            expected = replay()
            causes = {cause for row in expected[0] for cause in row["causes"]}
            self.assertTrue({"distance_crossing_2miles", "distance_crossing_1miles",
                             "eta_crossing_15m", "eta_crossing_10m", "eta_revision"} <= causes)
            self.assertTrue(any(row["evidenceReused"] for row in expected[0]))
            self.assertTrue(any(row["statusReason"] == "duplicate_opportunity" for row in expected[0]))
            for split in range(1, len(sequence)):
                with self.subTest(target=target, split=split):
                    self.assertEqual(replay(split), expected)

    def test_quarantine_resume_retains_deduplication_and_once_per_journey_crossings(self):
        policy = ForecastIssuancePolicy()
        first = outlook(0, remaining=4.0, distance=.4)
        issued = policy.decide(first, ["scheduled"], first.issued_at)
        policy.bind_persisted_outlook_id(issued.opportunity_key, "prior-receipt")
        policy.invalidate_prediction_state()
        restored = resumed(policy)
        repeated = replace(first, issued_at=START + dt.timedelta(seconds=30))
        duplicate = restored.decide(repeated, ["scheduled"], repeated.issued_at)
        self.assertFalse(duplicate.should_issue)
        self.assertEqual(duplicate.existing_outlook_id, "prior-receipt")
        self.assertEqual(restored.checkpoint()["crossedDistance"], [.5, 1.0, 2.0])
        later = outlook(60, remaining=3.0, distance=.3)
        expected = policy.decide(repeated, ["scheduled"], repeated.issued_at)
        self.assertEqual(duplicate, expected)
        self.assertEqual(restored.decide(later, ["scheduled"], later.issued_at),
                         policy.decide(later, ["scheduled"], later.issued_at))

    def test_restart_preserves_revisions_with_optional_arrival_edges(self):
        fields = ("predicted_arrival_at", "predicted_arrival_low_at",
                  "predicted_arrival_high_at")
        for target in ("geofence", "curb"):
            # Include point-only, bounds-only, one-sided bounds, and full
            # intervals. All are supported by the canonical outlook contract.
            for present in range(1, 8):
                sequence = []
                for seconds, arrival_minute in ((0, 18), (30, 18), (60, 21),
                                               (90, 21), (120, 21), (180, 18),
                                               (210, 18)):
                    item = outlook(seconds, target=target,
                                   remaining=arrival_minute - seconds / 60,
                                   outlook_kind="point_forecast" if present & 1 else "bounds_only")
                    sequence.append(replace(item, **{
                        field: getattr(item, field) if present & (1 << index) else None
                        for index, field in enumerate(fields)
                    }))

                def replay(split=None):
                    policy = ForecastIssuancePolicy()
                    decisions = []
                    for index, item in enumerate(sequence):
                        if index == split:
                            policy = resumed(policy)
                        decisions.append(policy.decide(item, ["scheduled"], item.issued_at))
                    return decisions, policy.checkpoint()

                expected = replay()
                self.assertEqual([index for index, decision in enumerate(expected[0])
                                  if "eta_revision" in decision.causes], [3, 6])
                for split in range(1, len(sequence)):
                    with self.subTest(target=target, edges=present, split=split):
                        self.assertEqual(replay(split), expected)

    def test_interrupted_run_keeps_point_revision_confirmation_and_journal_event(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            run = CollectorRunState(path, now=lambda: START.isoformat())
            run.start(journey_id="journey", service_date="2026-09-15",
                      direction="fromSchool", assignment_target_hash="target")
            policy = ForecastIssuancePolicy()
            for seconds, remaining in ((0, 18), (30, 17.5), (60, 20)):
                item = outlook(seconds, remaining=remaining,
                               predicted_arrival_low_at=None, predicted_arrival_high_at=None)
                policy.decide(item, ["scheduled"], item.issued_at)
            checkpoint = policy.checkpoint()
            self.assertEqual(checkpoint["revisionConfirmations"], 1)
            self.assertEqual(checkpoint["revisionAnchor"][1:], [None, None])
            run.set_issuance_state({"policyState": checkpoint})
            run.finish("interrupted")

            restart = CollectorRunState(
                path, now=lambda: (START + dt.timedelta(seconds=90)).isoformat(),
                service_date="2026-09-15", direction="fromSchool",
                assignment_target_hash="target",
            )
            self.assertEqual(restart.start(), "journey")
            restored = ForecastIssuancePolicy()
            restored.restore_checkpoint(restart.current_state()["issuanceState"]["policyState"])
            item = outlook(90, remaining=19.5, opportunity="event:journey:geofence:eta_revision",
                           predicted_arrival_low_at=None, predicted_arrival_high_at=None)
            decision = restored.decide(item, [], item.issued_at)
            self.assertEqual(decision.causes, ("eta_revision",))
            self.assertTrue(decision.should_issue)
            self.assertEqual(decision, policy.decide(item, [], item.issued_at))
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                persisted = replace(item, provenance={
                    "gps": {"fixAt": item.evidence_at.isoformat(), "state": "fresh"},
                    "traffic": item.provenance["traffic"],
                }, trigger={"opportunityKey": decision.opportunity_key})
                receipt = journal.record_outlook(persisted, decision)
                self.assertIsNotNone(receipt)
                restored.bind_persisted_outlook_id(decision.opportunity_key, receipt["id"])
                duplicate = resumed(restored).decide(item, ["eta_revision"], item.issued_at)
                self.assertFalse(duplicate.should_issue)
                self.assertEqual(duplicate.existing_outlook_id, receipt["id"])
            finally:
                journal.close()

    def test_preview_rollback_after_quarantine_does_not_create_early_revision(self):
        for target in ("geofence", "curb"):
            with self.subTest(target=target):
                def replay(preview):
                    policy = ForecastIssuancePolicy()
                    policy.decide(outlook(target=target), ["scheduled"], START)
                    policy.invalidate_prediction_state()
                    decisions = []
                    for seconds, remaining in ((60, 17), (90, 19.5), (120, 19)):
                        item = outlook(seconds, target=target, remaining=remaining)
                        causes = ["scheduled"]
                        if preview:
                            # The collector previews derived causes to pick its
                            # opportunity key before consuming the sample once.
                            before = policy.checkpoint()
                            causes.extend(policy._derive_causes(item, item.issued_at))
                            policy.restore_checkpoint(before)
                        decisions.append(policy.decide(item, causes, item.issued_at))
                    return decisions, policy.checkpoint()

                expected = replay(preview=False)
                self.assertTrue(all("eta_revision" not in decision.causes
                                    for decision in expected[0]))
                self.assertEqual(replay(preview=True), expected)

    def test_restore_clears_previous_outlook_and_rejects_malformed_revision_edges(self):
        policy = ForecastIssuancePolicy()
        empty = policy.checkpoint()
        for previous in (None, [], "invalid", {"issuedAt": "invalid"}):
            with self.subTest(previous=previous):
                policy.decide(outlook(), ["scheduled"], START)
                policy.restore_checkpoint(dict(empty, previousOutlook=previous))
                self.assertEqual(policy.checkpoint(), empty)
        for anchor in ([], [None, None, None], [START.isoformat(), None],
                       [START.isoformat(), "invalid", None],
                       [START.isoformat(), None, ""],
                       [START.isoformat(), None, 1e300]):
            with self.subTest(anchor=anchor):
                policy.restore_checkpoint(dict(empty, revisionAnchor=anchor))
                self.assertEqual(policy.checkpoint()["revisionAnchor"], [])

    def test_checkpoint_is_detached_and_target_policies_remain_independent(self):
        policies = [ForecastIssuancePolicy(), ForecastIssuancePolicy()]
        for target, policy in zip(("geofence", "curb"), policies):
            item = outlook(target=target)
            policy.decide(item, ["scheduled"], START)
        checkpoint = policies[0].checkpoint()
        checkpoint["issuedOpportunities"].clear()
        checkpoint["issuedOutlookIds"]["injected"] = "fake"
        checkpoint["previousOutlook"]["provenance"]["gps"]["distanceMiles"] = 99
        restored = resumed(policies[0])
        self.assertEqual(restored.checkpoint(), policies[0].checkpoint())
        self.assertNotEqual(restored.checkpoint(), policies[1].checkpoint())
        self.assertEqual(restored.checkpoint()["previousOutlook"]["provenance"]["gps"]["distanceMiles"], 2.5)

    def test_existing_checkpoint_timestamp_forms_and_absent_state_keep_prior_contract(self):
        policy = ForecastIssuancePolicy(previous_fix_at=START)
        empty = policy.checkpoint()
        policy.restore_checkpoint(None)
        self.assertEqual(policy.checkpoint(), empty)
        for raw in ("2026-09-15T21:00:00Z", "2026-09-15T16:00:00-05:00",
                    "2026-09-15T21:00:00", START.timestamp(), START.timestamp() * 1000):
            with self.subTest(raw=raw):
                state = dict(empty, lastIssuedAt=raw, lastFixAt=raw, previousNow=raw)
                policy.restore_checkpoint(state)
                saved = policy.checkpoint()
                for field in ("lastIssuedAt", "lastFixAt", "previousNow"):
                    self.assertEqual(saved[field], START.isoformat())

    def test_assignment_change_starts_without_prior_policy_opportunities(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            state = CollectorRunState(path, now=lambda: START.isoformat())
            state.start(journey_id="old-journey", service_date="2026-09-15",
                        direction="fromSchool", assignment_target_hash="old-target")
            policy = ForecastIssuancePolicy()
            policy.decide(outlook(), ["scheduled"], START)
            state.set_issuance_state({"policyState": policy.checkpoint()})
            changed = CollectorRunState(path, now=lambda: START.isoformat(),
                                        service_date="2026-09-15", direction="fromSchool",
                                        assignment_target_hash="new-target")
            self.assertNotEqual(changed.start(), "old-journey")
            saved = read_run_state(path)
            restored = ForecastIssuancePolicy()
            restored.restore_checkpoint(saved["issuanceState"].get("policyState"))
            self.assertEqual(restored.checkpoint()["issuedOpportunities"], [])
