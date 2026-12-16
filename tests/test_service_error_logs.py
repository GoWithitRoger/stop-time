import household_support  # noqa: F401
import os
import plistlib
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import stoptime.parent as parent_module
import stoptime.predeparture_service as predeparture_service_module


class ServiceErrorLogTests(unittest.TestCase):
    """Continuous services must keep failures in an owner-only log, not /dev/null."""

    def _install(self, installer, label, log_name):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "home"
            (home / "Library" / "LaunchAgents").mkdir(parents=True)
            data_dir = Path(folder) / "data"
            data_dir.mkdir()
            with patch.object(Path, "home", return_value=home), patch("subprocess.run"):
                installer(data_dir)
            plist = home / "Library" / "LaunchAgents" / f"com.example.bus-arrival.{label}.plist"
            payload = plistlib.loads(plist.read_bytes())
            error_log = data_dir.resolve() / log_name
            self.assertEqual(payload["StandardErrorPath"], str(error_log))
            self.assertEqual(stat.S_IMODE(os.stat(error_log).st_mode), 0o600)

    def test_publisher_install_writes_private_error_log(self):
        self._install(lambda data: parent_module.install(data / "publish.json", data),
                      "parent-publisher", "parent-publisher-errors.log")

    def test_forecast_service_install_writes_private_error_log(self):
        self._install(predeparture_service_module.install, "predeparture", "predeparture-errors.log")


if __name__ == "__main__":
    unittest.main()
