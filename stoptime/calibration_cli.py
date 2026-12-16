"""The explicit --calibration-catch-up command."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import stat
from pathlib import Path

from stoptime.household import zone
from stoptime.cli import (
    DEFAULT_INTERVAL,
    DEFAULT_TRAFFIC_INTERVAL,
    DEFAULT_TRAFFIC_MAX_AGE,
    DEFAULT_TRAFFIC_MAX_REQUESTS,
)
from stoptime.errors import StopTimeError
from stoptime.collection_lifecycle import _catch_up_lifecycle_status, post_completion_calibration_hook
from stoptime.journal import Journal


def _run_calibration_catch_up(args: argparse.Namespace) -> int:
    """Run local read-only journal calibration without collector startup.

    This branch intentionally sits outside the normal account/client/collector
    path.  One journal can contain both canonical directions, so each direction
    receives its own calibration store and active pointer.
    """
    if args.journal is None or args.calibration_store is None:
        raise StopTimeError(
            "--calibration-catch-up requires explicit --journal and --calibration-store paths."
        )
    if any(
        value
        for value in (
            args.email, args.student, args.trip, args.list_trips, args.preflight,
            args.password_file, args.google_api_key_file,
            args.current_eta, args.refresh_eta, args.watch, args.service_calendar,
            args.until_departure, args.observe_through_school, args.until_arrival, args.post_arrival_minutes,
            args.post_arrival_log, args.max_minutes, args.interval != DEFAULT_INTERVAL,
            args.traffic_every != DEFAULT_TRAFFIC_INTERVAL,
            args.traffic_max_age != DEFAULT_TRAFFIC_MAX_AGE,
            args.traffic_max_requests != DEFAULT_TRAFFIC_MAX_REQUESTS,
            args.traffic_eta, args.leg_traffic_profile != "disabled",
            args.save_google_api_key, args.forget_google_api_key, args.log,
            args.state_file, args.error_log, args.history, args.analyze_history,
            args.doctor, args.install_collectors, args.notify,
            args.notify_before, args.save_password, args.no_keychain, args.forget_password,
            args.debug,
        )
    ):
        raise StopTimeError(
            "--calibration-catch-up accepts only --journal, --calibration-store, "
            "--calibration-service-date, and optional --json."
        )
    journal_path = Path(args.journal).expanduser()
    try:
        info = os.lstat(journal_path)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_uid != os.getuid()
        ):
            raise OSError("journal must be an owner-only regular file")
    except OSError as exc:
        raise StopTimeError(f"Calibration journal is not a safe private file: {exc}") from None
    store_path = Path(args.calibration_store).expanduser()
    if not store_path.is_absolute():
        raise StopTimeError("--calibration-store must be an absolute private path.")
    if store_path.is_symlink():
        raise StopTimeError("Calibration store cannot be a symlink.")
    if store_path.exists():
        try:
            info = os.stat(store_path)
            if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.getuid():
                raise OSError("store must be an owner-only directory")
        except OSError as exc:
            raise StopTimeError(f"Calibration store is not a safe private directory: {exc}") from None
    else:
        try:
            store_path.mkdir(parents=True, mode=0o700)
            store_path.chmod(0o700)
        except OSError as exc:
            raise StopTimeError(f"Could not create private calibration store: {exc}") from None
    if args.calibration_service_date:
        try:
            service_date = dt.date.fromisoformat(args.calibration_service_date).isoformat()
        except ValueError:
            raise StopTimeError("--calibration-service-date must be an ISO date (YYYY-MM-DD).") from None
    else:
        service_date = (dt.datetime.now(zone()).date() - dt.timedelta(days=1)).isoformat()

    receipts = []
    journal_reader = Journal(journal_path, read_only=True)
    for direction in ("toSchool", "fromSchool"):
        lifecycle_status = _catch_up_lifecycle_status(
            journal_reader, service_date, direction
        )
        receipt = post_completion_calibration_hook(
            service_date=service_date,
            calibration_store=store_path / direction,
            journal_path=journal_path,
            direction=direction,
            local_test_only=True,
            status=lifecycle_status,
            effective_evidence=lifecycle_status == "completed",
        )
        receipts.append({
            key: receipt.get(key)
            for key in (
                "schemaVersion", "runKey", "serviceDate", "targetScope", "state",
                "reason", "bundleVersion", "algorithmVersion", "policyVersion", "updated",
            )
            if key in receipt
        })
    journal_reader.close()
    for receipt in receipts:
        print(json.dumps(receipt, separators=(",", ":"), sort_keys=True), flush=True)
    return 0
