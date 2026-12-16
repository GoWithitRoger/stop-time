import household_support  # noqa: F401
import datetime as dt
import unittest
from dataclasses import replace
from unittest.mock import patch

from stoptime.forecasting import ForecastIssuancePolicy, OutlookResult


class ForecastContractTests(unittest.TestCase):
    def outlook(self, **kwargs):
        values = dict(
            outlook_kind="point_forecast",
            outlook_id="o1",
            evidence_at="2026-09-15T21:00:00+00:00",
            issued_at="2026-09-15T21:00:00+00:00",
            estimate_minutes=10.0,
            predicted_arrival_at="2026-09-15T21:10:00+00:00",
            provenance={"gps": {"fixAt": "2026-09-15T20:59:50+00:00"}},
            trigger={"opportunityKey": "sched:1"},
        )
        values.update(kwargs)
        return OutlookResult(**values)

    def test_serializer_redacts_coordinates_and_preserves_current_bounds(self):
        result = self.outlook(
            outlook_kind="bounds_only",
            estimate_minutes=None,
            predicted_arrival_at=None,
            predicted_arrival_low_at="2026-09-15T20:55:00+00:00",
            predicted_arrival_high_at="2026-09-15T21:25:00+00:00",
            provenance={"traffic": {"sourceLatitude": 40.1, "sourceLongitude": -104.1}},
        )
        payload = result.to_dict()
        self.assertIsNone(payload["provenance"]["traffic"]["sourceLatitude"])
        self.assertIsNone(payload["provenance"]["traffic"]["sourceLongitude"])
        self.assertTrue(payload["provenance"]["coordinatesRedacted"])
        self.assertEqual(payload["predictedArrivalLowAt"], "2026-09-15T20:55:00+00:00")

    def test_expired_serializer_suppresses_all_numeric_displays(self):
        result = self.outlook(
            current_state="expired",
            predicted_arrival_low_at="2026-09-15T21:05:00+00:00",
            predicted_arrival_high_at="2026-09-15T21:25:00+00:00",
            candidate_estimates=({"name": "history", "estimateMinutes": 10.0},),
        )
        payload = result.to_dict()
        self.assertIsNone(payload["estimateMinutes"])
        self.assertIsNone(payload["predictedArrivalAt"])
        self.assertIsNone(payload["predictedArrivalLowAt"])
        self.assertIsNone(payload["predictedArrivalHighAt"])
        self.assertIsNone(payload["candidateEstimates"][0]["estimateMinutes"])
        self.assertEqual(result.predicted_arrival_high_at.isoformat(), "2026-09-15T21:25:00+00:00")

    def test_same_minute_schedule_and_traffic_event_issue_once(self):
        event_key = "traffic-v1:synthetic-event"
        policy = ForecastIssuancePolicy()
        scheduled = policy.decide(
            self.outlook(trigger={"opportunityKey": "sched:j1:geofence:300"}),
            ["scheduled"], dt.datetime.fromisoformat("2026-09-15T21:00:10+00:00"),
        )
        event = policy.decide(
            self.outlook(trigger={"opportunityKey": "event:j1:geofence:" + event_key}, method="traffic_adjusted_route"),
            ["scheduled", "traffic_evidence_transition", "eta_crossing_10m"],
            dt.datetime.fromisoformat("2026-09-15T21:00:30+00:00"),
        )
        duplicate = policy.decide(
            self.outlook(trigger={"opportunityKey": "event:j1:geofence:" + event_key}, method="traffic_adjusted_route"),
            ["scheduled", "traffic_evidence_transition"],
            dt.datetime.fromisoformat("2026-09-15T21:00:45+00:00"),
        )
        self.assertTrue(scheduled.should_issue)
        self.assertTrue(event.should_issue)
        self.assertIn("traffic_evidence_transition", event.causes)
        self.assertIn("eta_crossing_10m", event.causes)
        self.assertFalse(duplicate.should_issue)
        self.assertEqual(duplicate.status_reason, "duplicate_opportunity")

    def test_serialized_issuance_state_dedupes_traffic_event(self):
        key = "event:j1:geofence:traffic-v1:abc123"
        first = ForecastIssuancePolicy()
        issued = first.decide(self.outlook(trigger={"opportunityKey": key}), ["traffic_evidence_transition"], dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00"))
        self.assertTrue(issued.should_issue)
        restored = ForecastIssuancePolicy()
        restored.restore_issuance_state(first.issuance_state())
        replay = restored.decide(self.outlook(trigger={"opportunityKey": key}), ["traffic_evidence_transition"], dt.datetime.fromisoformat("2026-09-15T21:00:30+00:00"))
        self.assertFalse(replay.should_issue)
        self.assertEqual(replay.status_reason, "duplicate_opportunity")

    def test_policy_priority_and_event_only_issuance(self):
        policy = ForecastIssuancePolicy()
        decision = policy.decide(
            self.outlook(trigger={"opportunityKey": "demand:1"}),
            ["scheduled", "route_event", "time_threshold", "on_demand"],
            dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00"),
        )
        self.assertTrue(decision.should_issue)
        self.assertEqual(decision.primary_cause, "on_demand")
        self.assertEqual(decision.causes, ("scheduled", "route_event", "time_threshold", "on_demand"))

        event = policy.decide(self.outlook(trigger={}), ["route_event"], dt.datetime.fromisoformat("2026-09-15T21:02:00+00:00"))
        self.assertFalse(event.should_issue)
        self.assertEqual(event.status_reason, "missing_opportunity_key")

        event = policy.decide(self.outlook(trigger={"opportunityKey": "event:1"}), ["scheduled", "eta_crossing_10m"], dt.datetime.fromisoformat("2026-09-15T21:02:00+00:00"))
        self.assertTrue(event.should_issue)
        self.assertEqual(event.primary_cause, "eta_crossing_10m")

    def test_scheduled_unchanged_evidence_is_reached_and_same_slot_wins(self):
        policy = ForecastIssuancePolicy()
        first = policy.decide(self.outlook(), ["scheduled"], dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00"))
        self.assertTrue(first.should_issue)
        policy.bind_persisted_outlook_id(first.opportunity_key, "persisted-o1")
        duplicate = policy.decide(self.outlook(), ["scheduled"], dt.datetime.fromisoformat("2026-09-15T21:01:00+00:00"))
        self.assertFalse(duplicate.should_issue)
        self.assertEqual(duplicate.status_reason, "duplicate_opportunity")
        self.assertEqual(duplicate.existing_outlook_id, "persisted-o1")

    def test_policy_rejects_naive_now_and_issues_insufficient_status(self):
        with self.assertRaises(ValueError):
            ForecastIssuancePolicy().decide(self.outlook(), ["scheduled"], dt.datetime(2026, 9, 15, 21, 0))
        decision = ForecastIssuancePolicy().decide(
            OutlookResult(trigger={"opportunityKey": "sched:status"}),
            ["scheduled"],
            dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00"),
        )
        self.assertTrue(decision.should_issue)
        self.assertTrue(decision.outlook_eligible)

    def test_policy_derives_real_eta_crossing_after_two_fresh_fixes(self):
        policy = ForecastIssuancePolicy()
        first = self.outlook(
            estimate_minutes=20.0,
            predicted_arrival_at="2026-09-15T21:20:00+00:00",
            evidence_status="current",
            trigger={"opportunityKey": "sched:journey:1"},
            provenance={"gps": {"fixAt": "2026-09-15T21:00:00+00:00"}},
        )
        inside_one = self.outlook(
            estimate_minutes=9.0,
            predicted_arrival_at="2026-09-15T21:09:00+00:00",
            evidence_status="current",
            trigger={"opportunityKey": "event:journey:1:1"},
            provenance={"gps": {"fixAt": "2026-09-15T21:01:00+00:00"}},
        )
        inside_two = self.outlook(
            estimate_minutes=8.0,
            predicted_arrival_at="2026-09-15T21:08:00+00:00",
            evidence_status="current",
            trigger={"opportunityKey": "event:journey:1:2"},
            provenance={"gps": {"fixAt": "2026-09-15T21:02:00+00:00"}},
        )
        policy.decide(first, [], dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00"))
        policy.decide(inside_one, [], dt.datetime.fromisoformat("2026-09-15T21:01:00+00:00"))
        decision = policy.decide(inside_two, [], dt.datetime.fromisoformat("2026-09-15T21:02:00+00:00"))
        self.assertTrue(decision.should_issue)
        self.assertIn("eta_crossing_10m", decision.causes)

    def test_policy_derives_service_clock_crossing_with_short_gap(self):
        policy = ForecastIssuancePolicy()
        first = self.outlook(
            evidence_status="current",
            trigger={"opportunityKey": "sched:clock:1", "targetClock": "17:00"},
            provenance={"gps": {"fixAt": "2026-09-15T21:28:59+00:00"}},
        )
        second = self.outlook(
            evidence_status="current",
            trigger={"opportunityKey": "sched:clock:2", "targetClock": "17:00"},
            provenance={"gps": {"fixAt": "2026-09-15T21:30:00+00:00"}},
        )
        policy.decide(first, [], dt.datetime.fromisoformat("2026-09-15T21:28:59+00:00"))
        decision = policy.decide(second, [], dt.datetime.fromisoformat("2026-09-15T21:30:00+00:00"))
        self.assertTrue(decision.should_issue)
        self.assertIn("clock_crossing_30m", decision.causes)

    def test_late_start_records_bounded_already_inside_causes_once(self):
        policy = ForecastIssuancePolicy()
        first = self.outlook(
            journey_id="late-start",
            evidence_status="current",
            estimate_minutes=4.0,
            predicted_arrival_at="2026-09-15T21:04:00+00:00",
            trigger={
                "opportunityKey": "sched:late-start:1",
                "targetClock": "16:20",
            },
            provenance={
                "gps": {
                    "fixAt": "2026-09-15T21:00:00+00:00",
                    "distanceMiles": 0.4,
                }
            },
        )
        decision = policy.decide(
            first,
            ["scheduled"],
            dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00"),
        )
        already_inside = [cause for cause in decision.causes if "already_inside" in cause]
        self.assertEqual(
            already_inside,
            [
                "distance_already_inside_2miles",
                "distance_already_inside_1miles",
                "distance_already_inside_0.5miles",
                "eta_already_inside_15m",
            ],
        )
        self.assertEqual(len(already_inside), policy.MAX_LATE_START_CAUSES)

        second = self.outlook(
            journey_id="late-start",
            evidence_status="current",
            estimate_minutes=3.0,
            predicted_arrival_at="2026-09-15T21:03:00+00:00",
            trigger={"opportunityKey": "event:late-start:2"},
            provenance={
                "gps": {
                    "fixAt": "2026-09-15T21:01:00+00:00",
                    "distanceMiles": 0.3,
                }
            },
        )
        later = policy.decide(
            second,
            [],
            dt.datetime.fromisoformat("2026-09-15T21:01:00+00:00"),
        )
        self.assertFalse(any("already_inside" in cause for cause in later.causes))

        clock_policy = ForecastIssuancePolicy()
        clock_only = self.outlook(
            journey_id="late-clock",
            evidence_status="current",
            estimate_minutes=None,
            predicted_arrival_at=None,
            trigger={"opportunityKey": "sched:late-clock:1", "targetClock": "16:20"},
            provenance={"gps": {"fixAt": "2026-09-15T21:00:00+00:00"}},
        )
        clock_decision = clock_policy.decide(
            clock_only,
            ["scheduled"],
            dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00"),
        )
        self.assertIn("clock_already_inside_30m", clock_decision.causes)

    def test_quarantine_clears_comparison_state_but_preserves_journey_markers(self):
        policy = ForecastIssuancePolicy()
        outside = self.outlook(
            journey_id="quarantine-journey",
            evidence_status="current",
            estimate_minutes=20.0,
            predicted_arrival_at="2026-09-15T21:20:00+00:00",
            trigger={"opportunityKey": "sched:quarantine-journey:1"},
            provenance={
                "gps": {
                    "fixAt": "2026-09-15T21:00:00+00:00",
                    "distanceMiles": 3.0,
                }
            },
        )
        inside_one = self.outlook(
            journey_id="quarantine-journey",
            evidence_status="current",
            estimate_minutes=9.0,
            predicted_arrival_at="2026-09-15T21:09:00+00:00",
            trigger={"opportunityKey": "event:quarantine-journey:1"},
            provenance={
                "gps": {
                    "fixAt": "2026-09-15T21:01:00+00:00",
                    "distanceMiles": 0.9,
                }
            },
        )
        inside_two = self.outlook(
            journey_id="quarantine-journey",
            evidence_status="current",
            estimate_minutes=8.0,
            predicted_arrival_at="2026-09-15T21:08:00+00:00",
            trigger={"opportunityKey": "event:quarantine-journey:2"},
            provenance={
                "gps": {
                    "fixAt": "2026-09-15T21:02:00+00:00",
                    "distanceMiles": 0.8,
                }
            },
        )
        policy.decide(
            outside,
            ["scheduled"],
            dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00"),
        )
        policy.decide(
            inside_one,
            [],
            dt.datetime.fromisoformat("2026-09-15T21:01:00+00:00"),
        )
        crossed = policy.decide(
            inside_two,
            [],
            dt.datetime.fromisoformat("2026-09-15T21:02:00+00:00"),
        )
        self.assertIn("distance_crossing_1miles", crossed.causes)
        self.assertTrue(policy._revision_anchor)
        self.assertIs(policy._previous_outlook, inside_two)

        policy.invalidate_prediction_state()

        self.assertIsNone(policy._previous_outlook)
        self.assertIsNone(policy._revision_anchor)
        self.assertIn(1.0, policy._crossed_distance)
        duplicate = policy.decide(
            outside,
            ["scheduled"],
            dt.datetime.fromisoformat("2026-09-15T21:03:00+00:00"),
        )
        self.assertFalse(duplicate.should_issue)
        self.assertEqual(duplicate.status_reason, "duplicate_opportunity")

        recovered = self.outlook(
            journey_id="quarantine-journey",
            evidence_status="current",
            estimate_minutes=7.0,
            predicted_arrival_at="2026-09-15T21:07:00+00:00",
            trigger={"opportunityKey": "event:quarantine-journey:3"},
            provenance={
                "gps": {
                    "fixAt": "2026-09-15T21:03:00+00:00",
                    "distanceMiles": 0.7,
                }
            },
        )
        recovered_decision = policy.decide(
            recovered,
            [],
            dt.datetime.fromisoformat("2026-09-15T21:03:00+00:00"),
        )
        self.assertNotIn("distance_crossing_1miles", recovered_decision.causes)
        self.assertNotIn("eta_revision", recovered_decision.causes)


class ObservationIssuanceTests(unittest.TestCase):
    def test_public_operation_matches_legacy_two_pass_sequence(self):
        now = dt.datetime.fromisoformat("2026-09-15T21:00:00.750000+00:00")
        reference = ForecastIssuancePolicy()
        actual = ForecastIssuancePolicy()

        def comparison(item, distance, clock):
            provenance = dict(item.provenance)
            gps = dict(provenance.get("gps") or {})
            if distance is not None:
                gps["distanceMiles"] = distance
            provenance["gps"] = gps
            baseline = dict(provenance.get("baseline") or {})
            if clock is not None:
                baseline["targetClock"] = clock
            provenance["baseline"] = baseline
            return replace(item, provenance=provenance)

        def legacy(item, at, *, prior, provider, prior_provider, alerts, distance):
            causes = ["state_transition" if not prior else "scheduled"]
            prefix = f"event:observe:geofence:evidence:{provider}:" if provider else None
            issued = bool(prefix and any(
                key.startswith(prefix) for key in reference.issuance_state()["issuedOpportunities"]
            ))
            if provider and provider != prior_provider and not issued:
                causes.append("traffic_evidence_transition")
            causes.extend(alerts)
            fix = dt.datetime.fromisoformat(item.provenance["gps"]["fixAt"])
            initial_event = sorted(set(causes) - {"scheduled", "state_transition"})
            initial_key = (
                f"event:observe:geofence:evidence:{provider}:{','.join(initial_event)}"
                if "traffic_evidence_transition" in initial_event else
                f"event:observe:geofence:{fix.astimezone(dt.timezone.utc).isoformat(timespec='seconds')}:{','.join(initial_event)}"
            ) if initial_event else f"sched:observe:geofence:{int(at.timestamp() // 60)}"
            item = replace(item, trigger={"primary": causes[0], "causes": causes,
                                          "opportunityKey": initial_key})
            before = reference.checkpoint()
            derived = list(reference._derive_causes(comparison(item, distance, "21:15"), at))
            reference.restore_checkpoint(before)
            causes = list(dict.fromkeys(causes + derived))
            event = sorted({cause for cause in causes
                            if cause not in {"scheduled", "state_transition"}})
            if event:
                anchor = (f"evidence:{provider}" if provider and
                          "traffic_evidence_transition" in event else
                          fix.astimezone(dt.timezone.utc).isoformat(timespec="seconds"))
                key = f"event:observe:geofence:{anchor}:{','.join(event)}"
            else:
                key = f"sched:observe:geofence:{int(at.timestamp() // 60)}"
            final = replace(item, trigger={"primary": causes[0], "causes": causes,
                                           "opportunityKey": key})
            decision = reference.decide(comparison(final, distance, "21:15"), causes, at)
            return final, decision

        sequence = [
            (0, 2.5, 17.0, "route-v1:e1", None, ["route_alert"]),
            (30, 1.0, 14.0, "route-v1:e1", "route-v1:e1", []),
            (60, .9, 13.0, "route-v1:e2", "route-v1:e1", []),
            (90, .8, 12.0, "route-v1:e2", "route-v1:e2", []),
        ]
        for seconds, distance, remaining, provider, prior_provider, alerts in sequence:
            at = now + dt.timedelta(seconds=seconds)
            item = OutlookResult(
                outlook_kind="point_forecast", service_date="2026-09-15",
                service_timezone="America/Chicago", direction="fromSchool",
                journey_id="observe", target_event="geofence", issued_at=at,
                evidence_at=at, estimate_minutes=remaining,
                predicted_arrival_at=at + dt.timedelta(minutes=remaining),
                predicted_arrival_low_at=at + dt.timedelta(minutes=remaining - 2),
                predicted_arrival_high_at=at + dt.timedelta(minutes=remaining + 2),
                method="route_history_current", evidence_status="current",
                status_reason="selected", provenance={"gps": {"fixAt": at.isoformat()}},
                trigger={"opportunityKey": None},
            )
            expected = legacy(item, at, prior=seconds > 0, provider=provider,
                              prior_provider=prior_provider, alerts=alerts,
                              distance=distance)
            observed = actual.decide_observation(
                item, at, watch=True, previous_observation=seconds > 0,
                provider_evidence_id=provider,
                previous_provider_evidence_id=prior_provider,
                alert_causes=alerts, distance_miles=distance, target_clock="21:15",
            )
            self.assertEqual(observed, expected)
            self.assertEqual(actual.checkpoint(), reference.checkpoint())
            self.assertNotIn("distanceMiles", observed[0].provenance.get("gps", {}))
            self.assertNotIn("targetClock", observed[0].provenance.get("baseline", {}))

    def test_on_demand_key_uses_one_uuid_and_trigger_keeps_preview_causes(self):
        at = dt.datetime.fromisoformat("2026-09-15T21:00:00.750000+00:00")
        item = OutlookResult(
            outlook_kind="point_forecast", service_date="2026-09-15",
            service_timezone="America/Chicago", direction="fromSchool",
            journey_id="demand", target_event="geofence", issued_at=at,
            evidence_at=at, estimate_minutes=4,
            predicted_arrival_at=at + dt.timedelta(minutes=4),
            method="route_history_current", evidence_status="current",
            provenance={"gps": {"fixAt": at.isoformat()}},
            trigger={"opportunityKey": None},
        )
        fixed = __import__("uuid").UUID("00000000-0000-0000-0000-000000000001")
        with patch("stoptime.forecasting.uuid.uuid4", return_value=fixed) as uuid4:
            result, decision = ForecastIssuancePolicy().decide_observation(
                item, at, watch=False, previous_observation=False, distance_miles=.2,
            )
        self.assertEqual(uuid4.call_count, 1)
        self.assertEqual(result.trigger["opportunityKey"], f"demand:demand:{fixed}")
        self.assertEqual(result.trigger["primary"], "on_demand")
        self.assertIn("distance_already_inside_0.2miles", decision.causes)
        self.assertEqual(decision.primary_cause, "on_demand")

    def test_fractional_fix_reuse_uses_checkpoint_normalized_cursor(self):
        start = dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00")
        prior_fix = start + dt.timedelta(milliseconds=750)
        current_fix = start + dt.timedelta(milliseconds=700)
        item = OutlookResult(
            outlook_kind="point_forecast", service_date="2026-09-15",
            service_timezone="America/Chicago", direction="fromSchool",
            journey_id="fractional", target_event="geofence", issued_at=current_fix,
            evidence_at=current_fix, estimate_minutes=10,
            predicted_arrival_at=current_fix + dt.timedelta(minutes=10),
            method="route_history_current", evidence_status="current",
            provenance={"gps": {"fixAt": current_fix.isoformat()}},
            trigger={"opportunityKey": None},
        )
        _, decision = ForecastIssuancePolicy(previous_fix_at=prior_fix).decide_observation(
            item, current_fix, watch=True, previous_observation=False,
        )
        self.assertFalse(decision.evidence_reused)

    def test_inherited_curb_opportunity_keeps_target_causes_key_and_receipt_on_restart(self):
        start = dt.datetime.fromisoformat("2026-09-15T21:00:00+00:00")

        def curb_outlook(seconds, method, key, outlook_id=None):
            issued = start + dt.timedelta(seconds=seconds)
            return OutlookResult(
                outlook_id=outlook_id, outlook_kind="point_forecast",
                service_date="2026-09-15", service_timezone="America/Chicago",
                direction="fromSchool", journey_id="curb-journey",
                target_event="curb", issued_at=issued, evidence_at=issued,
                estimate_minutes=10, predicted_arrival_at=issued + dt.timedelta(minutes=10),
                method=method, evidence_status="current", status_reason="selected",
                provenance={"gps": {"fixAt": issued.isoformat()}},
                trigger={"primary": "scheduled", "causes": ["scheduled", "route_alert"],
                         "opportunityKey": key},
            )

        policy = ForecastIssuancePolicy()
        first = curb_outlook(0, "method-a", "sched:curb-journey:curb:1")
        policy.decide_inherited_opportunity(first, ["scheduled"], start)
        key = "event:curb-journey:curb:2026-09-15T21:00:30+00:00:route_alert"
        second = curb_outlook(30, "method-b", key)
        prepared, decision = policy.decide_inherited_opportunity(
            second, ["scheduled", "route_alert"], second.issued_at,
        )
        self.assertEqual(prepared.trigger["opportunityKey"], key)
        self.assertEqual(prepared.trigger["causes"],
                         ["scheduled", "route_alert", "method_transition"])
        self.assertEqual(decision.opportunity_key, key)
        self.assertTrue(decision.should_issue)
        policy.bind_persisted_outlook_id(key, "curb-receipt")

        restored = ForecastIssuancePolicy()
        restored.restore_checkpoint(policy.checkpoint())
        replay = curb_outlook(30, "method-b", key)
        replay = replace(replay, issued_at=second.issued_at + dt.timedelta(seconds=1))
        replay, duplicate = restored.decide_inherited_opportunity(
            replay, ["scheduled", "route_alert"], replay.issued_at,
        )
        self.assertEqual(replay.trigger["opportunityKey"], key)
        self.assertFalse(duplicate.should_issue)
        self.assertEqual(duplicate.status_reason, "duplicate_opportunity")
        self.assertEqual(duplicate.existing_outlook_id, "curb-receipt")


if __name__ == "__main__":
    unittest.main()
