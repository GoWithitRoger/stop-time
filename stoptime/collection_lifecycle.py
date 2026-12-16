"""Journaled collection start/end events and the post-completion calibration hook."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from stoptime.eta_policy import target_identity_hash
from stoptime.history import _target_identity as history_target_identity
from stoptime.journal import Journal
from stoptime.trips import _trip_target_stop, as_coordinate


def _journal_has_open_collection(
    journal: Journal,
    *,
    journey_id: Optional[str],
    service_date: str,
    direction: str,
) -> bool:
    """Return whether this exact journey currently has an open lifecycle."""

    row = journal._db.execute(
        "SELECT 1 FROM operational_events WHERE event_type='collection_started' "
        "AND journey_id IS ? AND service_date=? AND direction=? "
        "AND NOT EXISTS (SELECT 1 FROM operational_events ended WHERE "
        "ended.event_type='collection_ended' AND ended.journey_id IS operational_events.journey_id "
        "AND ended.service_date=operational_events.service_date AND ended.direction=operational_events.direction "
        "AND ended.occurred_at>=operational_events.occurred_at) LIMIT 1",
        (journey_id, service_date, direction),
    ).fetchone()
    return row is not None


def _record_collection_event(
    path: Optional[Path],
    event_type: str,
    *,
    journey_id: Optional[str],
    service_date: str,
    direction: str,
    reason: Optional[str] = None,
    target_identity_hash_value: Optional[str] = None,
) -> None:
    """Record a bounded collector lifecycle event, if journaling is enabled."""

    if path is None:
        return
    journal = Journal(path.expanduser())
    try:
        metadata = {"reason": reason} if reason else {}
        if target_identity_hash_value is not None:
            metadata["targetIdentityHash"] = target_identity_hash_value
        journal.record_event(
            event_type,
            journey_id=journey_id,
            service_date=service_date,
            direction=direction,
            metadata=metadata or None,
        )
    finally:
        journal.close()


def _trip_target_identity_hash(trip: Mapping[str, Any]) -> Optional[str]:
    """Use the forecast target identity algorithm for lifecycle linkage."""
    target = _trip_target_stop(dict(trip))
    identity = history_target_identity(
        as_coordinate(target.get("latitude"), latitude=True),
        as_coordinate(target.get("longitude"), latitude=False),
        target.get("scheduled_time"),
    )
    return target_identity_hash(identity)


def _close_open_collection_events(
    path: Optional[Path],
    *,
    reason: str,
    journey_id: Optional[str] = None,
) -> None:
    """Close a started lifecycle exactly once after abnormal collector exit."""

    if path is None:
        return
    journal = Journal(path.expanduser())
    try:
        clauses = [
            "started.event_type='collection_started'",
            "NOT EXISTS (SELECT 1 FROM operational_events ended WHERE "
            "ended.event_type='collection_ended' AND ended.journey_id IS started.journey_id "
            "AND ended.service_date=started.service_date AND ended.direction=started.direction "
            "AND ended.occurred_at>=started.occurred_at)",
        ]
        params: List[Any] = []
        if journey_id is not None:
            clauses.append("started.journey_id=?")
            params.append(journey_id)
        rows = journal._db.execute(
            "SELECT started.journey_id, started.service_date, started.direction, started.metadata_json "
            "FROM operational_events started WHERE " + " AND ".join(clauses),
            params,
        ).fetchall()
        for row in rows:
            try:
                started_metadata = json.loads(row[3] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                started_metadata = {}
            ended_metadata = {"reason": reason}
            target_hash = started_metadata.get("targetIdentityHash") if isinstance(started_metadata, Mapping) else None
            if isinstance(target_hash, str) and re.fullmatch(r"[a-f0-9]{64}", target_hash):
                ended_metadata["targetIdentityHash"] = target_hash
            if reason == "arrival_unconfirmed":
                journal.record_event(
                    "arrival_unconfirmed",
                    journey_id=row[0], service_date=row[1], direction=row[2],
                    metadata={**ended_metadata, "reason": "collection_timeout"},
                )
            journal.record_event(
                "collection_ended",
                journey_id=row[0], service_date=row[1], direction=row[2],
                metadata=ended_metadata,
            )
    finally:
        journal.close()


def post_completion_calibration_hook(
    *,
    service_date: str,
    calibration_store: Optional[Path] = None,
    journal_path: Optional[Path] = None,
    direction: Optional[str] = None,
    target_identity: Optional[str] = None,
    records: Optional[Iterable[Mapping[str, Any]]] = None,
    local_test_only: bool = False,
    status: str = "completed",
    effective_evidence: Optional[bool] = None,
) -> Dict[str, Any]:
    """Run the daily calibrator only when explicitly enabled locally.

    Collector completion never silently mutates a model bundle.  Callers must
    opt into this test/local hook and provide a private destination; absent or
    malformed evidence produces a bounded ``not_run`` result.
    """
    if not calibration_store:
        return {"state": "not_run", "reason": "calibration_store_missing"}
    if status == "no_service" and not target_identity:
        return {"state": "no_update", "reason": "target_identity_missing"}
    try:
        from stoptime.calibration import DailyCalibrator
        store_path = Path(calibration_store).expanduser()
        journal = Journal(Path(journal_path).expanduser(), read_only=True) if journal_path else None
        try:
            calibrator = DailyCalibrator(store_path, journal=journal)
            receipt = calibrator.run_day(
                service_date,
                records,
                direction=direction,
                target_identity=target_identity,
                status=status,
                effective_evidence=effective_evidence,
            )
        finally:
            if journal is not None:
                journal.close()
        return dict(receipt) if isinstance(receipt, Mapping) else {"state": "not_run", "reason": "invalid_calibration_receipt"}
    except Exception as exc:
        return {"state": "not_run", "reason": f"calibration_failed:{type(exc).__name__}"}


def _catch_up_lifecycle_status(journal: Journal, service_date: str, direction: str) -> str:
    """Derive a terminal lifecycle only from explicit journal evidence.

    An empty journal is retained as a no-data compatibility case.  Once a
    collection window or telemetry exists, partial evidence is never promoted
    to ``completed`` merely because the catch-up command was run.
    """
    try:
        rows = journal._db.execute(
            "SELECT event_type, metadata_json FROM operational_events "
            "WHERE service_date=? AND direction=? ORDER BY occurred_at,created_at,rowid",
            (service_date, direction),
        ).fetchall()
    except (AttributeError, OSError, TypeError):
        return "incomplete"
    if not rows:
        return "no_data"
    saw_start = False
    saw_end = False
    terminal: Optional[str] = None
    for row in rows:
        event_type = str(row[0] or "")
        if event_type == "collection_started":
            saw_start = True
        if event_type == "arrival_unconfirmed":
            terminal = "arrival_unconfirmed"
        if event_type != "collection_ended":
            continue
        saw_end = True
        try:
            metadata = json.loads(row[1] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            metadata = {}
        reason = str(metadata.get("reason") or "").strip().casefold()
        if reason in {"arrival_confirmed", "completed", "completed_eligible"}:
            terminal = "completed"
        elif reason in {"no_service", "no-service"}:
            terminal = "no_service"
        elif reason in {"no_gps", "no-gps", "startup_timeout"}:
            terminal = "no_gps"
        elif reason in {"identity_invalid", "assignment_changed", "target_changed"}:
            terminal = "identity_invalid"
        elif reason in {"arrival_unconfirmed", "time_limit"}:
            terminal = "arrival_unconfirmed" if reason == "arrival_unconfirmed" else "incomplete"
        else:
            terminal = terminal or "incomplete"
    if terminal is not None:
        return terminal
    return "incomplete" if saw_start or not saw_end else "incomplete"
