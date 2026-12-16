"""Healthy synthetic demo snapshots produced by the real producer.

Usage: demo_snapshot.py NOW_ISO SCENARIO [MINUTES [PATH_INDEX]]
  SCENARIO is on_the_way, almost_there, arrived or morning_planning. MINUTES overrides the
  minutes until arrival; PATH_INDEX (0-20) sets how far along the route an on_the_way bus is.
  The animation script uses both to step one trip through its stages.

Health is supplied the way production supplies it: a journal on disk plus fresh
run-state receipts that the producer reads. Only the run-state reader is patched
(to serve in-memory receipts); no production code is special-cased. Everything
is synthetic: timezone America/Denver, no coordinates, contact Demo.
"""
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

SCENARIOS = ("on_the_way", "almost_there", "arrived", "morning_planning")
HOUSEHOLD = {
    "timezone": "America/Denver",
    "collectionStart": {"toSchool": "06:20", "fromSchool": "15:15"},
    "reminders": {"toSchool": "07:15", "fromSchool": "16:00"},
    "predepartureCutoff": "05:15",
    "agentLabelPrefix": "com.example.stop-time-demo",
    "publishOrigins": ["https://stop-time-demo.example.workers.dev"],
    "contact": {"name": "Demo", "email": "demo@example.com"},
}


def main(argv):
    now = dt.datetime.fromisoformat(argv[1].replace("Z", "+00:00"))
    case = argv[2]
    if case not in SCENARIOS:
        raise SystemExit("Unknown scenario: " + case)
    with tempfile.TemporaryDirectory() as folder:
        directory = Path(folder)
        household = directory / "household.local.json"
        household.write_text(json.dumps(HOUSEHOLD), encoding="utf-8")
        os.environ["STOPTIME_HOUSEHOLD_FILE"] = str(household)
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from stoptime.forecasting import IssueDecision, OutlookResult
        from stoptime.journal import Journal
        from stoptime.parent import iso, snapshot
        minutes = float(argv[3]) if len(argv) > 3 else None
        path_index = int(argv[4]) if len(argv) > 4 else None
        produced = build(now, case, directory, Journal, OutlookResult, IssueDecision, iso, snapshot,
                         minutes=minutes, path_index=path_index)
        print(json.dumps(produced, separators=(",", ":")))


def build(now, case, directory, Journal, OutlookResult, IssueDecision, iso, snapshot,
          minutes=None, path_index=None):
    zone = ZoneInfo("America/Denver")
    day = now.astimezone(zone).date().isoformat()
    morning = case == "morning_planning"
    direction = "toSchool" if morning else "fromSchool"
    journey = "demo-journey"
    if minutes is None:
        minutes = {"on_the_way": 12, "almost_there": 2, "arrived": 0, "morning_planning": 20}[case]
    issued = now - dt.timedelta(seconds=30)
    fix = now - dt.timedelta(seconds=20)
    traffic_at = now - dt.timedelta(seconds=60)
    arrival = now + dt.timedelta(minutes=minutes)
    spread = 1 if case == "almost_there" else 2
    arrived = case == "arrived"
    # Fresh collector receipt, as the running collector would write it.
    run = {"serviceDate": day, "direction": direction, "journeyId": journey,
           "assignmentTargetHash": "demo-assignment", "phase": "tracking",
           "arrivalConfirmed": False, "startedAt": iso(now - dt.timedelta(minutes=20)),
           "updatedAt": iso(now - dt.timedelta(seconds=10)), "apiResponses": 40,
           "lastSuccessfulApiAt": iso(now - dt.timedelta(seconds=10)),
           "lastSuccessfulCollectionAt": iso(now - dt.timedelta(seconds=10))}
    if arrived:
        run.update(phase="completed", arrivalConfirmed=True, exitReason="arrival_confirmed")

    journal = Journal(directory / "observations.sqlite3")
    if morning:
        provenance = {"identity": {"state": "matched"},
                      "traffic": {"state": "unavailable", "disposition": "unavailable",
                                  "reasonCodes": ["traffic_not_collected"]},
                      "remainingJourney": {"departureAssumedAt": iso(now + dt.timedelta(minutes=5)),
                                           "validUntil": iso(now + dt.timedelta(minutes=10))}}
        method = "historical_arrival_baseline"
    else:
        provenance = {"gps": {"fixAt": iso(fix)}, "identity": {"state": "matched"},
                      "traffic": {"state": "aged_moving", "disposition": "used", "reasonCodes": [],
                                  "provider": "synthetic", "method": "traffic_aware",
                                  "fetchedAt": iso(traffic_at), "sourceFixAt": iso(fix),
                                  "requestDepartureAt": iso(fix), "durationSeconds": max(minutes, 1) * 60,
                                  "sourceLatitude": 40.0, "sourceLongitude": -105.0}}
        method = "route_traffic_current"
    result = OutlookResult(service_date=day, service_timezone="America/Denver", direction=direction,
        journey_id=journey, target_event="geofence", issued_at=issued, evidence_at=fix,
        outlook_kind="point_forecast", estimate_minutes=(arrival - issued).total_seconds() / 60,
        predicted_arrival_at=arrival, predicted_arrival_low_at=arrival - dt.timedelta(minutes=spread),
        predicted_arrival_high_at=arrival + dt.timedelta(minutes=spread + 1), method=method,
        evidence_status="limited", status_reason="selected", provenance=provenance,
        trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": "demo"})
    journal.record_outlook(result, IssueDecision(True, True, primary_cause="scheduled",
        causes=("scheduled",), opportunity_key="demo"))
    if arrived:
        journal.record_outcome(iso(now - dt.timedelta(minutes=1)), service_date=day, direction=direction,
                               target_event="geofence", journey_id=journey)
    journal.close()
    if not morning and not arrived:
        record_progress(now, case, directory, day, journey, path_index)

    served = {"toSchool-state.json", "morning-state.json"} if morning else {"fromSchool-state.json", "afternoon-state.json"}

    def read_run(path):
        return run if Path(path).name in served else None
    with patch("stoptime.parent.read_run_state", side_effect=read_run):
        produced = snapshot(directory, now=now)
    produced["selectedDirection"] = direction
    return produced


def record_progress(now, case, directory, day, journey, path_index=None):
    """Record observed bus positions through the production anchor-event path."""
    from dataclasses import replace
    from stoptime.anchor_events import AnchorEventStore
    from stoptime.history import HistoryPoint
    from stoptime.parent import iso
    from stoptime.route_matching import match_current_route

    zone = ZoneInfo("America/Denver")
    school, stop = (40.0, -105.0), (40.1, -105.0)
    path = [(40.0 + i * 0.005, -105.0) for i in range(21)]
    target_id = "geo:40.1000,-105.0000"
    session = ((now - dt.timedelta(days=1)).astimezone(zone).date().isoformat(), "demo-route", "fromschool", "demo-run", target_id)
    # (seconds ago, path index). Route fifths: index 10 is bucket 2, index 19 is bucket 4.
    if case == "almost_there":
        track = [(540, 0), (510, 0), (480, 0), (450, 0), (300, 3), (240, 6), (180, 9), (120, 13),
                 (90, 16), (60, 18), (20, 19)]
    elif path_index is not None:
        track = [(180, max(0, path_index - 6)), (100, max(0, path_index - 3)), (20, path_index)]
    else:
        track = [(180, 4), (100, 7), (20, 10)]
    store = AnchorEventStore(directory / "observations.sqlite3", initialize=True)
    try:
        for ago, index in track:
            fix = now - dt.timedelta(seconds=ago)
            sample = {"observedAt": iso(fix), "gpsLastUpdate": iso(fix), "gpsAgeSeconds": 0,
                      "busLatitude": path[index][0], "busLongitude": path[index][1],
                      "originLatitude": school[0], "originLongitude": school[1],
                      "targetLatitude": stop[0], "targetLongitude": stop[1], "_targetIdentity": target_id,
                      "route_label": "demo-route", "run_label": "demo-run", "tripType": "fromSchool",
                      "telemetryState": "fresh", "identityEvidenceState": "matched"}
            begin = fix - dt.timedelta(days=1) - dt.timedelta(seconds=index * 30)
            points = tuple(replace(HistoryPoint(
                session_id=session, observed_at=begin + dt.timedelta(seconds=i * 30),
                fix_at=begin + dt.timedelta(seconds=i * 30), route_code="demo-route", trip_type="fromschool",
                latitude=lat, longitude=lon, remaining_minutes=(20 - i) / 2, traffic_eta_minutes=None,
                trend_eta_minutes=None, origin_latitude=school[0], origin_longitude=school[1],
                target_identity=target_id)) for i, (lat, lon) in enumerate(path))
            match = match_current_route(sample, {session: points}, local_timezone=zone)
            store.record_sample(sample, direction="fromSchool", service_date=day, journey_id=journey,
                                assignment_hash="demo-assignment", current_match=match,
                                now=fix + dt.timedelta(seconds=5))
    finally:
        store.close()


if __name__ == "__main__":
    main(sys.argv)
