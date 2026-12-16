"""Synthetic, offline traffic-label comparison and raw provenance tests."""

import household_support  # noqa: F401
import copy
import datetime as dt
import unittest
from dataclasses import replace

from stoptime.eta_policy import evaluate_route_eta, outlook_from_evaluation
from stoptime.route_acquisition import RouteTrafficResult
from stoptime.traffic_summary import traffic_summary
from tests import test_route_eta_core as fixtures


UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 2, 12, tzinfo=UTC)


def provenance(duration=900, reference=600, *, forecast=False):
    departure = NOW + dt.timedelta(minutes=15) if forecast else NOW
    return {
        "identity": {"state": "missing" if forecast else "matched"},
        "traffic": {
            "provider": "google_routes", "method": "traffic_aware_ordered_route",
            "disposition": "used", "state": "conditional" if forecast else "fresh",
            "sourceKind": "fixed_stop" if forecast else "current_fix",
            "sourceFixAt": None if forecast else NOW.isoformat(),
            "requestedAt": NOW.isoformat(), "fetchedAt": NOW.isoformat(),
            "providerDepartureAt": departure.isoformat(),
            "departureHypothesisAt": departure.isoformat(),
            "durationSeconds": duration, "staticDurationSeconds": reference,
            **({"phase": "predeparture_forecast"} if forecast else {}),
        },
    }


class TrafficSummaryTests(unittest.TestCase):
    def test_relative_and_absolute_thresholds(self):
        cases = ((599, 600, "light"), (600, 600, "light"), (659, 600, "light"),
                 (660, 600, "moderate"), (1099, 1000, "light"), (1100, 1000, "moderate"),
                 (579, 400, "moderate"), (580, 400, "heavy"),
                 (1349, 1000, "moderate"), (1350, 1000, "heavy"),
                 (350, 200, "moderate"), (900, 600, "heavy"))
        for duration, reference, level in cases:
            with self.subTest(duration=duration, reference=reference):
                self.assertEqual(traffic_summary(provenance(duration, reference), now=NOW),
                                 {"level": level, "timing": "current"})

    def test_invalid_or_missing_comparisons_are_omitted(self):
        for key in ("durationSeconds", "staticDurationSeconds"):
            for value in (None, 0, -1, float("nan"), float("inf"), float("-inf"),
                          True, "600", {}, 86401, 10 ** 400):
                with self.subTest(key=key, value=value):
                    source = provenance()
                    source["traffic"][key] = value
                    self.assertIsNone(traffic_summary(source, now=NOW))
            source = provenance()
            del source["traffic"][key]
            self.assertIsNone(traffic_summary(source, now=NOW))

    def test_forecast_stays_expected_at_and_after_departure(self):
        source = provenance(forecast=True)
        for minutes in (0, 15, 90):
            with self.subTest(minutes=minutes):
                self.assertEqual(traffic_summary(source, now=NOW + dt.timedelta(minutes=minutes)),
                                 {"level": "heavy", "timing": "expected"})
        source["traffic"].pop("phase")
        source["traffic"]["state"] = "limited"
        self.assertEqual(traffic_summary(source, now=NOW + dt.timedelta(hours=1))["timing"], "expected")

    def test_aged_comparison_keeps_original_clocks_and_category(self):
        for forecast in (False, True):
            for state in ("limited", "stale"):
                source = provenance(forecast=forecast)
                source["traffic"]["state"] = state
                source["traffic"]["influenceWeight"] = .001
                source["remainingJourney"] = {"trafficDeltaMinutes": 0}
                original = copy.deepcopy(source)
                self.assertEqual(traffic_summary(source, now=NOW + dt.timedelta(hours=1)),
                                 {"level": "heavy", "timing": "expected" if forecast else "current"})
                self.assertEqual(source, original)

    def test_rejected_or_unmatched_evidence_is_omitted(self):
        for key, values in {
            "provider": (None, "synthetic", "other"),
            "method": (None, "traffic_unaware", "history"),
            "disposition": (None, "excluded", "unavailable"),
            "state": (None, "unavailable", "disabled"),
            "sourceKind": (None, "unknown"),
        }.items():
            for value in (*values, [], {}):
                source = provenance()
                source["traffic"][key] = value
                self.assertIsNone(traffic_summary(source, now=NOW), (key, value))
        for state in (None, "missing", "unmatched", "mismatch", "mismatched", "invalid", "quarantined"):
            source = provenance()
            source["identity"]["state"] = state
            self.assertIsNone(traffic_summary(source, now=NOW), state)
        for key in ("quarantined", "assignmentChanged", "targetChanged", "arrivalConfirmed", "invalidTelemetry"):
            source = provenance()
            source["lifecycle"] = {key: True}
            self.assertIsNone(traffic_summary(source, now=NOW))
        for route in ({"incompatible": True}, {"state": "ambiguous"}):
            source = provenance()
            source["route"] = route
            self.assertIsNone(traffic_summary(source, now=NOW))

    def test_malformed_or_inconsistent_clocks_are_omitted(self):
        for key in ("requestedAt", "fetchedAt", "providerDepartureAt", "departureHypothesisAt", "sourceFixAt"):
            for value in (None, "not-a-clock", NOW.replace(tzinfo=None).isoformat()):
                source = provenance()
                source["traffic"][key] = value
                self.assertIsNone(traffic_summary(source, now=NOW), (key, value))
        for key in ("requestedAt", "fetchedAt", "providerDepartureAt", "departureHypothesisAt", "sourceFixAt"):
            source = provenance()
            source["traffic"][key] = (NOW + dt.timedelta(seconds=1)).isoformat()
            self.assertIsNone(traffic_summary(source, now=NOW), key)
        for value in (None, "invalid", NOW.replace(tzinfo=None)):
            self.assertIsNone(traffic_summary(provenance(), now=value))
        for key in ("providerDepartureAt", "departureHypothesisAt"):
            source = provenance()
            source["traffic"][key] = (NOW - dt.timedelta(seconds=1)).isoformat()
            self.assertIsNone(traffic_summary(source, now=NOW), key)

    def test_bad_forecast_does_not_fall_back_to_current(self):
        source = provenance(forecast=True)
        source["traffic"]["departureHypothesisAt"] = NOW.isoformat()
        self.assertIsNone(traffic_summary(source, now=NOW + dt.timedelta(hours=1)))
        source = provenance(forecast=True)
        source["traffic"]["sourceFixAt"] = NOW.isoformat()
        self.assertIsNone(traffic_summary(source, now=NOW + dt.timedelta(hours=1)))

    def test_current_fixed_stop_conditions_are_not_a_future_forecast(self):
        source = provenance()
        source["traffic"].update(sourceKind="fixed_stop", sourceFixAt=None)
        source["identity"]["state"] = "missing"
        self.assertEqual(traffic_summary(source, now=NOW), {"level": "heavy", "timing": "current"})

    def test_nondictionary_payloads_are_omitted(self):
        for source in (None, [], {}, {"traffic": None}, {"traffic": []}):
            self.assertIsNone(traffic_summary(source, now=NOW))


class TrafficSummaryProvenanceTests(unittest.TestCase):
    def test_ordered_route_keeps_original_static_comparison_in_outlook(self):
        fixture = fixtures.RouteEtaCoreTests()
        selection = fixture.selection(NOW + dt.timedelta(minutes=5))
        evidence = fixture.provider(waypoints=selection.waypoints, journey_id="journey",
            target_id="target-scope", route_id="route", requested_at=NOW,
            departure_hypothesis_at=NOW + dt.timedelta(minutes=5))
        evidence = replace(evidence, static_duration_seconds=400,
                           legs=tuple(replace(leg, static_duration_seconds=200) for leg in evidence.legs))
        sample = {"identityEvidenceState": "matched", "telemetryState": "no_current_fix"}
        acquired = RouteTrafficResult(evidence, None, True, "traffic_received", None,
                                      forecast_max_age_seconds=1800)
        evaluation = evaluate_route_eta(sample, selection, acquired, now=NOW, max_traffic_age_seconds=180)
        self.assertEqual(evaluation.provenance.traffic["staticDurationSeconds"], 400)
        outlook = outlook_from_evaluation(evaluation, sample, journey_id="journey", direction="toSchool",
            issued_at=NOW, trigger="scheduled", causes=("scheduled",), opportunity_key="synthetic-summary")
        self.assertEqual(outlook.provenance["traffic"]["durationSeconds"], 600)
        self.assertEqual(outlook.provenance["traffic"]["staticDurationSeconds"], 400)
        self.assertEqual(outlook.provenance["traffic"]["fetchedAt"], NOW.isoformat(timespec="seconds"))
        self.assertEqual(traffic_summary(outlook.provenance, now=NOW),
                         {"level": "heavy", "timing": "expected"})


if __name__ == "__main__":
    unittest.main()
