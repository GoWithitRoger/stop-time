import household_support  # noqa: F401
import json
import tempfile
import unittest
from pathlib import Path

from stoptime.adjudication import JourneyAdjudicationLedger


class AdjudicationTests(unittest.TestCase):
    def test_exact_id_correction_requires_supersession(self):
        with tempfile.TemporaryDirectory() as folder:
            ledger = JourneyAdjudicationLedger(Path(folder) / "adjudications.jsonl")
            first = ledger.append(status="invalid", reason="user_confirmed_identity_anomaly", journey_id="opaque-1")
            self.assertTrue(ledger.is_excluded("opaque-1", None, None))
            with self.assertRaises(ValueError):
                ledger.append(status="valid", reason="user_confirmed_correction", journey_id="opaque-1")
            second = ledger.append(status="valid", reason="user_confirmed_correction", journey_id="opaque-1", supersedes=first["id"])
            self.assertFalse(ledger.is_excluded("opaque-1", None, None))
            self.assertEqual(ledger.effective_records(), [second])

    def test_canonical_scope_and_legacy_read_boundary(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "adjudications.jsonl"
            legacy = {"id": "00000000-0000-0000-0000-000000000001", "adjudicatedAt": "2026-09-15T00:00:00+00:00", "status": "invalid", "reason": "legacy_import", "scope": {"serviceDate": "2026-09-14", "direction": "afternoon", "startedAt": "2026-09-14T15:00:00-05:00", "endedAt": "2026-09-14T16:00:00-05:00"}}
            path.write_text(json.dumps(legacy) + "\n", encoding="utf-8"); path.chmod(0o600)
            ledger = JourneyAdjudicationLedger(path)
            self.assertEqual(ledger.records()[0]["scope"]["direction"], "fromSchool")
            self.assertTrue(ledger.is_excluded(None, "2026-09-14", "fromSchool", "2026-09-14T20:00:00Z"))
            with self.assertRaises(ValueError):
                ledger.append(status="invalid", reason="legacy_import", service_date="2026-09-15", direction="afternoon", started_at="2026-09-15T15:00:00-05:00", ended_at="2026-09-15T16:00:00-05:00")

    def test_scope_requires_aware_boundaries_and_canonical_direction(self):
        with tempfile.TemporaryDirectory() as folder:
            ledger = JourneyAdjudicationLedger(Path(folder) / "a.jsonl")
            with self.assertRaises(ValueError):
                ledger.append(status="invalid", reason="legacy_import", service_date="2026-09-15", direction="fromSchool", started_at="2026-09-15T15:00:00", ended_at="2026-09-15T16:00:00Z")
            with self.assertRaises(ValueError):
                ledger.append(status="invalid", reason="legacy_import", service_date="2026-09-15", direction="evening", started_at="2026-09-15T15:00:00-05:00", ended_at="2026-09-15T16:00:00-05:00")
            with self.assertRaises(ValueError):
                ledger.append_record({
                    "id": "00000000-0000-0000-0000-000000000009",
                    "adjudicatedAt": "2026-09-15T00:00:00+00:00",
                    "status": "invalid", "reason": "legacy_import", "journeyId": "j1",
                    "scope": {"serviceDate": "2026-09-15", "direction": "fromSchool", "startedAt": "2026-09-15T15:00:00-05:00", "endedAt": "2026-09-15T16:00:00-05:00"},
                })

    def test_security_and_validation_guards(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); path = root / "a.jsonl"
            path.write_text('{"not":"an adjudication"}\n', encoding="utf-8"); path.chmod(0o600)
            with self.assertRaises(ValueError): JourneyAdjudicationLedger(path).records()
            path.write_text("", encoding="utf-8"); path.chmod(0o644)
            with self.assertRaises(OSError): JourneyAdjudicationLedger(path).records()
            target = root / "target"; target.write_text("", encoding="utf-8"); target.chmod(0o600)
            link = root / "link"; link.symlink_to(target)
            with self.assertRaises(OSError): JourneyAdjudicationLedger(link).append(status="invalid", reason="legacy_import", journey_id="x")


if __name__ == "__main__":
    unittest.main()
