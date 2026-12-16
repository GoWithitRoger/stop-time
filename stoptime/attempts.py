"""Capture point-in-time evidence for each forecast attempt.

Interface: ``AttemptConfig`` (the four effective settings recorded with every
attempt) and ``record_prediction_attempt``.  Kept apart from stoptime.evidence,
which stays a pure serializer, because recording needs the journal and the
loaded evaluation callables.  Neither the tracker nor the planning service is
imported here, so both can record attempts without depending on each other.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from stoptime.household import household
from stoptime.eta_policy import evaluate_route_eta, outlook_from_evaluation, schedule_evaluation, target_identity_hash
from stoptime.evidence import (
    capture_evaluation as capture_prediction_evaluation,
    capture_history as capture_prediction_history,
    capture_route_selection as capture_prediction_route,
    capture_runtime as capture_prediction_runtime,
    capture_sample as capture_prediction_sample,
    capture_traffic_result as capture_prediction_traffic,
)
from stoptime.forecasting import ForecastIssuancePolicy, IssueDecision, OutlookResult
from stoptime.history import CandidateEvaluation, HistoryModel
from stoptime.journal import Journal


@dataclass(frozen=True)
class AttemptConfig:
    traffic_enabled: bool = False
    traffic_max_age_seconds: Optional[float] = None
    traffic_max_requests: Optional[int] = None
    poll_interval_seconds: Optional[float] = None


def record_prediction_attempt(
    path: Optional[Path], *, producer: str, attempted_at: dt.datetime,
    outlook: Optional[OutlookResult], decision: Union[IssueDecision, Mapping[str, Any]], sample: Mapping[str, Any],
    history_model: Optional[HistoryModel], config: AttemptConfig,
    evaluation: Optional[CandidateEvaluation] = None, route_selection: Any = None,
    traffic_result: Any = None, decision_inputs: Optional[Mapping[str, Any]] = None,
    runtime_callables: Optional[Mapping[str, Any]] = None,
    scope: Optional[Mapping[str, Any]] = None,
) -> None:
    """Capture already-loaded evaluation evidence before forecast persistence."""
    if path is None:
        return
    attempt_scope = scope
    try:
        target_hash = target_identity_hash(sample.get("_targetIdentity")) or sample.get("targetIdentityHash")
        attempt_scope = dict(scope or {
            "serviceDate": outlook.service_date if outlook else sample.get("serviceDate"),
            "direction": outlook.direction if outlook else sample.get("direction"),
            "journeyId": outlook.journey_id if outlook else sample.get("journeyId"),
            "targetEvent": outlook.target_event if outlook else "geofence",
            "targetIdentityHash": target_hash,
        })
        model_timezone = (
            getattr(history_model, "local_timezone", None)
            or getattr(getattr(history_model, "learning", None), "local_timezone", None)
        )
        loaded_callables = {
            "tracker.evaluate_route_eta": evaluate_route_eta,
            "tracker.schedule_evaluation": schedule_evaluation,
            "tracker.outlook_from_evaluation": outlook_from_evaluation,
            "policy.decide": ForecastIssuancePolicy.decide,
            "history.from_csv": HistoryModel.from_csv,
        }
        loaded_callables.update(runtime_callables or {})
        snapshots: dict[str, Any] = {
            "inputs": {
                "capturedAt": attempted_at,
                "sample": capture_prediction_sample(sample),
                "selectedRoute": capture_prediction_route(route_selection) if route_selection is not None else None,
                "trafficEvidence": capture_prediction_traffic(traffic_result) if traffic_result is not None else None,
                "evaluation": capture_prediction_evaluation(evaluation) if evaluation is not None else None,
                "decisionInputs": dict(decision_inputs or {}),
            },
            "runtime": capture_prediction_runtime(now=attempted_at, callables=loaded_callables),
            "config": {
                "capturedAt": attempted_at,
                "effective": {
                    "trafficEnabled": config.traffic_enabled,
                    "trafficMaxAgeSeconds": config.traffic_max_age_seconds,
                    "trafficMaxRequests": config.traffic_max_requests,
                    "pollIntervalSeconds": config.poll_interval_seconds,
                    "localTimezone": getattr(model_timezone, "key", str(model_timezone))
                        if model_timezone is not None else household().timezone,
                },
            },
        }
        if history_model is not None and callable(getattr(history_model, "evidence_inputs", None)):
            snapshots["history"] = capture_prediction_history(history_model, attempted_at)
        capture_limitations = ["estimator_replay_not_claimed"]
        if history_model is not None and "history" not in snapshots:
            capture_limitations.append("history_snapshot_unavailable")
        runtime_payload = json.loads(snapshots["runtime"].payload_json)
        if runtime_payload.get("releaseMetadataState") == "malformed":
            capture_limitations.append("runtime_release_metadata_malformed")
        if runtime_payload.get("sourceArtifactState") != "complete":
            capture_limitations.append("runtime_source_artifacts_incomplete")
        if runtime_payload.get("loadedCodeBindingState") != "complete":
            capture_limitations.append("runtime_callable_binding_incomplete")
        journal = Journal(path.expanduser())
        try:
            journal.record_prediction_attempt(
                producer=producer, attempted_at=attempted_at,
                scope=attempt_scope, snapshots=snapshots, outlook=outlook, decision=decision,
                reconstruction_scope="captured_normalized_inputs",
                limitations=capture_limitations,
            )
        finally:
            journal.close()
    except Exception:
        # Evidence capture is auxiliary to the ordinary immutable forecast write.
        # Keep a masked diagnostic, then let that ordinary write report its own errors.
        try:
            failure_scope = attempt_scope if isinstance(attempt_scope, Mapping) else {}
            journal = Journal(path.expanduser())
            try:
                journal.record_event(
                    "journal_failure", occurred_at=attempted_at,
                    journey_id=(outlook.journey_id if outlook else failure_scope.get("journeyId")),
                    service_date=(outlook.service_date if outlook else failure_scope.get("serviceDate")),
                    direction=(outlook.direction if outlook else failure_scope.get("direction")),
                    metadata={"producer": producer, "reason": "prediction_evidence_capture_failed"},
                )
            finally:
                journal.close()
        except Exception:
            print("Prediction evidence capture was incomplete.", file=sys.stderr)
