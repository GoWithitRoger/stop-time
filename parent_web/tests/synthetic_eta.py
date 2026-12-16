"""Offline producer fixtures for the JavaScript contract/UI integration test."""
import datetime as dt
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
import household_support  # noqa: F401  (installs a synthetic household)
from stoptime.forecasting import IssueDecision, OutlookResult
from stoptime.journal import Journal
from stoptime.parent import iso, snapshot

now = dt.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
case = sys.argv[2]
day = now.astimezone(ZoneInfo("America/Chicago")).date().isoformat()
direction = "fromSchool"
journey = "synthetic-exact-journey"
issued = now - dt.timedelta(minutes=25 if case == "passed" else 5)
arrival = now - dt.timedelta(minutes=5) if case == "passed" else now + dt.timedelta(minutes=12)
fix = issued
traffic_at = now - dt.timedelta(minutes=15)
used = case != "missing_traffic"
method = "route_traffic_current" if used else "route_history_current"
run = {"serviceDate": day, "direction": direction, "journeyId": journey,
       "assignmentTargetHash": "synthetic-private-assignment", "phase": "tracking",
       "arrivalConfirmed": False, "updatedAt": iso(now), "lastSuccessfulApiAt": iso(now)}
if case == "source_paused":
    run.update(updatedAt=iso(now - dt.timedelta(minutes=4)), phase="failed", exitReason="fatal_error")
if case == "wrong_day":
    run["serviceDate"] = (now.astimezone(ZoneInfo("America/Chicago")).date() - dt.timedelta(days=1)).isoformat()
if case in {"no_service", "cancelled"}:
    run.update(phase="completed", exitReason=case)
if case == "confirmed_arrival":
    run.update(phase="completed", arrivalConfirmed=True, exitReason="arrival_confirmed")

with tempfile.TemporaryDirectory() as folder:
    directory = Path(folder)
    journal = Journal(directory / "observations.sqlite3")
    provenance = {"gps": {"fixAt": iso(fix)},
                  "identity": {"state": "matched"}, "traffic": {"state": "aged_moving" if used else "unavailable",
                      "disposition": "used" if used else "unavailable", "reasonCodes": [] if used else ["traffic_not_collected"],
                      **({"provider": "synthetic", "method": "traffic_aware", "fetchedAt": iso(traffic_at), "sourceFixAt": iso(fix),
                          "requestDepartureAt": iso(fix), "durationSeconds": 1020,
                          "sourceLatitude": 0.1, "sourceLongitude": 0.2} if used else {})}}
    result = OutlookResult(service_date=day, service_timezone="America/Chicago", direction=direction,
        journey_id="synthetic-wrong-route" if case == "wrong_route" else journey, target_event="geofence",
        issued_at=issued, evidence_at=fix, outlook_kind="point_forecast",
        estimate_minutes=(arrival - issued).total_seconds() / 60, predicted_arrival_at=arrival,
        predicted_arrival_low_at=arrival - dt.timedelta(minutes=2), predicted_arrival_high_at=arrival + dt.timedelta(minutes=3),
        method=method, evidence_status="limited", status_reason="selected", provenance=provenance,
        trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": "synthetic-original"})
    journal.record_outlook(result, IssueDecision(True, True, primary_cause="scheduled", causes=("scheduled",), opportunity_key="synthetic-original"))
    if case == "insufficient_latest":
        insufficient = OutlookResult(service_date=day, service_timezone="America/Chicago", direction=direction,
            journey_id=journey, target_event="geofence", issued_at=now, evidence_at=now,
            outlook_kind="insufficient_evidence", method="none", evidence_status="limited", status_reason="no_current_fix",
            provenance={"traffic": {"state": "unavailable", "disposition": "unavailable", "reasonCodes": ["traffic_not_collected"]}})
        journal.record_outlook(insufficient, IssueDecision(True, True, primary_cause="scheduled", causes=("scheduled",), opportunity_key="synthetic-insufficient"))
    if case in {"hard_identity", "target_changed"}:
        journal.record_telemetry({"observedAt": iso(now), "receivedAt": iso(now), "fixAt": iso(now),
            "serviceDate": day, "direction": direction, "journeyId": journey, "targetEvent": "geofence",
            "telemetryState": "fresh", "identityEvidenceState": "mismatched" if case == "hard_identity" else "matched",
            **({"targetChanged": True} if case == "target_changed" else {})})
    if case == "confirmed_arrival":
        journal.record_outcome(iso(now - dt.timedelta(minutes=1)), service_date=day, direction=direction,
                               target_event="geofence", journey_id=journey)
    journal.close()
    def read_run(path):
        return run if Path(path).name in {"afternoon-state.json", "fromSchool-state.json"} else None
    with patch("stoptime.parent.read_run_state", side_effect=read_run):
        produced = snapshot(directory, now=now)
    produced["selectedDirection"] = direction
    print(json.dumps(produced, separators=(",", ":")))
