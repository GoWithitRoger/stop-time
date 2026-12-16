"""Bounded retention reads keep the original estimate and every safety boundary."""
import household_support  # noqa: F401
import datetime as dt
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from stoptime.journal import Journal
from tests import test_journal as fixtures

decision = fixtures.decision
outlook = fixtures.outlook

UTC = dt.timezone.utc
START = dt.datetime(2026, 9, 15, 21, tzinfo=UTC)
SCOPE = ("journey-1", "2026-09-15", "fromSchool")


def put(journal, key, minute=0, *, numeric=True, method=None, **kwargs):
    value = outlook(
        issued=(START + dt.timedelta(minutes=minute)).isoformat(), opportunity=key,
        method=method or ("route_history_current" if numeric else "none"),
        kind="point_forecast" if numeric else "overdue_arrival_unknown" if method else "insufficient_evidence",
        estimate=10.0 if numeric else None, **kwargs,
    )
    journal.record_outlook(value, decision(key))
    return value


class RetainedEtaReadTests(unittest.TestCase):
    def test_query_count_stays_bounded_through_a_long_nonnumeric_outage(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                put(journal, "original")
                counts = []
                for index in range(48):
                    minute = (index + 1) / 2
                    put(journal, f"no-fix-{index}", minute, numeric=False)
                    fixtures.JournalTests().telemetry(journal, received=(START + dt.timedelta(minutes=minute)).isoformat(), state="stale")
                    if index + 1 not in (4, 48):
                        continue
                    queries = []
                    journal._db.set_trace_callback(queries.append)
                    try:
                        retained = journal.last_useful_eta(*SCOPE, now=START + dt.timedelta(minutes=minute))
                    finally:
                        journal._db.set_trace_callback(None)
                    counts.append(sum(query.lstrip().upper().startswith("SELECT") for query in queries))
                    self.assertEqual(retained["issuedAt"], START.isoformat())
                    self.assertEqual(retained["predictedArrivalAt"], (START + dt.timedelta(minutes=10)).isoformat())
                    self.assertEqual(retained["currentState"], "expired" if minute > 10 else "current")
                self.assertLessEqual(max(counts), 8, counts)
                self.assertLessEqual(counts[1], counts[0] + 1, counts)
            finally:
                journal.close()

    def test_retention_keeps_soft_evidence_and_blocks_hard_boundaries(self):
        cases = (
            ("stale", {"state": "stale"}, None, None, True),
            ("missing", {"state": "no_current_fix", "identity": "missing"}, None, None, True),
            ("invalid_fix", {"state": "invalid"}, None, None, True),
            ("wrong_identity", {"identity": "mismatched"}, None, None, False),
            ("target_changed", {"targetChanged": True}, None, None, False),
            ("paused", {}, {}, None, True),
            ("cancelled", {}, {"reason": "cancelled"}, None, False),
            ("provider_invalid", {}, None, {"traffic": {"state": "unavailable", "disposition": "excluded", "reasonCodes": ["provider_invalidated"]}}, False),
            ("source_invalid", {}, None, {"identity": {"state": "mismatched"}}, False),
        )
        for name, telemetry, event, provenance, allowed in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as folder:
                journal = Journal(Path(folder) / "journal.sqlite")
                try:
                    put(journal, "original")
                    put(journal, "empty-one", 1, numeric=False, provenance=provenance)
                    fixtures.JournalTests().telemetry(journal, received=(START + dt.timedelta(minutes=2)).isoformat(), **telemetry)
                    if event is not None:
                        journal.record_event("collection_ended", occurred_at=START + dt.timedelta(minutes=2),
                                             journey_id=SCOPE[0], service_date=SCOPE[1], direction=SCOPE[2], metadata=event)
                    put(journal, "empty-two", 3, numeric=False)
                    value = journal.last_useful_eta(*SCOPE, now=START + dt.timedelta(minutes=30))
                    self.assertEqual(value is not None, allowed)
                    if allowed:
                        self.assertEqual(value["trigger"]["opportunityKey"], "original")
                        self.assertEqual(value["predictedArrivalAt"], (START + dt.timedelta(minutes=10)).isoformat())
                        self.assertEqual(value["currentState"], "expired")
                finally:
                    journal.close()

    def test_retryable_source_failure_after_newest_estimate_keeps_it(self):
        # 2026-10-28: one failed source poll as the newest row erased the estimate
        # and the parent page fell back to "Schedule only" until the next poll.
        for reason, allowed in (("source_unavailable", True), ("identity_untrusted", False)):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder:
                journal = Journal(Path(folder) / "journal.sqlite")
                try:
                    put(journal, "original")
                    fixtures.JournalTests().telemetry(journal, received=(START + dt.timedelta(seconds=35)).isoformat(),
                                                      state="no_current_fix", identity="missing",
                                                      predictionState="blocked", predictionBlockedReason=reason)
                    value = journal.last_useful_eta(*SCOPE, now=START + dt.timedelta(minutes=1))
                    self.assertEqual(value is not None, allowed)
                    if allowed:
                        self.assertEqual(value["trigger"]["opportunityKey"], "original")
                finally:
                    journal.close()

    def test_skipped_nonnumeric_rows_keep_method_specific_baseline_block_behavior(self):
        for method, allowed in (("none", False), ("route_history_current", True)):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as folder:
                journal = Journal(Path(folder) / "journal.sqlite")
                try:
                    put(journal, "original")
                    put(journal, "empty-one", 1, numeric=False, method=method)
                    fixtures.JournalTests().telemetry(journal, received=(START + dt.timedelta(minutes=2)).isoformat(),
                                           predictionState="blocked", predictionBlockedReason="insufficient_route_baseline")
                    put(journal, "empty-two", 3, numeric=False)
                    value = journal.last_useful_eta(*SCOPE, now=START + dt.timedelta(minutes=4))
                    self.assertEqual(value is not None, allowed)
                finally:
                    journal.close()

    def test_candidates_target_exclusions_and_issue_order_survive_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite"
            journal = Journal(path)
            try:
                put(journal, "newer-target", 1, provenance={"target": {"identityHash": "b" * 64}})
                # A late write must not become the newest evidence.
                put(journal, "original", 0, provenance={"target": {"identityHash": "a" * 64}})
                put(journal, "empty", 2, numeric=False)
                journal._adjudications.append(
                    status="invalid", reason="user_confirmed_identity_anomaly",
                    service_date=SCOPE[1], direction=SCOPE[2],
                    started_at=(START + dt.timedelta(seconds=30)).isoformat(),
                    ended_at=(START + dt.timedelta(seconds=90)).isoformat(),
                )
            finally:
                journal.close()
            journal = Journal(path, read_only=True)
            try:
                for target in (None, "a" * 64):
                    value = journal.last_useful_eta(*SCOPE, now=START + dt.timedelta(minutes=30), target_identity_hash=target)
                    self.assertEqual(value["trigger"]["opportunityKey"], "original")
                    self.assertEqual(value["issuedAt"], START.isoformat())
                    self.assertEqual(value["predictedArrivalAt"], (START + dt.timedelta(minutes=10)).isoformat())
                self.assertIsNone(journal.last_useful_eta(*SCOPE, now=START + dt.timedelta(minutes=30), target_identity_hash="c" * 64))
                self.assertIsNone(journal.last_useful_eta(*SCOPE, now=START + dt.timedelta(days=1)))
            finally:
                journal.close()

    def test_terminal_forecast_remains_a_boundary_even_if_adjudicated(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "journal.sqlite")
            try:
                put(journal, "original")
                terminal = replace(outlook(issued=(START + dt.timedelta(minutes=1)).isoformat(), estimate=None),
                                   outlook_kind="observed_arrival", method="observed_arrival", status_reason="arrival_confirmed")
                journal.record_outlook(terminal, decision("terminal"))
                journal._adjudications.append(status="invalid", reason="user_confirmed_identity_anomaly", journey_id=SCOPE[0])
                self.assertIsNone(journal.last_useful_eta(*SCOPE, now=START + dt.timedelta(minutes=30)))
            finally:
                journal.close()


if __name__ == "__main__":
    unittest.main()
