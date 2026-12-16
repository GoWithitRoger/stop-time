"""Secure installation of the unattended macOS collectors."""

from __future__ import annotations

import os
import plistlib
import stat
import subprocess
import tempfile
import datetime as dt
import sys
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from stoptime.household import household
from stoptime.school_calendar import load_calendar_file


COLLECTOR_NAMES = ("morning", "afternoon")
COLLECTOR_DIRECTIONS = {
    "morning": "toSchool",
    "afternoon": "fromSchool",
}
LAUNCHD_WEEKDAYS = tuple(range(1, 6))  # Monday-Friday; 0 and 7 are Sunday.
CAFFEINATE_BIN = Path("/usr/bin/caffeinate")
SCHEDULED_TRAFFIC_INTERVAL_SECONDS = 60
# A 06:20 morning start (for example) permits GPS observation to approximately 09:00.
MORNING_OBSERVATION_MAX_MINUTES = 160
AFTERNOON_COLLECTION_MAX_MINUTES = 120
DEFAULT_CALIBRATION_SCHEDULE = (2, 30)
# Installs run the tracker as a module from the project directory. Readers also
# accept the script form ``<project>/stoptime_tracker.py``.
TRACKER_MODULE = "stoptime.tracker"
COLLECTOR_PYTHON = "/usr/bin/python3"


class LaunchAgentError(RuntimeError):
    pass


def collector_labels() -> Dict[str, str]:
    return {name: household().agent_label(name) for name in COLLECTOR_NAMES}


def default_schedules() -> Dict[str, Tuple[int, int]]:
    home = household()
    starts = {name: home.collection_start_time(direction) for name, direction in COLLECTOR_DIRECTIONS.items()}
    return {name: (start.hour, start.minute) for name, start in starts.items()}


def calibration_label() -> str:
    return household().agent_label("daily-calibration")


def _option_value(arguments: list[str], option: str) -> Optional[str]:
    try:
        value = arguments[arguments.index(option) + 1]
    except (ValueError, IndexError):
        return None
    return value if value and not value.startswith("--") else None


def existing_collector_identity(
    launch_agent_dir: Path,
) -> Optional[Tuple[str, str]]:
    """Return one consistent existing email/student pair without printing it."""

    identities = set()
    for label in collector_labels().values():
        path = Path(launch_agent_dir) / f"{label}.plist"
        if not path.is_file() or path.is_symlink():
            continue
        try:
            raw = plistlib.loads(path.read_bytes())
        except (OSError, plistlib.InvalidFileException):
            continue
        arguments = raw.get("ProgramArguments") if isinstance(raw, dict) else None
        if not isinstance(arguments, list) or not all(
            isinstance(value, str) for value in arguments
        ):
            continue
        email = _option_value(arguments, "--email")
        student = _option_value(arguments, "--student")
        if email and student:
            identities.add((email, student))
    return next(iter(identities)) if len(identities) == 1 else None


def existing_collector_context(
    launch_agent_dir: Path,
    direction: str,
) -> Optional[Dict[str, Path]]:
    """Return the fixed installed collector's local evidence paths."""

    name = {"toSchool": "morning", "fromSchool": "afternoon"}.get(direction)
    if name is None:
        return None
    path = Path(launch_agent_dir) / f"{collector_labels()[name]}.plist"
    try:
        info = os.lstat(path)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o022
        ):
            return None
        raw = plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException):
        return None
    arguments = raw.get("ProgramArguments") if isinstance(raw, dict) else None
    if not isinstance(arguments, list) or not all(isinstance(value, str) for value in arguments):
        return None
    configured_trip = _option_value(arguments, "--trip")
    expected_trip = "TOSCHOOL" if direction == "toSchool" else "FROMSCHOOL"
    if "".join(char for char in str(configured_trip or "").upper() if char.isalnum()) != expected_trip:
        return None
    values = {
        "history": _option_value(arguments, "--history") or _option_value(arguments, "--log"),
        "journal": _option_value(arguments, "--journal"),
        "state": _option_value(arguments, "--state-file"),
    }
    if any(value is None for value in values.values()):
        return None
    context = {key: Path(value).expanduser() for key, value in values.items() if value is not None}
    for evidence_path in context.values():
        try:
            evidence = os.lstat(evidence_path)
        except OSError:
            return None
        if (
            not evidence_path.is_absolute()
            or not stat.S_ISREG(evidence.st_mode)
            or stat.S_ISLNK(evidence.st_mode)
            or evidence.st_uid != os.getuid()
            or stat.S_IMODE(evidence.st_mode) & 0o077
        ):
            return None
    return context


def collector_plist(
    *,
    name: str,
    project_dir: Path,
    data_dir: Path,
    email: str,
    student: str,
    schedule: Tuple[int, int],
    traffic_eta: bool = False,
    google_api_key_file: Optional[Path] = None,
    leg_traffic_profile: str = "disabled",
    calibration_store: Optional[Path] = None,
    service_calendar: Optional[Path] = None,
    route_plan: Optional[Path] = None,
    journal: Optional[Path] = None,
    until_departure: bool = False,
    calendar_year: Optional[int] = None,
) -> Dict[str, object]:
    if name not in COLLECTOR_NAMES:
        raise ValueError(f"Unknown collector: {name}")
    hour, minute = schedule
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("Invalid collector schedule.")
    if leg_traffic_profile not in {"disabled", "constrained", "leg-traffic-v1"}:
        raise ValueError("Invalid sequential traffic profile.")
    if leg_traffic_profile != "disabled" and not traffic_eta:
        raise ValueError("Sequential traffic requires traffic ETA.")
    data_dir = Path(data_dir).resolve()
    history = data_dir / f"{name}.csv"
    post_arrival_history = data_dir / f"{name}-post-arrival.csv"
    state = data_dir / f"{name}-state.json"
    error_log = data_dir / f"{name}-errors.log"
    arguments = [
        str(CAFFEINATE_BIN),
        "-i",
        COLLECTOR_PYTHON,
        "-m",
        TRACKER_MODULE,
        "--email",
        email,
        "--student",
        student,
        "--trip",
        COLLECTOR_DIRECTIONS[name],
        "--watch",
        "--until-arrival",
        "--post-arrival-minutes",
        "5",
        "--max-minutes",
        str(MORNING_OBSERVATION_MAX_MINUTES if name == "morning" else AFTERNOON_COLLECTION_MAX_MINUTES),
        "--log",
        str(history),
        "--post-arrival-log",
        str(post_arrival_history),
        "--json",
        "--state-file",
        str(state),
        "--error-log",
        str(error_log),
    ]
    if name == "morning":
        arguments.append("--observe-through-school")
    if service_calendar is not None:
        arguments.extend(("--service-calendar", str(Path(service_calendar).resolve())))
    if route_plan is not None:
        arguments.extend(("--route-plan", str(Path(route_plan).resolve())))
    if journal is not None or name == "morning":
        arguments.extend(("--journal", str(Path(journal or data_dir / "observations.sqlite3").resolve())))
    if traffic_eta:
        arguments.extend(
            (
                "--traffic-eta",
                "--traffic-every",
                str(SCHEDULED_TRAFFIC_INTERVAL_SECONDS),
            )
        )
        if google_api_key_file is not None:
            arguments.extend(("--google-api-key-file", str(Path(google_api_key_file).expanduser().resolve())))
    if leg_traffic_profile != "disabled":
        arguments.extend(("--leg-traffic-profile", leg_traffic_profile))
    if calibration_store is not None:
        arguments.extend(("--calibration-store", str(Path(calibration_store).expanduser().resolve())))
    if until_departure:
        arguments.append("--until-departure")
    return {
        "Label": collector_labels()[name],
        "ProgramArguments": arguments,
        "StartCalendarInterval": [
            {"Weekday": weekday, "Hour": hour, "Minute": minute}
            for weekday in LAUNCHD_WEEKDAYS
        ] + _calendar_triggers(service_calendar, name, calendar_year=calendar_year),
        "WorkingDirectory": str(Path(project_dir).resolve()),
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": str(error_log),
        "ProcessType": "Background",
        "LowPriorityIO": True,
    }


def _calendar_triggers(
    path: Optional[Path], name: str, *, calendar_year: Optional[int] = None
) -> list[Dict[str, int]]:
    """Return exact annual start triggers for configured calendar overrides."""
    if path is None or not Path(path).is_file() or Path(path).is_symlink():
        return []
    try:
        calendar = load_calendar_file(path)
    except ValueError:
        return []
    year = calendar_year or dt.date.today().year
    return [
        {"Month": day.month, "Day": day.day, "Hour": start.hour, "Minute": start.minute}
        for day, entry in calendar.dates.items()
        if day.year in {year, year + 1} and (start := entry.starts.get(name)) is not None
    ]


def _write_owner_only_plist(path: Path, payload: Dict[str, object]) -> None:
    data = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    temporary_path = Path(temporary)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        path.chmod(0o600)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass


def daily_calibration_plist(
    *,
    project_dir: Path,
    data_dir: Optional[Path] = None,
    journal: Optional[Path] = None,
    calibration_store: Optional[Path] = None,
    schedule: Tuple[int, int] = DEFAULT_CALIBRATION_SCHEDULE,
    label: Optional[str] = None,
) -> Dict[str, object]:
    """Build (but do not install) the nightly calibration catch-up artifact.

    The generated command is deliberately a future/local hook.  This function
    has no launchctl path and does not enable either the job or sequential leg
    traffic; deployment must separately approve wiring and loading it.
    """
    hour, minute = schedule
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("Invalid calibration schedule.")
    label = label or calibration_label()
    project = Path(project_dir).resolve()
    data = Path(data_dir).expanduser().resolve() if data_dir is not None else None
    journal_path = Path(journal).expanduser().resolve() if journal is not None else (data / "observations.sqlite3" if data is not None else None)
    store_path = Path(calibration_store).expanduser().resolve() if calibration_store is not None else (data / "calibration" if data is not None else None)
    if journal_path is None or store_path is None:
        raise ValueError("daily calibration plist requires journal and calibration store paths")
    error_log = store_path.parent / "daily-calibration-errors.log"
    return {
        "Label": str(label),
        "ProgramArguments": [
            sys.executable,
            "-m",
            TRACKER_MODULE,
            "--calibration-catch-up",
            "--journal",
            str(journal_path),
            "--calibration-store",
            str(store_path),
            "--json",
        ],
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "WorkingDirectory": str(project),
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": str(error_log),
        "ProcessType": "Background",
        "LowPriorityIO": True,
    }


# Descriptive aliases keep the artifact-generation API discoverable to local
# scripts without suggesting that any generated job has been installed.
calibration_catchup_plist = daily_calibration_plist
daily_calibration_catchup_plist = daily_calibration_plist


def write_daily_calibration_plist(
    path: Path,
    *,
    project_dir: Path,
    data_dir: Optional[Path] = None,
    journal: Optional[Path] = None,
    calibration_store: Optional[Path] = None,
    schedule: Tuple[int, int] = DEFAULT_CALIBRATION_SCHEDULE,
    label: Optional[str] = None,
) -> bool:
    """Write a deterministic owner-only plist and return whether bytes changed."""
    destination = Path(path).expanduser()
    payload = daily_calibration_plist(
        project_dir=project_dir, data_dir=data_dir, journal=journal,
        calibration_store=calibration_store, schedule=schedule, label=label
    )
    try:
        if destination.is_file() and not destination.is_symlink() and plistlib.loads(destination.read_bytes()) == payload:
            destination.chmod(0o600)
            return False
    except OSError:
        pass
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination.parent.chmod(0o700)
    _write_owner_only_plist(destination, payload)
    return True


generate_calibration_catchup_plist = write_daily_calibration_plist
write_calibration_catchup_plist = write_daily_calibration_plist
write_daily_calibration_catchup_plist = write_daily_calibration_plist
generate_calibration_plist = write_daily_calibration_plist


def install_collectors(
    *,
    project_dir: Path,
    data_dir: Path,
    launch_agent_dir: Path,
    uid: int,
    email: str,
    student: str,
    traffic_eta: bool = False,
    google_api_key_file: Optional[Path] = None,
    leg_traffic_profile: str = "disabled",
    calibration_store: Optional[Path] = None,
    service_calendar: Optional[Path] = None,
    route_plan: Optional[Path] = None,
    journal: Optional[Path] = None,
    until_departure: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> None:
    """Install or replace both private collectors and load them with launchd."""

    email = email.strip()
    student = student.strip()
    if not email or not student:
        raise LaunchAgentError("Collector email and student selector are required.")
    project_dir = Path(project_dir).resolve()
    data_dir = Path(data_dir).expanduser().resolve()
    launch_agent_dir = Path(launch_agent_dir).expanduser().resolve()
    script = project_dir / "stoptime" / "tracker.py"
    if not script.is_file() or script.is_symlink():
        raise LaunchAgentError("The tracker module is missing or unsafe.")
    if not CAFFEINATE_BIN.is_file() or not os.access(CAFFEINATE_BIN, os.X_OK):
        raise LaunchAgentError("macOS caffeinate is unavailable for bounded sleep protection.")

    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    data_dir.chmod(0o700)
    launch_agent_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    paths = {}
    payloads = {}
    previous_payloads = {}
    for name, label in collector_labels().items():
        error_log = data_dir / f"{name}-errors.log"
        error_log.touch(mode=0o600, exist_ok=True)
        error_log.chmod(0o600)
        path = launch_agent_dir / f"{label}.plist"
        payload = collector_plist(
            name=name,
            project_dir=project_dir,
            data_dir=data_dir,
            email=email,
            student=student,
            schedule=default_schedules()[name],
            traffic_eta=traffic_eta,
            google_api_key_file=google_api_key_file,
            leg_traffic_profile=leg_traffic_profile,
            calibration_store=calibration_store,
            service_calendar=service_calendar,
            route_plan=route_plan,
            journal=journal or (data_dir / "observations.sqlite3"),
            until_departure=until_departure,
        )
        previous_payload = None
        if path.is_file() and not path.is_symlink():
            try:
                previous_payload = plistlib.loads(path.read_bytes())
            except (OSError, plistlib.InvalidFileException):
                previous_payload = None
        _write_owner_only_plist(path, payload)
        paths[name] = path
        payloads[name] = payload
        previous_payloads[name] = previous_payload

    domain = f"gui/{uid}"
    for name, label in collector_labels().items():
        status = runner(
            ["launchctl", "print", f"{domain}/{label}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        was_loaded = status.returncode == 0
        if was_loaded and previous_payloads[name] == payloads[name]:
            continue
        if was_loaded:
            runner(
                ["launchctl", "bootout", f"{domain}/{label}"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        result = runner(
            ["launchctl", "bootstrap", domain, str(paths[name])],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            previous = previous_payloads[name]
            if was_loaded and isinstance(previous, dict):
                _write_owner_only_plist(paths[name], previous)
                runner(
                    ["launchctl", "bootstrap", domain, str(paths[name])],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
            raise LaunchAgentError(
                f"launchd could not load the {name} collector. Run --doctor for status."
            )
