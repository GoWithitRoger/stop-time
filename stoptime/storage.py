"""Guarded offline migrations for the private tracker history log."""

from __future__ import annotations

import csv
import fcntl
import os
import stat
import tempfile
from pathlib import Path
from typing import Iterable, Optional

from stoptime.run_state import CollectorLease


def migrate_history_schema(
    path: Path,
    *,
    extra_fields: Iterable[str] = (
        "collectionPhase",
        "geofenceDepartureObserved",
        "journeyId",
        "predictionState",
        "predictionBlockedReason",
        "identityEvidenceState",
        "assignedVehicleId",
        "observedVehicleId",
        "trafficRequestDepartureAt",
        "trafficFetchedAt",
        "trafficSourceFixAt",
        "trafficSourceLatitude",
        "trafficSourceLongitude",
        "trafficDurationSeconds",
        "trafficRoadMiles",
        "trafficProvider",
        "trafficMethod",
        "trafficDestinationIdentity",
        "serviceDate",
        "direction",
        "outlookKind",
        "outlookStatusReason",
    ),
    lease: CollectorLease,
) -> Optional[Path]:
    """Add missing CSV columns under an already-held collector lease.

    Callers must stop all writers and hold the collector lease. Existing bytes
    are copied to a unique owner-only sibling before atomic replacement.
    """
    if not isinstance(lease, CollectorLease) or lease._descriptor is None:
        raise RuntimeError("History schema migration requires a held CollectorLease.")
    target = Path(path).expanduser()
    fields = [str(field).strip() for field in extra_fields]
    if any(not field for field in fields) or len(set(fields)) != len(fields):
        raise ValueError("Migration fields must be nonempty and unique.")

    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(target, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("History path is not a safe regular file.")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        with os.fdopen(os.dup(descriptor), newline="", encoding="utf-8") as source:
            reader = csv.DictReader(source)
            headers = list(reader.fieldnames or [])
            if not headers or len(headers) != len(set(headers)):
                raise ValueError("History header must be nonempty and unique")
            missing = [field for field in fields if field not in headers]
            if not missing:
                return None
            rows = list(reader)
            if any(None in row or any(value is None for value in row.values()) for row in rows):
                raise ValueError("History contains an incomplete or malformed row")

        backup_fd, backup_name = tempfile.mkstemp(
            prefix=f".{target.name}.schema-backup-", dir=str(target.parent)
        )
        backup = Path(backup_name)
        try:
            os.fchmod(backup_fd, 0o600)
            with os.fdopen(backup_fd, "wb") as handle:
                backup_fd = -1
                os.lseek(descriptor, 0, os.SEEK_SET)
                with os.fdopen(os.dup(descriptor), "rb") as original:
                    while chunk := original.read(1024 * 1024):
                        handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())

            temp_fd, temp_name = tempfile.mkstemp(
                prefix=f".{target.name}.schema-tmp-", dir=str(target.parent)
            )
            temporary = Path(temp_name)
            try:
                os.fchmod(temp_fd, 0o600)
                with os.fdopen(temp_fd, "w", newline="", encoding="utf-8") as handle:
                    temp_fd = -1
                    writer = csv.DictWriter(handle, fieldnames=headers + missing)
                    writer.writeheader()
                    for row in rows:
                        writer.writerow({header: row.get(header, "") or "" for header in headers + missing})
                    handle.flush()
                    os.fsync(handle.fileno())
                current, opened = os.lstat(target), os.fstat(descriptor)
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    raise OSError("History path changed during migration")
                os.replace(temporary, target)
                directory_fd = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                if temp_fd >= 0:
                    os.close(temp_fd)
                temporary.unlink(missing_ok=True)
        except Exception:
            raise
        return backup
    finally:
        if descriptor >= 0:
            os.close(descriptor)
