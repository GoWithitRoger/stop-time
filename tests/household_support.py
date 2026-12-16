"""Install a synthetic household for tests; import this module before the code under test."""
import atexit
import contextlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

SYNTHETIC_HOUSEHOLD = {
    "timezone": "America/Chicago",
    "collectionStart": {"toSchool": "06:20", "fromSchool": "15:15"},
    "reminders": {"toSchool": "07:15", "fromSchool": "16:00"},
    "predepartureCutoff": "05:15",
    "agentLabelPrefix": "com.example.bus-arrival",
    "publishOrigins": ["https://bus-arrival.example.workers.dev"],
    "contact": {"name": "Test Parent", "email": "parent@example.com"},
}


def write_household(directory, overrides=None):
    data = {**SYNTHETIC_HOUSEHOLD, **(overrides or {})}
    path = Path(directory) / "household.local.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _install():
    directory = tempfile.mkdtemp(prefix="stoptime-household-")
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    os.environ["STOPTIME_HOUSEHOLD_FILE"] = str(write_household(directory))


_install()


@contextlib.contextmanager
def use_household(overrides=None):
    """Temporarily install a different synthetic household (the cache follows the path)."""
    with tempfile.TemporaryDirectory() as directory:
        path = write_household(directory, overrides)
        with mock.patch.dict(os.environ, {"STOPTIME_HOUSEHOLD_FILE": str(path)}):
            yield path
