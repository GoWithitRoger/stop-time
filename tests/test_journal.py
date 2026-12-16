import household_support  # noqa: F401
import datetime as dt
import json
import sqlite3
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from stoptime.adjudication import JourneyAdjudicationLedger
from stoptime.forecasting import IssueDecision, OutlookResult
from stoptime.journal import Journal


UTC = dt.timezone.utc


def outlook(*, journey="journey-1", issued="2026-09-15T21:00:00Z", kind="point_forecast",
            method="historical_route", estimate=10.0, target="geofence", opportunity=None,
            low=None, high=None, arrival_at=None, status_reason="selected", provenance=None,
            calibration=None):
    issued_at = dt.datetime.fromisoformat(issued.replace("Z", "+00:00"))
    arrival = issued_at + dt.timedelta(minutes=estimate) if estimate is not None else None
    canonical_provenance = {
        "traffic": {
            "state": "unavailable", "disposition": "unavailable",
            "reasonCodes": ["traffic_not_collected"],
        }
    }
    canonical_provenance.update(provenance or {})
    return OutlookResult(
        service_date="2026-09-15", service_timezone="America/Chicago",
        direction="fromSchool", journey_id=journey, target_event=target,
        issued_at=issued_at, evidence_at=issued_at, outlook_kind=kind,
        estimate_minutes=estimate, predicted_arrival_at=arrival_at or arrival,
        predicted_arrival_low_at=low, predicted_arrival_high_at=high,
        method=method, evidence_status="current" if method != "declared_schedule" else "degraded",
        status_reason=status_reason,
        calibration=calibration or {"state": "not_released", "version": None, "nominalCoveragePercent": None, "cohort": None},
        provenance=canonical_provenance,
        trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": opportunity},
    )


def decision(key):
    return IssueDecision(True, True, primary_cause="scheduled", causes=("scheduled",), opportunity_key=key)


class JournalTests(unittest.TestCase):
    def open(self, folder):
        return Journal(Path(folder) / "journal.sqlite")

    def test_current_eta_query_count_is_bounded_as_a_journey_grows(self):
        for retain_google in (False, True):
            with self.subTest(retain_google=retain_google), tempfile.TemporaryDirectory() as folder:
                journal = self.open(folder)
                try:
                    if retain_google:
                        journal.record_outlook(self.google_outlook(key="google"), decision("google"))
                    counts = []
                    start = dt.datetime(2026, 9, 15, 21, tzinfo=UTC)
                    for index in range(48):
                        issued = start + dt.timedelta(seconds=30 * (index + 1))
                        key = f"ordinary-{index}"
                        item = outlook(issued=issued.isoformat(), method="route_history_current", opportunity=key)
                        journal.record_outlook(item, decision(key))
                        self.telemetry(journal, received=issued.isoformat())
                        if index + 1 not in (4, 48):
                            continue
                        queries = []
                        journal._db.set_trace_callback(queries.append)
                        try:
                            result = journal.current_eta_result(
                                "journey-1", "2026-09-15", "fromSchool", "geofence", now=issued
                            )
                        finally:
                            journal._db.set_trace_callback(None)
                        counts.append(sum(query.lstrip().upper().startswith("SELECT") for query in queries))
                        self.assertEqual(result["currentOutlook"]["trigger"]["opportunityKey"], key)
                        self.assertEqual(result["currentOutlook"]["issuedAt"], issued.isoformat())
                        if retain_google and index == 47:
                            self.assertEqual(result["lastKnownGoogleEstimate"]["arrivalAt"], "2026-09-15T21:10:00+00:00")
                    # A read may examine ordered evidence for the two selected
                    # forecasts, never make extra queries per historical row.
                    self.assertLessEqual(max(counts), 20, counts)
                    self.assertLessEqual(counts[1], counts[0] + 3, counts)
                finally:
                    journal.close()

    def test_current_eta_scoped_read_work_is_independent_of_unrelated_history(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            try:
                current = outlook(opportunity="current", method="route_history_current")
                journal.record_outlook(current, decision("current"))

                def read_work():
                    instructions = 0

                    def count_instruction():
                        nonlocal instructions
                        instructions += 1
                        return 0

                    journal._db.set_progress_handler(count_instruction, 1)
                    try:
                        result = journal.current_eta_result(
                            "journey-1", "2026-09-15", "fromSchool", "geofence",
                            now=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC),
                        )
                    finally:
                        journal._db.set_progress_handler(None, 0)
                    return result, instructions

                original, before = read_work()
                for index in range(256):
                    journey = f"unrelated-{index}"
                    key = f"noise-{index}"
                    journal.record_outlook(outlook(journey=journey, opportunity=key), decision(key))
                    journal.record_event(
                        "collection_ended", occurred_at="2026-09-15T21:00:30Z",
                        journey_id=journey, service_date="2026-09-15", direction="fromSchool",
                    )
                result, after = read_work()
                self.assertEqual(result, original)
                # Count deterministic SQLite work, not elapsed wall-clock time.
                # Leave ample room for planner/version differences while
                # rejecting full scans of every unrelated journey and event.
                self.assertLessEqual(after, before * 2 + 1000, (before, after))
            finally:
                journal.close()

    def test_newest_adjudicated_google_candidate_never_revives_an_older_candidate(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            try:
                journal.record_outlook(self.google_outlook(key="old-google"), decision("old-google"))
                journal.record_outlook(self.google_outlook(
                    key="new-google", issued="2026-09-15T21:01:00Z",
                    fetched="2026-09-15T21:01:05Z", fix="2026-09-15T21:01:00Z",
                ), decision("new-google"))
                latest = outlook(issued="2026-09-15T21:02:00Z", method="route_history_current", opportunity="latest")
                journal.record_outlook(latest, decision("latest"))
                journal._adjudications.append(
                    status="invalid", reason="user_confirmed_identity_anomaly",
                    service_date="2026-09-15", direction="fromSchool",
                    started_at="2026-09-15T21:00:30Z", ended_at="2026-09-15T21:01:30Z",
                )
                result = journal.current_eta_result(
                    "journey-1", "2026-09-15", "fromSchool", "geofence",
                    now=dt.datetime(2026, 9, 15, 21, 5, tzinfo=UTC),
                )
                self.assertEqual(result["currentOutlook"]["trigger"]["opportunityKey"], "latest")
                self.assertIsNone(result["lastKnownGoogleEstimate"])
            finally:
                journal.close()

    def test_current_eta_uses_issue_order_and_receipt_order_without_reanchoring(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            try:
                latest = self.google_outlook(
                    key="latest", issued="2026-09-15T21:01:00Z",
                    fetched="2026-09-15T21:01:05Z", fix="2026-09-15T21:01:00Z",
                    arrival="2026-09-15T21:11:00Z",
                )
                journal.record_outlook(latest, decision("latest"))
                journal.record_outlook(self.google_outlook(key="late-old-write"), decision("late-old-write"))
                # The receipt is new even though its source fix is old.
                self.telemetry(journal, received="2026-09-15T21:02:00Z",
                               fix="2026-09-15T20:59:00Z", state="stale")
                result = journal.current_eta_result(
                    "journey-1", "2026-09-15", "fromSchool", "geofence",
                    now=dt.datetime(2026, 9, 15, 21, 2, 30, tzinfo=UTC),
                )
                self.assertEqual(result["currentOutlook"]["trigger"]["opportunityKey"], "latest")
                self.assertEqual(result["currentOutlook"]["statusReason"], "newer_adverse_evidence")
                retained = result["lastKnownGoogleEstimate"]
                self.assertEqual(retained["reason"], "gps_stale")
                self.assertEqual(retained["arrivalAt"], "2026-09-15T21:11:00+00:00")
                self.assertEqual(retained["sourceFixAt"], "2026-09-15T21:01:00+00:00")
                self.assertEqual(retained["fetchedAt"], "2026-09-15T21:01:05+00:00")
            finally:
                journal.close()

    def test_schema_v3_missing_traffic_disposition_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            try:
                item = replace(outlook(opportunity="sched:journey-1:geofence:1"), provenance={})
                with self.assertRaisesRegex(ValueError, "provenance.traffic"):
                    journal.record_outlook(item, decision("sched:journey-1:geofence:1"))
            finally:
                journal.close()

    def test_google_traffic_used_round_trips_and_exposes_eta_envelope(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:google"
            provenance = {"traffic": {
                "state": "fresh", "disposition": "used", "reasonCodes": [],
                "provider": "synthetic", "method": "traffic_aware",
                "requestDepartureAt": "2026-09-15T21:00:00Z", "fetchedAt": "2026-09-15T21:00:05Z",
                "sourceFixAt": "2026-09-15T21:00:00Z", "sourceLatitude": 40.1,
                "sourceLongitude": -104.1, "durationSeconds": 600, "destinationIdentity": "opaque",
            }}
            item = replace(
                outlook(opportunity=key, method="google_traffic", estimate=9, arrival_at=dt.datetime(2026, 9, 15, 21, 10, tzinfo=UTC), provenance=provenance),
                candidate_estimates=({"name": "google_traffic", "disposition": "selected", "kind": "point_forecast", "estimateMinutes": 10.0, "arrivalAt": "2026-09-15T21:10:00Z", "lowAt": None, "highAt": None, "reasonCodes": [], "provenanceRef": "traffic"},),
            )
            journal.record_outlook(item, decision(key))
            envelope = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC))
            self.assertEqual(envelope["currentOutlook"]["method"], "google_traffic")
            self.assertIsNone(envelope["lastKnownGoogleEstimate"])
            journal.close()

    def telemetry(self, journal, *, received, fix=None, journey="journey-1", state="fresh", identity="matched", **extra):
        return journal.record_telemetry({
            "observedAt": received, "receivedAt": received, "fixAt": fix or received, "serviceDate": "2026-09-15",
            "direction": "fromSchool", "journeyId": journey, "targetEvent": "geofence",
            "telemetryState": state, "identityEvidenceState": identity, **extra,
        })

    def google_outlook(self, *, journey="journey-1", issued="2026-09-15T21:00:00Z", key="google", fetched="2026-09-15T21:00:05Z", fix="2026-09-15T21:00:00Z", arrival="2026-09-15T21:10:00Z", method="google_traffic"):
        provenance = {"traffic": {
            "state": "fresh", "disposition": "used", "reasonCodes": [], "provider": "synthetic",
            "method": "traffic_aware", "requestDepartureAt": "2026-09-15T21:00:00Z",
            "fetchedAt": fetched, "sourceFixAt": fix, "sourceLatitude": 40.1,
            "sourceLongitude": -104.1, "durationSeconds": 600, "destinationIdentity": "opaque",
        }}
        return replace(
            outlook(journey=journey, issued=issued, opportunity=key, method=method,
                    arrival_at=dt.datetime.fromisoformat(arrival.replace("Z", "+00:00")), provenance=provenance),
            candidate_estimates=({"name": "google_traffic", "disposition": "selected", "kind": "point_forecast", "estimateMinutes": 10.0, "arrivalAt": arrival, "lowAt": None, "highAt": None, "reasonCodes": [], "provenanceRef": "traffic"},),
        )

    def test_curb_outlook_saves_when_geofence_evidence_was_already_aged_at_issue(self):
        # 2026-11-12: a geofence outlook re-read after its traffic reading
        # aged came back "limited" with provenance still "conditional". The
        # curb record derived from it was rejected, which stopped the
        # afternoon collector mid-journey. Any aged re-read has that shape.
        from stoptime.outcomes import _persist_issued_outlook
        from stoptime.sample import _curb_outlook
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite"
            now = dt.datetime(2026, 9, 15, 21, 7, tzinfo=UTC)
            item = self.google_outlook(
                issued="2026-09-15T21:07:00Z", fetched="2026-09-15T21:00:30Z",
                arrival="2026-09-15T21:17:00Z", method="route_traffic_current",
            )
            item.provenance["traffic"]["state"] = "aged_moving"
            item.provenance["gps"] = {"fixAt": "2026-09-15T21:00:00Z"}
            geofence = _persist_issued_outlook(path, item, decision("event:journey-1:geofence:a"), now=now)
            self.assertEqual(geofence.evidence_status, "limited")
            curb = _persist_issued_outlook(
                path, _curb_outlook(geofence, {"median": 1.0, "days": 3}),
                decision("event:journey-1:curb:a"), now=now,
            )
            self.assertEqual(curb.target_event, "curb")
            self.assertIsNotNone(curb.outlook_id)
            self.assertEqual(curb.predicted_arrival_at, geofence.predicted_arrival_at + dt.timedelta(minutes=1))

    def test_conditional_traffic_survives_only_baseline_blocks_and_keeps_expiry(self):
        cases = (
            ({"predictionState": "blocked", "predictionBlockedReason": "insufficient_route_baseline"}, True),
            ({"predictionState": "blocked", "predictionBlockedReason": "awaiting_route_credible_fixes"}, True),
            ({"predictionState": "quarantined", "predictionBlockedReason": "insufficient_route_baseline"}, False),
            ({"predictionState": "invalid", "predictionBlockedReason": "insufficient_route_baseline"}, False),
            ({"predictionState": "blocked", "predictionBlockedReason": "identity_untrusted"}, False),
            ({"identity": "mismatched"}, False),
            ({"targetChanged": True}, False),
            ({"state": "quarantined"}, False),
        )
        for observation, survives in cases:
            with self.subTest(observation=observation), tempfile.TemporaryDirectory() as folder:
                journal = self.open(folder)
                try:
                    item = self.google_outlook(method="route_traffic_conditional")
                    journal.record_outlook(item, decision("google"))
                    self.telemetry(journal, received="2026-09-15T21:00:31Z", **observation)
                    def read(minute):
                        return journal.current_eta_result(
                            "journey-1", "2026-09-15", "fromSchool", "geofence",
                            now=dt.datetime(2026, 9, 15, 21, minute, tzinfo=UTC),
                        )["currentOutlook"]
                    current = read(1)
                    self.assertEqual(current["currentState"], "current" if survives else "expired")
                    if survives:
                        self.assertEqual(current["predictedArrivalAt"], "2026-09-15T21:10:00+00:00")
                        aged = read(4)
                        self.assertEqual(aged["predictedArrivalAt"], current["predictedArrivalAt"])
                        self.assertEqual(aged["evidenceStatus"], "limited")
                        expired = read(11)
                        self.assertEqual(expired["currentState"], "expired")
                        self.assertEqual(expired["statusReason"], "forecast_window_passed")
                    else:
                        self.assertIsNone(current["predictedArrivalAt"])
                finally:
                    journal.close()

    def test_current_eta_returns_latest_emitted_forecast_without_method_priority(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_outlook(self.google_outlook(key="google"), decision("google"))
            ordinary = outlook(issued="2026-09-15T21:01:00Z", opportunity="ordinary")
            journal.record_outlook(ordinary, decision("ordinary"))
            result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 1, 30, tzinfo=UTC))
            self.assertEqual(result["currentOutlook"]["method"], "historical_route")
            self.assertIsNone(result["lastKnownGoogleEstimate"])
            journal.close()

    def test_current_eta_preserves_stale_google_as_last_known(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_outlook(self.google_outlook(key="google"), decision("google"))
            result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 4, tzinfo=UTC))
            self.assertEqual(result["currentOutlook"]["currentState"], "expired")
            self.assertEqual(result["lastKnownGoogleEstimate"]["reason"], "traffic_stale")
            self.assertEqual(result["lastKnownGoogleEstimate"]["arrivalAt"], "2026-09-15T21:10:00+00:00")
            journal.close()

    def test_current_eta_overdue_last_known_keeps_original_arrival(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_outlook(self.google_outlook(key="google"), decision("google"))
            result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 11, tzinfo=UTC))
            self.assertEqual(result["lastKnownGoogleEstimate"]["state"], "overdue")
            self.assertEqual(result["lastKnownGoogleEstimate"]["reason"], "arrival_unknown")
            self.assertEqual(result["lastKnownGoogleEstimate"]["arrivalAt"], "2026-09-15T21:10:00+00:00")
            journal.close()

    def test_current_eta_spatial_incompatibility_preserves_original_google_clocks(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_outlook(self.google_outlook(key="google"), decision("google"))
            spatial = outlook(issued="2026-09-15T21:01:00Z", opportunity="spatial", method="historical_route", provenance={"traffic": {"state": "stale", "disposition": "excluded", "reasonCodes": ["traffic_spatially_incompatible"]}})
            journal.record_outlook(spatial, decision("spatial"))
            result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 2, tzinfo=UTC))
            self.assertNotEqual(result["currentOutlook"]["method"], "google_traffic")
            fallback = result["lastKnownGoogleEstimate"]
            self.assertEqual(fallback["reason"], "spatially_incompatible")
            self.assertEqual(fallback["requestDepartureAt"], "2026-09-15T21:00:00+00:00")
            self.assertEqual(fallback["sourceFixAt"], "2026-09-15T21:00:00+00:00")
            journal.close()

    def test_current_eta_route_only_block_is_soft(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_outlook(self.google_outlook(key="google"), decision("google"))
            self.telemetry(journal, received="2026-09-15T21:01:00Z", predictionState="blocked", predictionBlockedReason="route_deviation")
            result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 2, tzinfo=UTC))
            self.assertEqual(result["lastKnownGoogleEstimate"]["reason"], "route_deviation")
            journal.close()

    def test_current_eta_hard_safety_classes_suppress_last_known(self):
        cases = [
            ("identity mismatch", {"identity": "mismatched"}, None),
            ("identity quarantine", {"identity": "quarantined"}, None),
            ("assignment change", {"assignmentChanged": True}, None),
            ("target change", {"targetChanged": True}, None),
            ("invalid telemetry", {"invalidTelemetry": True}, None),
            ("terminal event", None, "collection_ended"),
        ]
        for label, telemetry_kwargs, event_type in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as folder:
                journal = self.open(folder)
                journal.record_outlook(self.google_outlook(key="google"), decision("google"))
                if telemetry_kwargs is not None:
                    self.telemetry(journal, received="2026-09-15T21:01:00Z", **telemetry_kwargs)
                else:
                    journal.record_event(event_type, occurred_at="2026-09-15T21:01:00Z", journey_id="journey-1", service_date="2026-09-15", direction="fromSchool")
                result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 2, tzinfo=UTC))
                self.assertIsNone(result["lastKnownGoogleEstimate"])
                journal.close()

    def test_current_eta_newest_google_wins_but_invalid_newest_does_not_revive_older(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_outlook(self.google_outlook(key="old"), decision("old"))
            newest = self.google_outlook(issued="2026-09-15T21:01:00Z", key="new", arrival="2026-09-15T21:20:00Z", fetched="2026-09-15T21:01:05Z", fix="2026-09-15T21:01:00Z")
            journal.record_outlook(newest, decision("new"))
            result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 2, tzinfo=UTC))
            self.assertEqual(result["currentOutlook"]["predictedArrivalAt"], "2026-09-15T21:20:00+00:00")
            journal._adjudications.append(status="invalid", reason="user_confirmed_identity_anomaly", journey_id="journey-1")
            result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 2, tzinfo=UTC))
            self.assertIsNone(result["lastKnownGoogleEstimate"])
            journal.close()

    def test_current_eta_never_crosses_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_outlook(self.google_outlook(key="google"), decision("google"))
            for scope in (("other", "2026-09-15", "fromSchool", "geofence"), ("journey-1", "2026-09-16", "fromSchool", "geofence"), ("journey-1", "2026-09-15", "toSchool", "geofence"), ("journey-1", "2026-09-15", "fromSchool", "curb")):
                self.assertIsNone(journal.current_eta_result(*scope, now=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC)))
            journal.close()

    def test_current_eta_adjusted_row_retains_raw_google_without_duplicate_and_after_expiry(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            adjusted = self.google_outlook(key="adjusted", method="traffic_adjusted_route")
            journal.record_outlook(adjusted, decision("adjusted"))
            current = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC))
            self.assertEqual(current["currentOutlook"]["method"], "traffic_adjusted_route")
            self.assertIsNone(current["lastKnownGoogleEstimate"])
            expired = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 4, tzinfo=UTC))
            self.assertEqual(expired["lastKnownGoogleEstimate"]["method"], "google_traffic")
            self.assertEqual(expired["lastKnownGoogleEstimate"]["arrivalAt"], "2026-09-15T21:10:00+00:00")
            journal.close()

    def test_current_eta_observed_arrival_forecast_suppresses_google_tail(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_outlook(self.google_outlook(key="google"), decision("google"))
            observed = outlook(issued="2026-09-15T21:01:00Z", opportunity="arrival", kind="observed_arrival", method="observed_arrival", estimate=None, arrival_at=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC), status_reason="arrival_confirmed")
            journal.record_outlook(observed, decision("arrival"))
            result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 2, tzinfo=UTC))
            self.assertEqual(result["currentOutlook"]["outlookKind"], "observed_arrival")
            self.assertIsNone(result["lastKnownGoogleEstimate"])
            journal.close()

    def test_current_eta_overdue_status_keeps_older_google_as_last_known(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_outlook(self.google_outlook(key="google"), decision("google"))
            overdue = outlook(issued="2026-09-15T21:01:00Z", opportunity="overdue", kind="overdue_arrival_unknown", method="historical_route", estimate=None, status_reason="arrival_unknown")
            journal.record_outlook(overdue, decision("overdue"))
            result = journal.current_eta_result("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 5, tzinfo=UTC))
            self.assertEqual(result["currentOutlook"]["outlookKind"], "overdue_arrival_unknown")
            self.assertEqual(result["lastKnownGoogleEstimate"]["method"], "google_traffic")
            self.assertEqual(result["lastKnownGoogleEstimate"]["arrivalAt"], "2026-09-15T21:10:00+00:00")
            journal.close()

    def test_legacy_outcome_schema_migrates_without_rewriting_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "legacy.sqlite"
            db = sqlite3.connect(path)
            db.execute(
                "CREATE TABLE outcomes (id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, service_date TEXT, direction TEXT, target_event TEXT, actual_at TEXT NOT NULL, source TEXT NOT NULL, uncertainty_minutes REAL, correction_of TEXT, created_at TEXT NOT NULL)"
            )
            db.execute(
                "INSERT INTO outcomes VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("legacy-outcome", "2026-09-15T21:00:00+00:00", "2026-09-15", "afternoon", "curb", "2026-09-15T21:05:00+00:00", "user", None, None, "legacy-created"),
            )
            db.commit(); db.close()
            journal = Journal(path)
            new_id = journal.record_outcome("2026-09-15T21:15:00Z", service_date="2026-09-15", direction="fromSchool", target_event="curb", journey_id="j1")
            rows = journal.outcomes()
            columns = {item[1] for item in journal._db.execute("PRAGMA table_info(outcomes)")}
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["direction"], "fromSchool")
            self.assertEqual(rows[0]["created_at"], "legacy-created")
            self.assertEqual(rows[1]["id"], new_id)
            self.assertIn("unmatched_reason", columns)
            journal.close()

    def test_adjudication_dynamically_suppresses_current_and_score_but_retains_row(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            journal = self.open(folder)
            key = "sched:j1:geofence:1"
            journal.record_outlook(outlook(journey="j1", opportunity=key), decision(key))
            journal.record_outcome("2026-09-15T21:10:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j1")
            self.assertEqual(journal.score()["forecasts"], 1)
            self.assertIsNotNone(journal.latest_current_outlook("j1", "2026-09-15", "fromSchool", "geofence"))
            JourneyAdjudicationLedger(root / "adjudications.jsonl").append(status="invalid", reason="user_confirmed_identity_anomaly", journey_id="j1")
            self.assertIsNone(journal.latest_current_outlook("j1", "2026-09-15", "fromSchool", "geofence"))
            self.assertEqual(journal.score()["forecasts"], 0)
            self.assertEqual(journal.identity_anomaly_summary()["identityAnomalies"], 1)
            self.assertEqual(journal._db.execute("SELECT estimate_minutes FROM forecasts").fetchone()[0], 10.0)
            journal.close()

    def test_latest_gps_fix_orders_by_fix_time_not_receipt_time(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            self.telemetry(journal, received="2026-09-15T21:00:00Z", fix="2026-09-15T21:00:00Z", busLatitude=40.1, busLongitude=-104.1)
            self.telemetry(journal, received="2026-09-15T21:02:00Z", fix="2026-09-15T20:59:00Z", busLatitude=40.2, busLongitude=-104.2)
            latest = journal.latest_gps_fix("fromSchool", service_date="2026-09-15", journey_id="journey-1")
            self.assertEqual(latest["fix_at"], "2026-09-15T21:00:00+00:00")
            self.assertEqual(latest["bus_latitude"], 40.1)
            self.assertEqual(journal.latest_received_observation("fromSchool", service_date="2026-09-15", journey_id="journey-1")["issued_at"], "2026-09-15T21:02:00+00:00")
            journal.close()

    def test_newer_no_fix_observation_suppresses_older_outlook(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            self.telemetry(journal, received="2026-09-15T21:00:00Z", journey="j1", busLatitude=40.1, busLongitude=-104.1)
            key = "sched:j1:geofence:1"
            journal.record_outlook(outlook(journey="j1", opportunity=key), decision(key))
            self.telemetry(journal, received="2026-09-15T21:01:00Z", journey="j1", state="no_current_fix")
            self.assertIsNone(journal.latest_current_outlook("j1", "2026-09-15", "fromSchool", "geofence"))
            self.assertEqual(journal.latest_gps_fix("fromSchool", service_date="2026-09-15", journey_id="j1")["issued_at"], "2026-09-15T21:00:00+00:00")
            journal.close()

    def test_receipt_time_defaults_to_journal_clock_and_preserves_observed_time(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            observed = "2020-01-02T03:04:05Z"
            journal.record_telemetry({
                "observedAt": observed, "fixAt": observed, "serviceDate": "2020-01-02",
                "direction": "fromSchool", "journeyId": "j1", "targetEvent": "geofence",
                "telemetryState": "fresh", "identityEvidenceState": "trusted",
            })
            latest = journal.latest_received_observation("fromSchool", service_date="2020-01-02", journey_id="j1")
            self.assertNotEqual(latest["issued_at"], observed.replace("Z", "+00:00"))
            self.assertEqual(latest["provenance"]["gps"]["observedAt"], observed.replace("Z", "+00:00"))
            stored = journal._db.execute("SELECT forecast_eligible, abstention_reason FROM forecasts").fetchone()
            self.assertIsNone(stored["forecast_eligible"])
            self.assertIsNone(stored["abstention_reason"])
            journal.close()

    def test_same_second_receipt_order_only_invalidates_after_outlook(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            received = "2026-09-15T21:00:00Z"
            self.telemetry(journal, received=received, journey="j1")
            key = "sched:j1:geofence:1"
            journal.record_outlook(outlook(journey="j1", issued=received, opportunity=key), decision(key))
            self.assertIsNotNone(journal.latest_current_outlook("j1", "2026-09-15", "fromSchool", "geofence"))
            self.telemetry(journal, received=received, journey="j1", identity="quarantined")
            self.assertIsNone(journal.latest_current_outlook("j1", "2026-09-15", "fromSchool", "geofence"))
            journal.close()

    def test_strict_timestamps_local_clock_and_private_append_only_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite"
            journal = Journal(path)
            with self.assertRaises(ValueError):
                journal.record_telemetry({"observedAt": "2026-09-15T21:00:00", "direction": "fromSchool"})
            outcome_id = journal.record_outcome("07:30", service_date="2026-09-15", source="user")
            self.assertEqual(journal.outcomes()[0]["actual_at"], "2026-09-15T12:30:00+00:00")
            self.assertEqual(journal.outcomes()[0]["id"], outcome_id)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            with self.assertRaises(sqlite3.DatabaseError):
                journal._db.execute("DELETE FROM outcomes")
            journal.close()
            link = Path(folder) / "link.sqlite"
            link.symlink_to(path)
            with self.assertRaises(OSError):
                Journal(link)

    def test_migration_preserves_legacy_rows_as_unknown(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "legacy.sqlite"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE forecasts (id TEXT PRIMARY KEY, issued_at TEXT NOT NULL, fix_at TEXT, service_date TEXT, direction TEXT, target_event TEXT, model_version TEXT, estimate_minutes REAL, lower_minutes REAL, upper_minutes REAL, telemetry_state TEXT, candidates_json TEXT, collection_phase TEXT, geofence_departure_observed INTEGER, arrival_confirmed INTEGER, predicted_arrival_at TEXT, target_latitude REAL, target_longitude REAL, schema_version INTEGER, bus_latitude REAL, bus_longitude REAL, created_at TEXT NOT NULL)")
            db.execute("INSERT INTO forecasts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("legacy-id", "2026-09-15T21:00:00+00:00", "2026-09-15T20:59:00+00:00", "2026-09-15", "afternoon", "geofence", "old", 10, None, None, "fresh", None, "tracking", None, None, "2026-09-15T21:10:00+00:00", None, None, 1, None, None, "created"))
            db.commit(); db.close()
            journal = Journal(path)
            row = journal._storage_row(journal._db.execute("SELECT * FROM forecasts WHERE id='legacy-id'").fetchone())
            self.assertEqual(row["direction"], "fromSchool")
            decoded = journal._outlook_dict(journal._db.execute("SELECT * FROM forecasts WHERE id='legacy-id'").fetchone())
            self.assertEqual(decoded["statusReason"], "legacy_unknown_provenance")
            columns = {item[1] for item in journal._db.execute("PRAGMA table_info(forecasts)")}
            self.assertTrue({"outlook_kind", "status_reason", "opportunity_key", "provenance_json", "trigger_causes_json"} <= columns)
            journal.close()

    def test_json_allowlist_and_size_rejection(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            base = outlook(opportunity="sched:journey-1:geofence:1")
            invalid = replace(base, provenance={"notAllowed": True})
            with self.assertRaises(ValueError): journal.record_outlook(invalid, decision("sched:journey-1:geofence:1"))
            invalid = replace(base, candidate_estimates=({"name": "x", "disposition": "selected", "kind": "point_forecast", "unknown": "x"},))
            with self.assertRaises(ValueError): journal.record_outlook(invalid, decision("sched:journey-1:geofence:1"))
            invalid = replace(base, status_reason="x" * 100)
            with self.assertRaises(ValueError): journal.record_outlook(invalid, decision("sched:journey-1:geofence:1"))
            with self.assertRaises(ValueError): journal.record_telemetry({"forecastEligible": False})
            journal.close()

    def test_candidate_provenance_and_trigger_round_trip_losslessly(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:1"
            candidate = {
                "name": "historical_route", "disposition": "selected", "kind": "point_forecast",
                "estimateMinutes": 10.0, "arrivalAt": "2026-09-15T21:10:00Z",
                "lowAt": "2026-09-15T21:08:00Z", "highAt": "2026-09-15T21:12:00Z",
                "reasonCodes": [], "provenanceRef": "history",
            }
            item = replace(
                outlook(opportunity=key),
                calibration={"state": "not_released", "version": "eta-history-1", "nominalCoveragePercent": None, "cohort": None},
                candidate_estimates=(candidate,),
                provenance={
                    "history": {"cutoffDate": "2026-09-15", "comparableJourneys": 2, "routeVariantState": "consistent", "residualJourneys": 2},
                    "traffic": {"state": "unavailable", "disposition": "unavailable", "reasonCodes": ["traffic_not_collected"]},
                },
            )
            receipt = journal.record_outlook(item, decision(key))
            current = journal.latest_current_outlook(
                "journey-1", "2026-09-15", "fromSchool", "geofence",
                now=dt.datetime(2026, 9, 15, 21, 5, tzinfo=UTC),
            )
            self.assertEqual(current["outlookId"], receipt["id"])
            self.assertEqual(current["method"], "historical_route")
            self.assertEqual(current["calibration"]["version"], "eta-history-1")
            self.assertEqual(current["candidateEstimates"][0]["name"], "historical_route")
            self.assertEqual(current["candidateEstimates"][0]["arrivalAt"], "2026-09-15T21:10:00+00:00")
            self.assertEqual(current["provenance"]["history"]["comparableJourneys"], 2)
            self.assertIsNone(current["confidencePercent"])
            encoded = json.loads(journal._db.execute("SELECT candidates_json FROM forecasts").fetchone()[0])
            self.assertEqual(encoded["version"], 1)
            self.assertEqual(encoded["items"][0]["provenanceRef"], "history")
            stored = journal._db.execute("SELECT model_version, prediction_method FROM forecasts").fetchone()
            self.assertEqual(stored["model_version"], "eta-history-1")
            self.assertEqual(stored["prediction_method"], "historical_route")
            legacy_fields = journal._db.execute("SELECT forecast_eligible, abstention_reason FROM forecasts").fetchone()
            self.assertIsNone(legacy_fields["forecast_eligible"])
            self.assertIsNone(legacy_fields["abstention_reason"])
            journal.close()

    def test_first_write_wins_for_same_slot_with_different_fix(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:10"
            first = journal.record_outlook(outlook(issued="2026-09-15T21:00:00Z", opportunity=key, estimate=10), decision(key))
            second = journal.record_outlook(outlook(issued="2026-09-15T21:00:30Z", opportunity=key, estimate=4), decision(key))
            self.assertTrue(first["inserted"]); self.assertFalse(second["inserted"])
            self.assertEqual(first["id"], second["id"])
            journal.close()

    def test_current_view_redacts_owner_only_traffic_coordinates(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:10"
            provenance = {"traffic": {"state": "fresh", "disposition": "used", "reasonCodes": [], "provider": "synthetic", "method": "traffic_aware", "requestDepartureAt": "2026-09-15T21:00:00Z", "fetchedAt": "2026-09-15T21:00:00Z", "sourceFixAt": "2026-09-15T21:00:00Z", "sourceLatitude": 40.1, "sourceLongitude": -104.1, "durationSeconds": 300, "roadMiles": 2.0, "destinationIdentity": "opaque"}}
            journal.record_outlook(outlook(opportunity=key, method="traffic_adjusted_route", provenance=provenance), decision(key))
            result = journal.latest_current_outlook("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC))
            self.assertIsNone(result["provenance"]["traffic"]["sourceLatitude"])
            self.assertIsNone(result["provenance"]["traffic"]["sourceLongitude"])
            self.assertTrue(result["provenance"]["coordinatesRedacted"])
            raw = json.loads(journal._db.execute("SELECT provenance_json FROM forecasts").fetchone()[0])
            self.assertEqual(raw["traffic"]["sourceLatitude"], 40.1)
            journal.close()

    def test_traffic_disposition_contract_round_trips_used_excluded_and_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:traffic-used"
            provenance = {"traffic": {
                "state": "fresh", "disposition": "used", "reasonCodes": [],
                "provider": "synthetic", "method": "traffic_aware",
                "requestDepartureAt": "2026-09-15T21:00:00Z",
                "fetchedAt": "2026-09-15T21:00:00Z", "sourceFixAt": "2026-09-15T20:59:00Z",
                "sourceLatitude": 40.1, "sourceLongitude": -104.1,
                "durationSeconds": 300, "destinationIdentity": "opaque",
                "budget": {"attempts": 2, "maxAttempts": 20, "remaining": 18},
                "refresh": {"intervalSeconds": 360, "maxAgeSeconds": 180},
            }}
            receipt = journal.record_outlook(
                outlook(opportunity=key, method="traffic_adjusted_route", provenance=provenance), decision(key)
            )
            current = journal.outlook_by_id(receipt["id"])
            traffic = current["provenance"]["traffic"]
            self.assertEqual(traffic["disposition"], "used")
            self.assertEqual(traffic["reasonCodes"], [])
            self.assertEqual(traffic["budget"]["remaining"], 18)
            self.assertEqual(traffic["refresh"]["maxAgeSeconds"], 180)
            self.assertIsNone(traffic["sourceLatitude"])
            journal.close()

    def test_remaining_journey_and_sequential_traffic_provenance_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:remaining-chain"
            provenance = {
                "remainingJourney": {
                    "compositionVersion": "remaining-v1",
                    "sampleJourneys": 12,
                    "conditionalDwellJourneys": 8,
                    "legJourneys": 10,
                    "includedComponents": ["leg_travel", "stop_dwell"],
                    "unsupportedComponents": ["future_traffic"],
                    "coveredLegs": ["leg-1"],
                    "uncoveredLegs": ["leg-2"],
                    "trafficCoverage": {
                        "state": "partial", "percent": 50,
                        "coveredLegs": ["leg-1"], "uncoveredLegs": ["leg-2"],
                    },
                    "correlation": "whole_journey_samples",
                    "uncertaintyState": "provisional",
                    "anchorAt": "2026-09-15T21:01:00Z",
                    "selectedRemainingSeconds": 319.75,
                    "aggregationRule": "weighted_quantile_adjusted_v4",
                    "departureBasis": "not_used",
                },
                "traffic": {
                    "state": "unavailable", "disposition": "unavailable",
                    "reasonCodes": ["traffic_not_collected"],
                    "requestShape": "leg_route", "sourceKind": "current_fix",
                    "stageAtSource": "upstream", "representedLegs": ["leg-1"],
                    "projectedLegs": ["leg-2"], "unsupportedLegs": ["leg-3"],
                    "expectedDepartureAt": "2026-09-15T21:03:00Z",
                    "departureBucket": "2026-09-15T21:03:00Z/180",
                    "originArrivalAt": "2026-09-15T21:01:00Z",
                    "coverageState": "partial", "departureHorizonSeconds": 600,
                },
            }
            journal.record_outlook(outlook(opportunity=key, provenance=provenance), decision(key))
            current = journal.current_eta_result(
                "journey-1", "2026-09-15", "fromSchool", "geofence",
                now=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC),
            )
            self.assertEqual(current["currentOutlook"]["provenance"]["remainingJourney"]["legJourneys"], 10)
            remaining = current["currentOutlook"]["provenance"]["remainingJourney"]
            self.assertEqual(remaining["anchorAt"], "2026-09-15T21:01:00+00:00")
            self.assertEqual(remaining["selectedRemainingSeconds"], 319.75)
            self.assertEqual(remaining["aggregationRule"], "weighted_quantile_adjusted_v4")
            self.assertEqual(remaining["departureBasis"], "not_used")
            from stoptime.dashboard import _public_provenance
            public = _public_provenance(current["currentOutlook"]["provenance"])["remainingJourney"]
            for key in ("anchorAt", "selectedRemainingSeconds", "aggregationRule", "departureBasis"):
                self.assertNotIn(key, public)
            self.assertEqual(current["currentOutlook"]["provenance"]["traffic"]["requestShape"], "leg_route")
            self.assertEqual(current["currentOutlook"]["provenance"]["traffic"]["departureHorizonSeconds"], 600.0)
            journal.close()

    def test_remaining_journey_and_sequential_traffic_provenance_fail_closed(self):
        cases = [
            ("remainingJourney", {"remainingJourney": {"unknown": True}}),
            ("traffic unknown", {"traffic": {"state": "unavailable", "disposition": "unavailable", "reasonCodes": ["traffic_not_collected"], "unknown": True}}),
            ("timestamp", {"traffic": {"state": "unavailable", "disposition": "unavailable", "reasonCodes": ["traffic_not_collected"], "expectedDepartureAt": "not-a-time"}}),
            ("number", {"remainingJourney": {"sampleJourneys": float("nan")}}),
            ("array", {"remainingJourney": {"includedComponents": ["leg"] * 65}}),
            ("geometry", {"traffic": {"state": "unavailable", "disposition": "unavailable", "reasonCodes": ["traffic_not_collected"], "representedLegs": [{"latitude": 40.1, "longitude": -104.1}]}}),
            ("coordinate text", {"remainingJourney": {"coveredLegs": ["40.1000,-104.1000"]}}),
            ("naive anchor", {"remainingJourney": {"anchorAt": "2026-09-15T21:01:00"}}),
            ("bad anchor", {"remainingJourney": {"anchorAt": "invalid"}}),
            ("negative duration", {"remainingJourney": {"selectedRemainingSeconds": -1}}),
            ("nan duration", {"remainingJourney": {"selectedRemainingSeconds": float("nan")}}),
            ("null anchor", {"remainingJourney": {"anchorAt": None}}),
            ("infinite duration", {"remainingJourney": {"selectedRemainingSeconds": float("inf")}}),
            ("boolean duration", {"remainingJourney": {"selectedRemainingSeconds": True}}),
            ("unknown rule", {"remainingJourney": {"aggregationRule": "median_of_medians"}}),
            ("unknown departure", {"remainingJourney": {"departureBasis": "observed"}}),
        ]
        for label, provenance in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as folder:
                journal = self.open(folder)
                with self.assertRaises(ValueError):
                    journal.record_outlook(outlook(opportunity=f"sched:journey-1:geofence:{label}", provenance=provenance), decision(f"sched:journey-1:geofence:{label}"))
                journal.close()

    def test_released_calibration_and_target_hash_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            target_hash = "a" * 64
            calibration = {
                "state": "released",
                "version": "continuous-eta-v1",
                "nominalCoveragePercent": 80.0,
                "cohort": None,
                "policyVersion": "continuous-eta-policy-v1",
                "bundleVersion": "bundle-" + "b" * 64,
                "scope": {
                    "direction": "fromSchool",
                    "targetEvent": "geofence",
                    "targetIdentity": target_hash,
                },
                "cutoffs": {
                    "training": "2026-09-14",
                    "feature": "2026-09-14T15:00:00Z",
                },
                "finalLegOffsetApplied": True,
                "intervalApplied": True,
            }
            item = outlook(
                opportunity="sched:journey-1:geofence:released-calibration",
                calibration=calibration,
                provenance={"calibration": calibration, "target": {"identityHash": target_hash}},
            )
            journal.record_outlook(item, decision("sched:journey-1:geofence:released-calibration"))
            current = journal.current_eta_result(
                "journey-1", "2026-09-15", "fromSchool", "geofence",
                now=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC),
            )
            persisted = current["currentOutlook"]
            self.assertEqual(persisted["calibration"]["policyVersion"], "continuous-eta-policy-v1")
            self.assertEqual(persisted["calibration"]["bundleVersion"], "bundle-" + "b" * 64)
            self.assertEqual(persisted["calibration"]["scope"]["targetIdentity"], target_hash)
            self.assertEqual(persisted["calibration"]["cutoffs"]["training"], "2026-09-14")
            self.assertTrue(persisted["calibration"]["finalLegOffsetApplied"])
            self.assertTrue(persisted["calibration"]["intervalApplied"])
            self.assertEqual(persisted["provenance"]["target"]["identityHash"], target_hash)
            journal.close()

    def test_calibration_and_target_hash_reject_unbounded_or_raw_values(self):
        target_hash = "a" * 64
        valid_calibration = {
            "state": "released", "version": "continuous-eta-v1",
            "nominalCoveragePercent": 80.0, "cohort": None,
            "policyVersion": "continuous-eta-policy-v1", "bundleVersion": "bundle-" + "b" * 64,
            "scope": {"direction": "fromSchool", "targetEvent": "geofence", "targetIdentity": target_hash},
            "cutoffs": {"training": "2026-09-14", "feature": "2026-09-14T15:00:00Z"},
            "finalLegOffsetApplied": True, "intervalApplied": False,
        }
        cases = [
            ("calibration unknown", {"calibration": dict(valid_calibration, unexpected=True)}),
            ("released missing cutoffs", {"calibration": dict(valid_calibration, cutoffs=None)}),
            ("scope raw journey", {"calibration": dict(valid_calibration, scope={"direction": "fromSchool", "targetEvent": "geofence", "journeyId": "student-1"})}),
            ("scope coordinates", {"calibration": dict(valid_calibration, scope={"direction": "fromSchool", "targetEvent": "geofence", "targetIdentity": "geo:40.1000,-104.1000"})}),
            ("nonfinite coverage", {"calibration": dict(valid_calibration, nominalCoveragePercent=float("nan"))}),
            ("nonboolean applied", {"calibration": dict(valid_calibration, intervalApplied=1)}),
            ("target raw identifier", {"target": {"identityHash": "student-1"}}),
            ("target coordinate", {"target": {"identityHash": "40.1000,-104.1000"}}),
            ("target unknown", {"target": {"identityHash": target_hash, "stopId": "stop-1"}}),
        ]
        for label, provenance in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as folder:
                journal = self.open(folder)
                calibration = provenance.get("calibration", valid_calibration)
                with self.assertRaises(ValueError):
                    journal.record_outlook(
                        outlook(
                            opportunity=f"sched:journey-1:geofence:calibration-{label}",
                            calibration=calibration,
                            provenance=dict(provenance),
                        ),
                        decision(f"sched:journey-1:geofence:calibration-{label}"),
                    )
                journal.close()

    def test_fresh_non_used_traffic_requires_excluded_reason(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:traffic-excluded"
            traffic = {"state": "fresh", "disposition": "excluded", "reasonCodes": ["traffic_not_selected"]}
            item = replace(outlook(opportunity=key, provenance={"traffic": traffic}), method="historical_route")
            journal.record_outlook(item, decision(key))
            result = journal.latest_current_outlook("journey-1", "2026-09-15", "fromSchool", "geofence")
            self.assertEqual(result["provenance"]["traffic"]["disposition"], "excluded")
            self.assertEqual(result["provenance"]["traffic"]["reasonCodes"], ["traffic_not_selected"])
            journal.close()

    def test_traffic_semantic_mismatches_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:traffic-invalid"
            used_on_history = replace(outlook(opportunity=key, method="historical_route", provenance={
                "traffic": {"state": "fresh", "disposition": "used", "reasonCodes": [], "method": "traffic_aware"}
            }))
            with self.assertRaises(ValueError): journal.record_outlook(used_on_history, decision(key))
            missing_reason = replace(outlook(opportunity=key, provenance={
                "traffic": {"state": "fresh", "disposition": "excluded", "reasonCodes": []}
            }))
            with self.assertRaises(ValueError): journal.record_outlook(missing_reason, decision(key))
            journal.close()

    def test_unavailable_degraded_traffic_is_explicit(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:traffic-unavailable"
            item = replace(outlook(opportunity=key, method="historical_route", provenance={
                "traffic": {"state": "degraded", "disposition": "unavailable", "reasonCodes": ["traffic_budget_gap"]}
            }))
            journal.record_outlook(item, decision(key))
            current = journal.latest_current_outlook("journey-1", "2026-09-15", "fromSchool", "geofence")
            self.assertEqual(current["provenance"]["traffic"]["state"], "degraded")
            self.assertEqual(current["provenance"]["traffic"]["disposition"], "unavailable")
            journal.close()

    def test_elapsed_display_keeps_original_bounds_when_point_edge_has_passed(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:11"
            low = dt.datetime(2026, 9, 15, 21, 5, tzinfo=UTC)
            high = dt.datetime(2026, 9, 15, 21, 15, tzinfo=UTC)
            item = outlook(opportunity=key, low=low, high=high)
            journal.record_outlook(item, decision(key))
            current = journal.latest_current_outlook("journey-1", "2026-09-15", "fromSchool", "geofence", now=dt.datetime(2026, 9, 15, 21, 10, tzinfo=UTC))
            self.assertEqual(current["currentState"], "current")
            self.assertIsNone(current["estimateMinutes"])
            self.assertEqual(current["predictedArrivalLowAt"], "2026-09-15T21:05:00+00:00")
            self.assertEqual(current["predictedArrivalHighAt"], "2026-09-15T21:15:00+00:00")
            journal.close()

    def test_read_time_expiry_suppresses_point_after_high_edge_without_rewriting(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:journey-1:geofence:12"
            low = dt.datetime(2026, 9, 15, 21, 5, tzinfo=UTC)
            high = dt.datetime(2026, 9, 15, 21, 15, tzinfo=UTC)
            receipt = journal.record_outlook(outlook(opportunity=key, low=low, high=high), decision(key))
            active = journal.outlook_by_id(receipt["id"], now=dt.datetime(2026, 9, 15, 21, 10, tzinfo=UTC))
            self.assertEqual(active["currentState"], "current")
            expired = journal.outlook_by_id(receipt["id"], now=dt.datetime(2026, 9, 15, 21, 16, tzinfo=UTC))
            self.assertEqual(expired["currentState"], "expired")
            self.assertEqual(expired["statusReason"], "forecast_window_passed")
            self.assertIsNone(expired["estimateMinutes"])
            self.assertIsNone(expired["predictedArrivalHighAt"])
            stored = journal._db.execute("SELECT estimate_minutes,upper_minutes FROM forecasts WHERE id=?", (receipt["id"],)).fetchone()
            self.assertEqual(stored["estimate_minutes"], 10.0)
            self.assertEqual(stored["upper_minutes"], 15.0)
            journal.close()

    def test_bounds_and_declared_schedule_expire_at_their_high_edge(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            low = dt.datetime(2026, 9, 15, 21, 5, tzinfo=UTC)
            high = dt.datetime(2026, 9, 15, 21, 15, tzinfo=UTC)
            bounds_key = "sched:journey-1:geofence:13"
            bounds = journal.record_outlook(outlook(opportunity=bounds_key, kind="bounds_only", method="historical_route", estimate=None, low=low, high=high), decision(bounds_key))
            bounds_view = journal.outlook_by_id(bounds["id"], now=dt.datetime(2026, 9, 15, 21, 16, tzinfo=UTC))
            self.assertEqual(bounds_view["currentState"], "expired")
            self.assertEqual(bounds_view["statusReason"], "forecast_window_passed")
            self.assertIsNone(bounds_view["predictedArrivalLowAt"])
            schedule_key = "sched:journey-1:geofence:14"
            schedule = journal.record_outlook(outlook(issued="2026-09-15T21:00:00Z", opportunity=schedule_key, kind="declared_schedule", method="declared_schedule", estimate=None, arrival_at=dt.datetime(2026, 9, 15, 21, 10, tzinfo=UTC), status_reason="schedule_only"), decision(schedule_key))
            schedule_view = journal.outlook_by_id(schedule["id"], now=dt.datetime(2026, 9, 15, 21, 11, tzinfo=UTC))
            self.assertEqual(schedule_view["outlookKind"], "declared_schedule")
            self.assertEqual(schedule_view["currentState"], "expired")
            self.assertEqual(schedule_view["statusReason"], "schedule_passed")
            self.assertIsNone(schedule_view["predictedArrivalAt"])
            journal.close()

    def test_traffic_expiry_requires_fresh_fetch_and_source_fix(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            for key, fetched, source_fix in (
                ("sched:journey-1:geofence:15", "2026-09-15T21:00:00Z", "2026-09-15T21:03:00Z"),
                ("sched:journey-1:geofence:16", "2026-09-15T21:03:00Z", "2026-09-15T21:00:00Z"),
            ):
                provenance = {"traffic": {"state": "fresh", "disposition": "used", "reasonCodes": [], "provider": "synthetic", "method": "traffic_aware", "requestDepartureAt": "2026-09-15T21:00:00Z", "fetchedAt": fetched, "sourceFixAt": source_fix, "sourceLatitude": 40.1, "sourceLongitude": -104.1, "durationSeconds": 300, "destinationIdentity": "opaque"}}
                receipt = journal.record_outlook(outlook(opportunity=key, method="traffic_adjusted_route", provenance=provenance), decision(key))
                view = journal.outlook_by_id(receipt["id"], now=dt.datetime(2026, 9, 15, 21, 4, tzinfo=UTC))
                self.assertEqual(view["currentState"], "expired")
                self.assertEqual(view["statusReason"], "evidence_expired")
            journal.close()

    def test_variant_validation_and_exact_reused_outlook_linkage(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            first_key = "sched:journey-1:geofence:17"
            first = journal.record_outlook(outlook(opportunity=first_key), decision(first_key))
            invalid = outlook(opportunity="sched:journey-1:geofence:18", kind="insufficient_evidence", method="historical_route", estimate=10.0, status_reason="insufficient_history")
            with self.assertRaises(ValueError):
                journal.record_outlook(invalid, decision("sched:journey-1:geofence:18"))
            second_key = "event:journey-1:geofence:19"
            reused_decision = IssueDecision(True, True, primary_cause="route_event", causes=("route_event",), opportunity_key=second_key, evidence_reused=True)
            second = journal.record_outlook(replace(outlook(issued="2026-09-15T21:01:00Z", opportunity=second_key), evidence_reused=True), reused_decision)
            self.assertEqual(journal.latest_current_outlook("journey-1", "2026-09-15", "fromSchool", "geofence")["outlookId"], second["id"])
            exact = journal.outlook_by_id(first["id"], now=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC))
            self.assertEqual(exact["outlookId"], first["id"])
            issued = journal.outlook_by_id(second["id"], now=dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC))
            self.assertTrue(issued["evidenceReused"])
            self.assertEqual(issued["sourceOutlookId"], first["id"])
            self.assertIsNone(journal.outlook_by_id("does-not-exist"))
            journal.close()

    def test_current_query_returns_newest_nonnumeric_without_resurrecting_number(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            self.telemetry(journal, received="2026-09-15T21:00:00Z")
            key1 = "sched:journey-1:geofence:1"
            journal.record_outlook(outlook(opportunity=key1, estimate=10), decision(key1))
            key2 = "sched:journey-1:geofence:2"
            journal.record_outlook(outlook(issued="2026-09-15T21:01:00Z", opportunity=key2, kind="insufficient_evidence", method="none", estimate=None, status_reason="insufficient_history"), decision(key2))
            current = journal.latest_current_outlook(journey_id="journey-1", service_date="2026-09-15", direction="fromSchool", target_event="geofence", now=dt.datetime(2026, 9, 15, 21, 1, 30, tzinfo=UTC))
            self.assertEqual(current["outlookKind"], "insufficient_evidence")
            self.assertIsNone(current["estimateMinutes"])
            journal.close()

    def test_newer_quarantine_and_arrival_invalidate_without_replacement(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            self.telemetry(journal, received="2026-09-15T21:00:00Z")
            key = "sched:journey-1:geofence:1"
            journal.record_outlook(outlook(opportunity=key), decision(key))
            self.telemetry(journal, received="2026-09-15T21:01:00Z", fix="2026-09-15T20:50:00Z", identity="quarantined")
            self.assertIsNone(journal.latest_current_outlook(journey_id="journey-1", service_date="2026-09-15", direction="fromSchool", target_event="geofence"))
            self.telemetry(journal, received="2026-09-15T21:01:30Z", fix="2026-09-15T21:01:30Z")
            self.assertIsNone(journal.latest_current_outlook(journey_id="journey-1", service_date="2026-09-15", direction="fromSchool", target_event="geofence"))
            self.telemetry(journal, received="2026-09-15T21:02:00Z", arrivalConfirmed=True)
            self.assertIsNone(journal.latest_current_outlook(journey_id="journey-1", service_date="2026-09-15", direction="fromSchool", target_event="geofence"))
            journal.close()

    def test_latest_received_adverse_uses_receipt_not_old_fix(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            self.telemetry(journal, received="2026-09-15T21:00:00Z", fix="2026-09-15T21:00:00Z")
            self.telemetry(journal, received="2026-09-15T21:01:00Z", fix="2026-09-15T20:55:00Z", state="invalid")
            self.assertEqual(journal.latest_gps_fix("fromSchool", service_date="2026-09-15", journey_id="journey-1"), None)
            self.assertEqual(journal.latest_received_observation("fromSchool", service_date="2026-09-15", journey_id="journey-1")["telemetry_state"], "invalid")
            journal.close()

    def test_independent_schedule_baseline_survives_vehicle_quarantine(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            self.telemetry(journal, received="2026-09-15T21:00:00Z")
            key1 = "sched:journey-1:geofence:1"
            journal.record_outlook(outlook(opportunity=key1), decision(key1))
            self.telemetry(journal, received="2026-09-15T21:01:00Z", identity="quarantined")
            key2 = "sched:journey-1:geofence:2"
            journal.record_outlook(outlook(issued="2026-09-15T21:01:30Z", opportunity=key2, kind="declared_schedule", method="declared_schedule", estimate=None, arrival_at=dt.datetime(2026, 9, 15, 21, 20, tzinfo=UTC), status_reason="schedule_only", provenance={"baseline": {"applicability": "verified_assignment", "vehicleEvidenceUsed": False}}), decision(key2))
            self.assertEqual(journal.latest_current_outlook(journey_id="journey-1", service_date="2026-09-15", direction="fromSchool", target_event="geofence")["outlookKind"], "declared_schedule")
            journal.close()

    def test_two_same_day_journeys_and_missing_identity_never_cross_attach(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            for journey, minute in (("j1", "21:00"), ("j2", "21:01")):
                key = f"sched:{journey}:geofence:1"
                journal.record_outlook(outlook(journey=journey, issued=f"2026-09-15T{minute}:00Z", opportunity=key), decision(key))
            journal.record_outcome("2026-09-15T21:10:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j1")
            journal.record_outcome("2026-09-15T21:11:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence")
            report = journal.score()
            self.assertEqual(report["forecasts"], 1)
            self.assertEqual(report["unmatchedEvidence"], 1)
            journal.close()

    def test_correction_chain_requires_exact_identity_and_uncertainty_is_bounded(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            original = journal.record_outcome("2026-09-15T21:10:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j1", uncertainty_minutes=2)
            correction = journal.record_outcome("2026-09-15T21:11:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j1", correction_of=original)
            with self.assertRaises(ValueError):
                journal.record_outcome("2026-09-15T21:12:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j1", correction_of=original)
            with self.assertRaises(ValueError):
                journal.record_outcome("2026-09-15T21:12:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j2", correction_of=correction)
            row = journal._db.execute("SELECT actual_low_at,actual_high_at FROM outcomes WHERE id=?", (original,)).fetchone()
            self.assertIsNotNone(row["actual_low_at"]); self.assertIsNotNone(row["actual_high_at"])
            self.assertEqual(len(journal._effective_outcomes()[0]), 1)
            journal.close()

    def test_transition_outcome_is_idempotent_and_event_scopes_do_not_cross(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            first = journal.record_transition_outcome(
                "2026-09-15T21:10:00Z", service_date="2026-09-15",
                direction="fromSchool", target_event="geofence", journey_id="j1",
            )
            repeated = journal.record_transition_outcome(
                "2026-09-15T21:11:00Z", service_date="2026-09-15",
                direction="fromSchool", target_event="geofence", journey_id="j1",
            )
            departure = journal.record_transition_outcome(
                "2026-09-15T21:12:00Z", service_date="2026-09-15",
                direction="fromSchool", target_event="departure", journey_id="j1",
            )
            self.assertEqual(first, repeated)
            self.assertNotEqual(first, departure)
            self.assertEqual(len(journal.outcomes()), 2)
            self.assertEqual(len(journal._effective_outcomes()[0]), 2)
            journal.close()

    def test_legacy_automatic_duplicates_are_effectively_collapsed_and_human_wins(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            first = journal.record_outcome(
                "2026-09-15T21:10:00Z", service_date="2026-09-15",
                direction="fromSchool", target_event="geofence", journey_id="j1", source="gps",
            )
            journal.record_outcome(
                "2026-09-15T21:11:00Z", service_date="2026-09-15",
                direction="fromSchool", target_event="geofence", journey_id="j1", source="gps",
            )
            correction = journal.record_outcome(
                "2026-09-15T21:12:00Z", service_date="2026-09-15",
                direction="fromSchool", target_event="geofence", journey_id="j1", source="user",
                correction_of=first,
            )
            effective, _ = journal._effective_outcomes()
            self.assertEqual([row["id"] for row in effective], [correction])
            self.assertEqual(journal.outcome_diagnostics()["duplicateTransitions"], 1)
            self.assertEqual(len(journal.outcomes()), 3)
            self.assertEqual(
                journal.record_transition_outcome(
                    "2026-09-15T21:13:00Z", service_date="2026-09-15",
                    direction="fromSchool", target_event="geofence", journey_id="j1",
                ),
                correction,
            )
            journal.close()

    def test_bounds_only_scores_interval_without_midpoint_and_schedule_is_separate(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            low = dt.datetime(2026, 9, 15, 21, 5, tzinfo=UTC)
            high = dt.datetime(2026, 9, 15, 21, 15, tzinfo=UTC)
            key = "sched:j1:geofence:1"
            journal.record_outlook(outlook(journey="j1", opportunity=key, kind="bounds_only", estimate=None, low=low, high=high, method="historical_route"), decision(key))
            schedule_key = "sched:j2:geofence:1"
            journal.record_outlook(outlook(journey="j2", issued="2026-09-15T21:00:30Z", opportunity=schedule_key, kind="declared_schedule", method="declared_schedule", estimate=None, arrival_at=dt.datetime(2026, 9, 15, 21, 20, tzinfo=UTC), status_reason="schedule_only"), decision(schedule_key))
            journal.record_outcome("2026-09-15T21:10:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j1")
            journal.record_outcome("2026-09-15T21:20:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j2")
            report = journal.score()
            self.assertIn("historical_route:bounds", report["byMethod"])
            self.assertEqual(report["scheduleBaseline"]["forecasts"], 1)
            journal.close()

    def test_declared_schedule_scores_only_in_schedule_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            key = "sched:j1:geofence:1"
            schedule = outlook(journey="j1", opportunity=key, kind="declared_schedule", method="declared_schedule", estimate=None, status_reason="schedule_only")
            journal.record_outlook(replace(schedule, predicted_arrival_at=dt.datetime(2026, 9, 15, 21, 10, tzinfo=UTC)), decision(key))
            journal.record_outcome("2026-09-15T21:12:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j1")
            report = journal.score()
            self.assertEqual(report["forecastBaseline"]["forecasts"], 0)
            self.assertEqual(report["scheduleBaseline"]["forecasts"], 1)
            self.assertEqual(report["scheduleBaseline"]["meanAbsoluteErrorMinutes"], 2.0)
            journal.close()

    def test_curb_adjustment_pairs_exact_prior_journeys_only(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            for index, day in enumerate(("2026-09-10", "2026-09-11", "2026-09-12"), 1):
                journey = f"j{index}"
                journal.record_outcome(f"{day}T21:00:00Z", service_date=day, direction="fromSchool", target_event="geofence", journey_id=journey)
                journal.record_outcome(f"{day}T21:05:00Z", service_date=day, direction="fromSchool", target_event="curb", journey_id=journey)
            # A curb outcome on the same date but another journey cannot pair
            # with any geofence row, and a future day is not historical input.
            journal.record_outcome("2026-09-11T21:06:00Z", service_date="2026-09-11", direction="fromSchool", target_event="curb", journey_id="other")
            journal.record_outcome("2026-09-20T21:05:00Z", service_date="2026-09-20", direction="fromSchool", target_event="curb", journey_id="future")
            adjustment = journal.curb_adjustment("fromSchool", "2026-09-13")
            self.assertEqual(adjustment["days"], 3)
            self.assertEqual(adjustment["median"], 5.0)
            journal.close()

    def test_curb_adjustment_rejects_blank_service_date_as_value_error(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            with self.assertRaises(ValueError):
                journal.curb_adjustment("fromSchool", "  ")
            journal.close()

    def test_score_cutoff_excludes_forecasts_issued_after_actual(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            first_key = "sched:j1:geofence:1"
            second_key = "sched:j1:geofence:2"
            journal.record_outlook(outlook(journey="j1", issued="2026-09-15T21:00:00Z", opportunity=first_key), decision(first_key))
            journal.record_outlook(outlook(journey="j1", issued="2026-09-15T21:11:00Z", opportunity=second_key), decision(second_key))
            journal.record_outcome("2026-09-15T21:10:00Z", service_date="2026-09-15", direction="fromSchool", target_event="geofence", journey_id="j1")
            self.assertEqual(journal.score()["forecasts"], 1)
            journal.close()

    def test_schedule_availability_deduplicates_same_slot_and_status_is_not_numeric(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = self.open(folder)
            journal.record_event("collection_started", occurred_at="2026-09-15T21:00:00Z", journey_id="j1", service_date="2026-09-15", direction="fromSchool")
            journal.record_event("collection_ended", occurred_at="2026-09-15T21:02:00Z", journey_id="j1", service_date="2026-09-15", direction="fromSchool")
            epoch_minutes = {"00": int(dt.datetime(2026, 9, 15, 21, 0, tzinfo=UTC).timestamp() // 60), "01": int(dt.datetime(2026, 9, 15, 21, 1, tzinfo=UTC).timestamp() // 60)}
            for minute, kind, method, estimate in (("00", "point_forecast", "historical_route", 10), ("01", "insufficient_evidence", "none", None)):
                key = f"sched:j1:geofence:{epoch_minutes[minute]}"
                journal.record_outlook(outlook(journey="j1", issued=f"2026-09-15T21:{minute}:00Z", opportunity=key, kind=kind, method=method, estimate=estimate, status_reason="selected" if estimate else "insufficient_history"), decision(key))
            duplicate_key = f"sched:j1:geofence:{epoch_minutes['01']}"
            duplicate = journal.record_outlook(outlook(journey="j1", issued="2026-09-15T21:01:30Z", opportunity=duplicate_key, kind="insufficient_evidence", method="none", estimate=None, status_reason="insufficient_history"), decision(duplicate_key))
            self.assertFalse(duplicate["inserted"])
            availability = journal.score()["availability"]
            self.assertEqual(availability["expectedScheduledOpportunities"], 3)
            self.assertEqual(availability["returnedStatusOpportunities"], 2)
            self.assertEqual(availability["numericForecastOpportunities"], 1)
            journal.close()


class GeofenceMappingValidationTests(unittest.TestCase):
    def test_mapping_roundtrip_and_invalid_scalars(self):
        from stoptime.journal import _validate_remaining_journey
        mapping = {"version": 1, "method": "polyline_circle_intersection",
                   "radiusMeters": 321.8688, "entryLegIndex": 0,
                   "entryLegDistanceFraction": .8, "suffixDrivingSeconds": 34,
                   "suffixDwellSeconds": 12}
        self.assertEqual(_validate_remaining_journey({"geofenceMapping": mapping})["geofenceMapping"], mapping)
        for key, bad in (("radiusMeters", 200), ("entryLegIndex", .5),
                         ("entryLegDistanceFraction", 1.1), ("suffixDrivingSeconds", -1),
                         ("suffixDwellSeconds", float("nan")), ("method", "exact_curb"),
                         ("version", True)):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    _validate_remaining_journey({"geofenceMapping": {**mapping, key: bad}})


if __name__ == "__main__":
    unittest.main()
