"""Private history CSV appending and tail repair, plus traffic-history capture."""

from __future__ import annotations

import csv
import datetime as dt
import fcntl
import os
import stat
from pathlib import Path
from typing import Any, Dict, Iterable

from stoptime.errors import StopTimeError
from stoptime.eta_policy import target_identity_hash
from stoptime.route_acquisition import RouteTrafficResult


def capture_route_traffic_history(
    sample: Dict[str, Any],
    acquired: RouteTrafficResult,
    *,
    now: dt.datetime,
) -> None:
    """Flatten the original provider request, never its projected remainder.

    Acquisition keeps progress separate from its immutable provider evidence.
    Cached requests therefore retain their original source coordinates and
    clocks, even when a newer GPS fix supports a shorter remaining journey.
    """
    evidence = acquired.evidence
    if evidence is None:
        return
    target_identity = sample.get("_targetIdentity")
    # The provider request carries a digest. Restore the private CSV identity
    # only when it describes that same destination, never a newer assignment.
    destination_identity = (
        target_identity
        if target_identity_hash(target_identity) == evidence.target_id
        else evidence.target_id
    )
    if len(evidence.waypoint_ids) > 2:
        method = "ordered_route_traffic_aware"
    elif evidence.origin_kind == "fixed_stop":
        method = "traffic_aware_fixed_origin"
    else:
        method = "traffic_aware"
    sample.update({
        "trafficEtaMinutes": evidence.duration_seconds / 60.0,
        "trafficRoadMiles": evidence.distance_meters / 1609.344,
        "trafficAgeSeconds": max(0.0, (now - evidence.fetched_at).total_seconds()),
        "trafficRequestDepartureAt": evidence.provider_departure_at.isoformat(),
        "trafficFetchedAt": evidence.fetched_at.isoformat(),
        "trafficSourceFixAt": (
            evidence.observed_gps_at.isoformat() if evidence.observed_gps_at else None
        ),
        "trafficSourceLatitude": evidence.waypoint_coordinates[0][0],
        "trafficSourceLongitude": evidence.waypoint_coordinates[0][1],
        "trafficDurationSeconds": evidence.duration_seconds,
        "trafficProvider": "google_routes",
        "trafficMethod": method,
        "trafficDestinationIdentity": destination_identity,
    })


def append_csv(
    path: Path,
    sample: Dict[str, Any],
    *,
    required_fields: Iterable[str] = (),
) -> None:
    # Runtime-only objects support identity gating and forecast evaluation but
    # are not durable CSV columns. Their flattened evidence is persisted in the
    # explicit history fields instead.
    history_sample = {
        key: value
        for key, value in sample.items()
        if not key.startswith("_")
        and key not in {
            "trafficSnapshot", "agedTrafficSnapshot", "trafficDisposition",
            "legTrafficChain", "originStopTime", "issuedAt",
            "trafficProjectedRemainingSeconds", "trafficProjectionAgeSeconds",
            "trafficProjectionAtStop",
        }
    }
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        raise StopTimeError(f"Could not inspect private history log {path}: {exc}") from None
    if existing is not None and not stat.S_ISREG(existing.st_mode):
        raise StopTimeError(f"Private history log {path} is not a safe regular file.")
    fields = list(history_sample.keys())
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise StopTimeError(f"Could not open private history log {path}: {exc}") from None
    try:
        opened = os.fstat(fd)
        current = os.lstat(path)
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
        ):
            raise StopTimeError(
                f"Private history log {path} changed or is not a safe regular file."
            )
        os.fchmod(fd, 0o600)
    except StopTimeError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise StopTimeError(
            f"Could not validate private history log {path}: {exc}"
        ) from None
    with os.fdopen(fd, "a+", newline="", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        _discard_incomplete_csv_tail(f.fileno(), path)
        empty = os.fstat(f.fileno()).st_size == 0
        required = tuple(dict.fromkeys(str(field) for field in required_fields))
        missing = [field for field in required if field not in fields]
        if missing and not empty:
            raise StopTimeError(
                f"History log {path} is missing required fields: {', '.join(missing)}."
            )
        if not empty:
            f.seek(0)
            try:
                existing_fields = next(csv.reader(f))
            except (StopIteration, csv.Error) as exc:
                raise StopTimeError(f"Could not read history log header {path}: {exc}") from None
            if not existing_fields or len(existing_fields) != len(set(existing_fields)):
                raise StopTimeError(f"History log {path} has an invalid CSV header.")
            missing = [field for field in required if field not in existing_fields]
            if missing:
                raise StopTimeError(
                    f"History log {path} is missing required fields: {', '.join(missing)}."
                )
            fields = existing_fields
            f.seek(0, os.SEEK_END)
        # Runtime provenance may be richer than an older private CSV header;
        # additive route-stage and traffic-context fields are safely omitted
        # from an older file. Any unrelated schema drift remains fail-closed.
        additive_route_fields = {
            "routeStage", "routeProgressState", "routeStageState",
            "stageEvidenceKind", "remainingStopIds", "remainingStopSignature",
            "movementState", "routeStageStopKey", "routeStageEnteredAt",
            "remainingOccurrenceSuffix", "routeProgressMiles",
            "routeProgressCompatible", "routeProgressEvidence",
            "trafficRequestDepartureAt", "trafficFetchedAt", "trafficSourceFixAt",
            "trafficSourceLatitude", "trafficSourceLongitude", "trafficDurationSeconds",
            "trafficProvider", "trafficMethod", "trafficDestinationIdentity",
        }
        extras = set(history_sample) - set(fields)
        unexpected = extras - additive_route_fields
        if unexpected:
            raise StopTimeError(
                f"History log {path} is missing fields for this sample: dict contains fields not in fieldnames: {sorted(unexpected)}"
            )
        history_sample = {field: history_sample.get(field) for field in fields}
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="raise")
        if empty:
            w.writeheader()
        try:
            w.writerow(history_sample)
        except ValueError as exc:
            raise StopTimeError(
                f"History log {path} is missing fields for this sample: {exc}"
            ) from None
        f.flush()
        os.fsync(f.fileno())


def _discard_incomplete_csv_tail(descriptor: int, path: Path) -> bool:
    """Discard only an unterminated final CSV record from a tracker-owned log."""

    size = os.fstat(descriptor).st_size
    if size == 0:
        return False
    os.lseek(descriptor, -1, os.SEEK_END)
    if os.read(descriptor, 1) == b"\n":
        os.lseek(descriptor, 0, os.SEEK_END)
        return False

    os.lseek(descriptor, 0, os.SEEK_SET)
    in_quotes = False
    quote_pending = False
    offset = 0
    last_record_end = 0
    while True:
        chunk = os.read(descriptor, 64 * 1024)
        if not chunk:
            break
        for byte in chunk:
            offset += 1
            if in_quotes:
                if quote_pending:
                    if byte == ord('"'):
                        quote_pending = False
                        continue
                    in_quotes = False
                    quote_pending = False
                elif byte == ord('"'):
                    quote_pending = True
                    continue
                else:
                    continue
            if byte == ord('"'):
                in_quotes = True
            elif byte == ord("\n"):
                last_record_end = offset

    if last_record_end == 0:
        raise StopTimeError(
            f"History log {path} has an incomplete header and cannot be recovered safely."
        )
    os.ftruncate(descriptor, last_record_end)
    os.fsync(descriptor)
    os.lseek(descriptor, 0, os.SEEK_END)
    return True


def repair_history_csv_tail(path: Path) -> bool:
    """Recover a tracker-owned log after an interrupted append, if necessary."""

    path = path.expanduser()
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise StopTimeError(f"Could not inspect private history log {path}: {exc}") from None
    if not stat.S_ISREG(existing.st_mode):
        raise StopTimeError(f"Private history log {path} is not a safe regular file.")
    flags = os.O_RDWR
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise StopTimeError(f"Could not open private history log {path}: {exc}") from None
    try:
        opened = os.fstat(descriptor)
        current = os.lstat(path)
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
        ):
            raise StopTimeError(
                f"Private history log {path} changed or is not a safe regular file."
            )
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return _discard_incomplete_csv_tail(descriptor, path)
    finally:
        os.close(descriptor)
