"""Command-line definition and argument cross-validation for the tracker."""

from __future__ import annotations

import argparse
import math
import os
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from stoptime.errors import StopTimeError
from stoptime.notices import ArrivalNoticeMonitor
from stoptime.trips import canonical_direction


DEFAULT_INTERVAL = 30.0
DEFAULT_TRAFFIC_INTERVAL = 60.0
DEFAULT_TRAFFIC_MAX_AGE = 180.0
DEFAULT_TRAFFIC_MAX_REQUESTS = 48
MIN_INTERVAL = 10.0  # absolute floor; only the simulated demo source may go below 30 s
MIN_SOURCE_INTERVAL = 30.0  # polite-polling floor for any real data source
DEFAULT_POST_ARRIVAL_MINUTES = 5.0
MAX_POST_ARRIVAL_MINUTES = 30.0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Track one student's school bus from a read-only data source.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--data-source", help="'demo' for the simulated route, or 'module:ClassName' for your own adapter. Defaults to the STOPTIME_DATA_SOURCE environment variable, then \"dataSource\" in config.local.json.")
    p.add_argument("--email", help="Portal login email. Prompted if omitted. Not used by sources that need no account.")
    p.add_argument("--password-file", type=Path, help="Read the password from an existing owner-only file; never falls back if unsafe.")
    p.add_argument("--google-api-key-file", type=Path, help="With --traffic-eta, read the Google Routes API key from an existing owner-only file.")
    p.add_argument("--student", help="Substring of the student's name or student ID.")
    p.add_argument("--trip", help="Trip selector such as a route label, run label, to_school, or from_school.")
    p.add_argument("--list-trips", action="store_true", help="List the selected student's trips and exit.")
    p.add_argument(
        "--preflight",
        action="store_true",
        help="Privately verify authentication, authorized-student access, and trip availability without printing account or route details.",
    )
    p.add_argument(
        "--current-eta",
        metavar="DIRECTION",
        help="Read the matching installed collector's current persisted ETA without signing in.",
    )
    p.add_argument(
        "--calibration-catch-up",
        action="store_true",
        help="Read an explicit private journal and write direction-scoped local calibration bundles; never contacts the data source.",
    )
    p.add_argument(
        "--calibration-store",
        type=Path,
        help="Optional owner-only calibration bundle directory; enables local terminal calibration and released-bundle consumption. With --calibration-catch-up it is required.",
    )
    p.add_argument(
        "--calibration-service-date",
        help="With --calibration-catch-up, completed service date (YYYY-MM-DD); defaults to the prior local day.",
    )
    p.add_argument(
        "--refresh-eta",
        action="store_true",
        help="Evaluate and record a new on-demand outlook instead of reusing a valid active collector outlook.",
    )
    p.add_argument("--watch", action="store_true", help="Keep polling instead of fetching one location.")
    p.add_argument("--service-calendar", type=Path, help="Optional private school-service calendar; scheduled jobs check it before authentication.")
    p.add_argument("--route-plan", type=Path, help="Optional owner-only JSON with a scoped ordered route and intermediate stops.")
    p.add_argument("--journal", type=Path, help="Private versioned observation and forecast database.")
    p.add_argument("--observe-through-school", action="store_true",
                   help="Morning only: after pickup arrival, privately observe through confirmed school arrival or the original --max-minutes deadline; requires --until-arrival and --journal.")
    p.add_argument("--until-departure", action="store_true", help="With --until-arrival, capture up to 20 minutes after arrival, ending two minutes after observed departure (at least the configured tail).")
    p.add_argument(
        "--until-arrival",
        action="store_true",
        help="With --watch, confirm arrival after two fresh GPS fixes, then capture the bounded post-arrival tail.",
    )
    p.add_argument(
        "--post-arrival-minutes",
        type=float,
        default=None,
        help="With --until-arrival, continue collecting this many minutes after target arrival confirmation (default: 5).",
    )
    p.add_argument(
        "--post-arrival-log",
        type=Path,
        help="With --until-arrival, write post-arrival tail samples to this separate private CSV.",
    )
    p.add_argument(
        "--max-minutes",
        type=float,
        help="With --watch, stop after this many minutes even if arrival is not confirmed (sleep/retry waits are capped; an in-flight request may finish later).",
    )
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL, help="Seconds between live GPS requests in --watch mode.")
    p.add_argument("--traffic-every", type=float, default=DEFAULT_TRAFFIC_INTERVAL, help="Minimum seconds between Google refreshes; adaptive phases set longer intervals.")
    p.add_argument("--traffic-max-age", type=float, default=DEFAULT_TRAFFIC_MAX_AGE, help="Maximum age in seconds for both traffic response and source GPS fix.")
    p.add_argument("--traffic-max-requests", type=int, default=DEFAULT_TRAFFIC_MAX_REQUESTS, help="Maximum traffic attempts per service journey, including failures.")
    p.add_argument("--traffic-eta", action="store_true", help="Explicitly allow sending bus and stop coordinates to Google Routes.")
    p.add_argument(
        "--leg-traffic-profile", choices=("disabled", "constrained", "leg-traffic-v1"),
        default="disabled", help="Experimental sequential leg traffic profile; disabled by default and not activated by installed collectors.",
    )
    p.add_argument("--google-api-key", default=os.environ.get("GOOGLE_MAPS_API_KEY"), help="Optional Google Routes API key; prefer GOOGLE_MAPS_API_KEY env var.")
    p.add_argument(
        "--save-google-api-key",
        action="store_true",
        help="Prompt invisibly and save/update the Google Routes API key in macOS Keychain, then exit.",
    )
    p.add_argument(
        "--forget-google-api-key",
        action="store_true",
        help="Remove the Google Routes API key from macOS Keychain and exit.",
    )
    p.add_argument("--log", type=Path, help="Optional CSV path for local history. Coordinates are sensitive, so logging is opt-in.")
    p.add_argument(
        "--state-file",
        type=Path,
        help="With --watch, atomically record private coordinate-free collector run health.",
    )
    p.add_argument(
        "--error-log",
        type=Path,
        help="With --watch, securely clear this launchd stderr log at run start.",
    )
    p.add_argument("--history", type=Path, help="Use a private tracker CSV as a local historical ETA model.")
    p.add_argument("--analyze-history", type=Path, help="Analyze a local tracker CSV and exit without signing in.")
    p.add_argument(
        "--doctor",
        action="store_true",
        help="Check private files, scheduled collectors, logs, and model readiness without signing in.",
    )
    p.add_argument(
        "--install-collectors",
        action="store_true",
        help="Securely install or repair the weekday morning and afternoon macOS collectors.",
    )
    p.add_argument("--json", action="store_true", help="Emit one JSON object per sample for automation/integration.")
    p.add_argument(
        "--notify",
        action="store_true",
        help="Show local macOS notifications for new persistent anomalies and configured arrival notices.",
    )
    p.add_argument(
        "--notify-before",
        action="append",
        type=float,
        default=[],
        metavar="MINUTES",
        help="Configure arrival notice thresholds; notices remain withheld until a supported notice policy is released.",
    )
    p.add_argument("--debug", action="store_true", help="Print endpoint/environment diagnostics (never prints tokens/passwords).")
    p.add_argument("--save-password", action="store_true", help="Prompt for the password and save/update it in macOS Keychain.")
    p.add_argument("--no-keychain", action="store_true", help="Do not read or offer to save a password in macOS Keychain.")
    p.add_argument("--forget-password", action="store_true", help="Remove this email's saved password from macOS Keychain and exit.")
    return p.parse_args(argv)


def _any_set(args: argparse.Namespace, names: Tuple[str, ...]) -> bool:
    return any(getattr(args, name) for name in names)


_CURRENT_ETA_CONFLICTS = (
    "email", "student", "trip", "list_trips", "watch",
    "password_file", "google_api_key_file",
    "service_calendar", "journal", "until_departure", "observe_through_school",
    "until_arrival", "post_arrival_log", "max_minutes",
    "log", "state_file", "error_log", "history",
    "traffic_eta", "notify", "notify_before", "refresh_eta",
)
# Truthiness is deliberate: it matches the original checks, so a zero
# --max-minutes does not count as supplied here.
_PREFLIGHT_CONFLICTS = (
    "service_calendar", "journal", "until_departure", "observe_through_school",
    "list_trips", "watch", "until_arrival", "post_arrival_log",
    "log", "state_file", "error_log", "history", "traffic_eta", "notify",
    "notify_before", "forget_password",
)
_LOCAL_MODES = (
    "analyze_history", "doctor", "install_collectors", "save_google_api_key",
    "forget_google_api_key", "preflight", "current_eta",
)

# Each rule is (is the combination invalid?, message), checked in order so the
# first failing rule's message is the one reported.
_Rule = Tuple[Callable[[argparse.Namespace], Any], str]

_RULES_BEFORE_POST_ARRIVAL: Tuple[_Rule, ...] = (
    (lambda a: not math.isfinite(a.interval) or a.interval < MIN_INTERVAL,
     f"Refusing --interval below {MIN_INTERVAL:g}s; "
     "the tracker defaults to 30s to be gentle on the data source."),
    (lambda a: not math.isfinite(a.traffic_every) or a.traffic_every < 60 or a.traffic_every > 86400,
     "--traffic-every must be finite and between 60 and 86400 seconds."),
    (lambda a: not math.isfinite(a.traffic_max_age) or not 60 <= a.traffic_max_age <= DEFAULT_TRAFFIC_MAX_AGE,
     f"--traffic-max-age must be finite and between 60 and {DEFAULT_TRAFFIC_MAX_AGE:g} seconds."),
    (lambda a: not isinstance(a.traffic_max_requests, int) or not 1 <= a.traffic_max_requests <= DEFAULT_TRAFFIC_MAX_REQUESTS,
     f"--traffic-max-requests must be between 1 and {DEFAULT_TRAFFIC_MAX_REQUESTS}."),
    (lambda a: a.install_collectors and (a.password_file or a.google_api_key_file),
     "Credential-file options configure existing runtime jobs; collector installation requires its existing credential setup."),
    (lambda a: a.password_file and (a.save_password or a.forget_password),
     "--password-file cannot be combined with password management commands."),
    (lambda a: a.google_api_key_file and (a.save_google_api_key or a.forget_google_api_key),
     "--google-api-key-file cannot be combined with API-key management commands."),
    (lambda a: a.save_password and a.no_keychain,
     "--save-password and --no-keychain cannot be used together."),
    (lambda a: sum(bool(getattr(a, name)) for name in _LOCAL_MODES) > 1,
     "Use only one analysis, doctor, preflight, collector-install, or Google API-key management command."),
    (lambda a: a.current_eta and (_any_set(a, _CURRENT_ETA_CONFLICTS) or a.leg_traffic_profile != "disabled"),
     "--current-eta accepts only a direction and optional --json or --debug."),
    (lambda a: a.refresh_eta and (a.watch or a.list_trips or not a.trip),
     "--refresh-eta requires a one-shot --trip request."),
    (lambda a: a.preflight and (
        _any_set(a, _PREFLIGHT_CONFLICTS)
        or a.post_arrival_minutes is not None or a.max_minutes is not None),
     "--preflight only accepts account/student/trip selectors, credential options, --json, and --debug."),
    (lambda a: a.save_google_api_key and a.no_keychain,
     "--save-google-api-key and --no-keychain cannot be used together."),
    (lambda a: a.until_arrival and not a.watch,
     "--until-arrival requires --watch."),
    (lambda a: a.until_departure and not a.until_arrival,
     "--until-departure requires --until-arrival."),
    (lambda a: a.observe_through_school and (not a.until_arrival or a.max_minutes is None or not a.journal),
     "--observe-through-school requires --until-arrival, --max-minutes, and --journal."),
    (lambda a: a.observe_through_school and canonical_direction(a.trip) == "fromSchool",
     "--observe-through-school is morning only."),
    (lambda a: a.post_arrival_log and not a.until_arrival,
     "--post-arrival-log requires --until-arrival."),
    (lambda a: not a.until_arrival and a.post_arrival_minutes is not None,
     "--post-arrival-minutes requires --until-arrival."),
)

_RULES_AFTER_POST_ARRIVAL: Tuple[_Rule, ...] = (
    # A one-shot read may name the collector state solely to adopt its fresh
    # journey identity.  The on-demand path remains read-only and never takes
    # the collector lease or writes this file.
    (lambda a: a.state_file and a.list_trips,
     "--state-file cannot be combined with --list-trips."),
    (lambda a: a.error_log and (not a.watch or a.list_trips),
     "--error-log requires a tracking --watch command."),
    (lambda a: a.notify_before and (not a.watch or not a.notify),
     "--notify-before requires both --watch and --notify."),
)


def _check_rules(args: argparse.Namespace, rules: Tuple[_Rule, ...]) -> None:
    for invalid, message in rules:
        if invalid(args):
            raise StopTimeError(message)


def _same_file(first: Path, second: Path) -> bool:
    try:
        return first.expanduser().resolve() == second.expanduser().resolve()
    except (OSError, RuntimeError):
        return False


def validate_args(args: argparse.Namespace) -> None:
    """Reject invalid flag combinations and normalize --post-arrival-minutes."""

    _check_rules(args, _RULES_BEFORE_POST_ARRIVAL)
    if args.log and args.post_arrival_log and _same_file(args.log, args.post_arrival_log):
        raise StopTimeError("--log and --post-arrival-log must point to different files.")
    if args.until_arrival and args.post_arrival_minutes is None:
        args.post_arrival_minutes = DEFAULT_POST_ARRIVAL_MINUTES
    elif args.post_arrival_minutes is None:
        args.post_arrival_minutes = 0.0
    if (
        not math.isfinite(args.post_arrival_minutes)
        or args.post_arrival_minutes < 0
        or args.post_arrival_minutes > MAX_POST_ARRIVAL_MINUTES
    ):
        raise StopTimeError(
            f"--post-arrival-minutes must be finite and between 0 and {MAX_POST_ARRIVAL_MINUTES:g}."
        )
    _check_rules(args, _RULES_AFTER_POST_ARRIVAL)
    try:
        ArrivalNoticeMonitor(args.notify_before, quality_ready=False)
    except ValueError as exc:
        raise StopTimeError(str(exc)) from None
    if args.max_minutes is not None and (
        not math.isfinite(args.max_minutes) or args.max_minutes <= 0
    ):
        raise StopTimeError("--max-minutes must be a positive finite number.")
