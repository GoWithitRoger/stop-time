import household_support  # noqa: F401
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from stoptime.stall_watch import StallWatch, cycle_limit_seconds, stall_log_path


class StallWatchTests(unittest.TestCase):
    """A stuck poll cycle must leave evidence; a normal one must leave none."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = stall_log_path(Path(folder.name) / "morning-errors.log")

    def test_normal_cycles_leave_the_log_empty(self):
        watch = StallWatch(self.path, 5.0)
        for _ in range(3):
            watch.mark_cycle()
        watch.close()
        self.assertEqual(self.path.name, "morning-stalls.log")
        self.assertEqual(self.path.read_text(), "")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_overdue_cycle_dumps_stacks_and_records_a_summary(self):
        watch = StallWatch(self.path, 0.2)
        watch.mark_cycle()
        time.sleep(0.7)
        # While still stuck, the log already holds a timestamp and a stack dump.
        stuck = self.path.read_text()
        self.assertIn("cycle started ", stuck)
        self.assertIn("Timeout (0:00:00", stuck)
        self.assertIn("test_stall_watch.py", stuck)
        watch.mark_cycle()
        watch.close()
        lines = self.path.read_text().splitlines()
        record = json.loads(lines[-1])
        self.assertEqual(record["event"], "stalled_cycle")
        self.assertGreaterEqual(record["wallSeconds"], 0.7)
        self.assertIn("majorFaults", record)
        # The on-time second cycle added nothing after the summary.
        self.assertEqual(sum("cycle started" in line for line in lines), 1)

    def test_unwritable_log_disables_the_watch_without_raising(self):
        self.path.mkdir()
        watch = StallWatch(self.path, 0.2)
        self.assertFalse(watch.active)
        watch.mark_cycle()
        watch.close()

    def test_limit_leaves_room_for_the_polling_sleep(self):
        self.assertEqual(cycle_limit_seconds(30), 120.0)
        self.assertEqual(cycle_limit_seconds(300), 390.0)


if __name__ == "__main__":
    unittest.main()
