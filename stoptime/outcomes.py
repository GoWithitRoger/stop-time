"""Persisting issued outlooks, transition outcomes, and morning samples."""

from __future__ import annotations

import argparse
import datetime as dt
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Optional

from stoptime.attempts import AttemptConfig
from stoptime.forecasting import IssueDecision, OutlookResult
from stoptime.journal import Journal
from stoptime.morning_status import MorningStatusStore
from stoptime.telemetry import parse_server_time


def _persist_issued_outlook(
    path: Optional[Path],
    outlook: OutlookResult,
    decision: IssueDecision,
    *,
    now: dt.datetime,
) -> OutlookResult:
    """Persist and then re-read the exact canonical issued outlook."""

    canonical = replace(
        outlook,
        evidence_reused=decision.evidence_reused,
        source_outlook_id=decision.existing_outlook_id,
    )
    if path is None:
        return canonical
    journal = Journal(path.expanduser())
    try:
        if not decision.should_issue:
            # A duplicate/reuse decision is a reference to the immutable
            # source row, not a new evaluation.  Emit that persisted payload
            # and carry the decision's linkage metadata on the outward copy.
            if decision.existing_outlook_id:
                persisted = journal.outlook_by_id(
                    str(decision.existing_outlook_id),
                    now=now,
                    max_age_seconds=315360000.0,
                )
                if isinstance(persisted, dict):
                    try:
                        source = OutlookResult.from_dict(persisted)
                        return replace(
                            source,
                            source_outlook_id=(
                                decision.existing_outlook_id
                                or source.outlook_id
                            ),
                            evidence_reused=decision.evidence_reused,
                        )
                    except (TypeError, ValueError):
                        pass
            return canonical
        receipt = journal.record_outlook(canonical, decision)
        persisted_id = receipt.get("outlookId") or receipt.get("id")
        if not persisted_id:
            return canonical
        # Read by receipt identity for both insertion and duplicate.  Current
        # selection is intentionally not used: duplicate opportunities can be
        # older than the newest record while remaining the canonical payload.
        persisted = journal.outlook_by_id(
            str(persisted_id), now=now, max_age_seconds=315360000.0
        )
        if isinstance(persisted, dict):
            try:
                return OutlookResult.from_dict(persisted)
            except (TypeError, ValueError):
                return replace(canonical, outlook_id=str(persisted_id))
        return replace(canonical, outlook_id=str(persisted_id))
    finally:
        journal.close()


def _attempt_config(args: argparse.Namespace) -> AttemptConfig:
    return AttemptConfig(
        traffic_enabled=bool(getattr(args, "traffic_eta", False)),
        traffic_max_age_seconds=getattr(args, "traffic_max_age", None),
        traffic_max_requests=getattr(args, "traffic_max_requests", None),
        poll_interval_seconds=getattr(args, "interval", None),
    )


def record_transition_outcome_once(
    journal: Journal,
    actual_at: Any,
    *,
    service_date: str,
    direction: str,
    target_event: str,
    journey_id: str,
    transition_state: Dict[str, Any],
    uncertainty_minutes: Optional[float] = None,
    prediction_state: Optional[str] = None,
    identity_evidence_state: Optional[str] = None,
    target_identity_hash: Optional[str] = None,
) -> Optional[str]:
    """Invoke Journal transition recording once for one runtime transition.

    The mutable marker is caller-owned and can be persisted with run state;
    Journal remains the append-only/idempotent authority across process
    restarts.
    """
    marker = f"{target_event}Recorded"
    if transition_state.get(marker):
        return None
    identifier = journal.record_transition_outcome(
        actual_at,
        service_date=service_date,
        direction=direction,
        target_event=target_event,
        journey_id=journey_id,
        uncertainty_minutes=uncertainty_minutes,
        prediction_state=prediction_state,
        identity_evidence_state=identity_evidence_state,
        target_identity_hash=target_identity_hash,
    )
    transition_state[marker] = True
    return identifier


def record_morning_sample(journal_path, sample, *, service_date, journey_id, assignment_hash, observe=True):
    """Observe the school only after validated pickup and departure outcomes."""
    journal = store = None
    try:
        journal = Journal(journal_path, read_only=True)
        pickup = journal.confirmed_arrival_outcome(journey_id, service_date, "toSchool")
        departure = journal.confirmed_transition_outcome(journey_id, service_date, "toSchool", "departure")
        pickup_at, departure_at = (item.get("actual_at") if item else None for item in (pickup, departure))
        now = parse_server_time(sample.get("observedAt")) or dt.datetime.now(dt.timezone.utc)
        store = MorningStatusStore(journal_path)
        if observe:
            store.record_sample(sample, service_date=service_date, journey_id=journey_id,
                                assignment_hash=assignment_hash, pickup_at=pickup_at,
                                departure_at=departure_at, now=now)
        return store.school_arrival(service_date=service_date, journey_id=journey_id,
                                    assignment_hash=assignment_hash, pickup_at=pickup_at,
                                    departure_at=departure_at, now=now)
    except (OSError, ValueError, sqlite3.Error):
        return None
    finally:
        if journal is not None:
            journal.close()
        if store is not None:
            store.close()
