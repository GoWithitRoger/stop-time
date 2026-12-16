import household_support  # noqa: F401
import csv
import stat
import tempfile
import unittest
from pathlib import Path

from stoptime.run_state import CollectorLease
from stoptime.storage import migrate_history_schema


class StorageMigrationTests(unittest.TestCase):
    def test_migration_preserves_rows_and_returns_owner_only_backup(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            path = directory / "history.csv"
            original = b"observedAt,busLatitude\nfirst,32.1\n"
            path.write_bytes(original)
            with CollectorLease(directory / "state.json") as lease:
                backup = migrate_history_schema(path, lease=lease)
            self.assertIsNotNone(backup)
            assert backup is not None
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["observedAt"], "first")
            self.assertEqual(rows[0]["trafficRequestDepartureAt"], "")
            self.assertEqual(rows[0]["trafficDestinationIdentity"], "")
            self.assertEqual(rows[0]["serviceDate"], "")
            self.assertEqual(rows[0]["direction"], "")
            self.assertEqual(rows[0]["outlookKind"], "")
            self.assertEqual(rows[0]["outlookStatusReason"], "")

    def test_migration_is_idempotent_without_second_backup(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "history.csv"
            path.write_text("observedAt,collectionPhase,geofenceDepartureObserved,journeyId,predictionState,predictionBlockedReason,identityEvidenceState\nfirst,pre_arrival,false,,,,\n", encoding="utf-8")
            with CollectorLease(Path(root) / "state.json") as lease:
                self.assertIsNone(migrate_history_schema(path, lease=lease, extra_fields=("collectionPhase", "geofenceDepartureObserved", "journeyId", "predictionState", "predictionBlockedReason", "identityEvidenceState")))

    def test_migration_requires_held_lease_and_rejects_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            target = directory / "target.csv"
            target.write_text("observedAt\nfirst\n", encoding="utf-8")
            link = directory / "history.csv"
            link.symlink_to(target)
            with self.assertRaises(RuntimeError):
                migrate_history_schema(target, lease=CollectorLease(directory / "state.json"))
            with CollectorLease(directory / "state.json") as lease:
                with self.assertRaises(OSError):
                    migrate_history_schema(link, lease=lease)
            self.assertEqual(target.read_text(encoding="utf-8"), "observedAt\nfirst\n")


if __name__ == "__main__":
    unittest.main()
