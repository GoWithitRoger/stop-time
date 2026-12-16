import household_support  # noqa: F401
import datetime as dt
import io
import json
import tempfile
import unittest
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import stoptime.tracker as tracker
from stoptime.dashboard import _public_outlook, _public_run, make_handler, status, access_token
from stoptime.launch_agents import collector_plist
from stoptime.forecasting import IssueDecision, OutlookResult
from stoptime.journal import Journal
from stoptime.run_state import CollectorRunState, read_run_state


class WorkflowTests(unittest.TestCase):
    def test_zulu_service_window_start_preserves_local_date_and_boundary(self):
        local_timezone = dt.timezone(dt.timedelta(hours=-5))
        start = dt.datetime(2026, 9, 30, 23, 30, tzinfo=local_timezone)
        now = start + dt.timedelta(minutes=15)
        for started_at, expected in (
            ("2026-10-01T04:30:00Z", True),
            ("2026-10-01T04:30:00+00:00", True),
            ("2026-09-30T23:30:00-05:00", True),
            ("2026-10-01T04:29:59Z", False),
            ("2026-10-01T05:00:00Z", False),
        ):
            with self.subTest(started_at=started_at):
                self.assertEqual(
                    tracker.service_window_already_attempted(
                        {"phase": "completed", "exitReason": "arrival_confirmed", "startedAt": started_at},
                        start=start,
                        local_now=now,
                    ),
                    expected,
                )

    def test_failed_or_interrupted_run_can_retry_same_service_window(self):
        now = dt.datetime(2026, 9, 15, 16, 0, tzinfo=ZoneInfo("America/Chicago"))
        start = now.replace(hour=15, minute=15)
        started_at = start.astimezone(dt.timezone.utc).isoformat()
        for phase, exit_reason in (("failed", "fatal_error"), ("timed_out", "interrupted")):
            with self.subTest(exit_reason=exit_reason):
                self.assertFalse(
                    tracker.service_window_already_attempted(
                        {"phase": phase, "exitReason": exit_reason, "startedAt": started_at},
                        start=start,
                        local_now=now,
                    )
                )
        self.assertTrue(
            tracker.service_window_already_attempted(
                {"phase": "completed", "exitReason": "arrival_confirmed", "startedAt": started_at},
                start=start,
                local_now=now,
            )
        )

    def test_holiday_exits_before_credentials_and_archives_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calendar = root / "calendar.json"
            today = dt.datetime.now(ZoneInfo("America/Chicago")).date().isoformat()
            calendar.write_text(json.dumps({"dates": {today: {"status": "no_service"}}}))
            calendar.chmod(0o600)
            state = root / "morning-state.json"
            journal_path = root / "observations.sqlite3"
            output = io.StringIO()
            with patch.object(tracker, "keychain_get_password", side_effect=AssertionError("must not authenticate")), redirect_stdout(output):
                result = tracker.main(["--watch", "--trip", "to_school", "--service-calendar", str(calendar), "--state-file", str(state), "--journal", str(journal_path), "--json"])
            self.assertEqual(result, 0)
            outlook = json.loads(output.getvalue().strip().splitlines()[-1])
            self.assertEqual(outlook["outlookKind"], "no_service")
            self.assertEqual(outlook["method"], "none")
            self.assertEqual(outlook["direction"], "toSchool")
            self.assertIsNone(outlook["journeyId"])
            self.assertIsNone(outlook["confidencePercent"])
            self.assertEqual(outlook["statusReason"], "no_service")
            self.assertEqual(read_run_state(state)["exitReason"], "no_service")
            self.assertEqual(len(list((root / "runs").glob("*.json"))), 1)
            journal = Journal(journal_path)
            try:
                stored = journal.outlook_by_id(outlook["outlookId"], now=dt.datetime.now(dt.timezone.utc), max_age_seconds=315360000.0)
                self.assertEqual(stored["outlookKind"], "no_service")
            finally:
                journal.close()

    def test_finished_runs_survive_next_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = CollectorRunState(root / "state.json")
            state.start()
            state.finish("arrival_confirmed")
            state.start()
            archive = list((root / "runs").glob("*.json"))
            self.assertEqual(read_run_state(archive[0])["exitReason"], "arrival_confirmed")

    def test_phone_api_requires_token_and_exact_origin(self):
        Handler = make_handler(Path("/unused"), "100.64.1.2", 8765, "synthetic")
        request = object.__new__(Handler)
        request.headers = {"Host": "100.64.1.2:8765"}
        self.assertFalse(request.allowed())
        request.headers["Authorization"] = "Bearer synthetic"
        self.assertTrue(request.allowed())
        request.headers["Origin"] = "https://untrusted.invalid"
        self.assertFalse(request.allowed())
        del request.headers["Origin"]
        request.headers["Host"] = "untrusted.invalid:8765"
        self.assertFalse(request.allowed())

    def test_dashboard_empty_state_has_no_fabricated_prediction(self):
        with tempfile.TemporaryDirectory() as directory:
            data = status(Path(directory))
            self.assertEqual(set(data) - {"date", "scores"}, {"toSchool", "fromSchool"})
            self.assertIsNone(data["toSchool"]["latestCurrentOutlook"])
            self.assertEqual(data["toSchool"]["calendar"]["status"], "unknown")
            self.assertEqual(data["scores"]["forecasts"], 0)

    def test_calibration_catch_up_is_read_only_local_and_direction_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal_path = root / "observations.sqlite3"
            journal = Journal(journal_path)
            journal.close()
            store = root / "calibration"
            output = io.StringIO()
            with patch.object(tracker, "keychain_get_password", side_effect=AssertionError("must not read keychain")), \
                 patch.object(tracker, "load_data_source", side_effect=AssertionError("must not construct client")), \
                 patch.object(tracker.subprocess, "run", side_effect=AssertionError("must not invoke launchctl")), \
                 redirect_stdout(output):
                result = tracker.main([
                    "--calibration-catch-up", "--journal", str(journal_path),
                    "--calibration-store", str(store),
                    "--calibration-service-date", "2026-09-21", "--json",
                ])
            self.assertEqual(result, 0)
            receipts = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
            self.assertEqual({item["targetScope"]["direction"] for item in receipts}, {"toSchool", "fromSchool"})
            self.assertTrue(all(item["state"] == "no_data" for item in receipts))
            self.assertTrue((store / "toSchool" / "receipts.jsonl").is_file())
            self.assertTrue((store / "fromSchool" / "receipts.jsonl").is_file())
            self.assertFalse((root / "state.json").exists())

    def test_dashboard_requires_exact_current_journey_for_outlook(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = dt.datetime.now(ZoneInfo("America/Chicago")).replace(microsecond=0)
            journal = Journal(root / "observations.sqlite3")
            try:
                earlier = now - dt.timedelta(seconds=30)
                journal.record_telemetry({
                    "observedAt": earlier.isoformat(), "fixAt": earlier.isoformat(),
                    "serviceDate": now.date().isoformat(), "direction": "fromSchool",
                    "targetEvent": "geofence", "journeyId": "journey-1",
                    "telemetryState": "fresh", "collectionPhase": "tracking",
                    "arrivalConfirmed": False, "busLatitude": 40.1, "busLongitude": -104.1,
                })
                journal.record_telemetry({
                    "observedAt": now.isoformat(), "fixAt": now.isoformat(),
                    "serviceDate": now.date().isoformat(), "direction": "fromSchool",
                    "targetEvent": "geofence", "journeyId": "journey-1",
                    "telemetryState": "fresh", "collectionPhase": "tracking",
                    "arrivalConfirmed": False, "busLatitude": 40.2, "busLongitude": -104.2,
                })
            finally:
                journal.close()
            data = status(root)
            observation = data["fromSchool"]["latestReceivedObservation"]
            self.assertEqual(observation["fixAt"], now.astimezone(dt.timezone.utc).isoformat())
            self.assertNotIn("forecastEligible", observation)
            self.assertNotIn("abstentionReason", observation)
            self.assertIsNone(data["fromSchool"]["latestCurrentOutlook"])
            self.assertIsNone(data["fromSchool"]["latestCurrentCurbOutlook"])
            self.assertIsNone(data["fromSchool"]["latestGpsFix"]["busLatitude"])

    def test_dashboard_keeps_geofence_and_uses_exact_curb_outlook_for_leave_by(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = dt.datetime.now(ZoneInfo("America/Chicago")).replace(microsecond=0)
            service_date = now.date().isoformat()
            run = CollectorRunState(root / "fromSchool-state.json", service_date=service_date, direction="fromSchool", assignment_target_hash="target")
            run.start(journey_id="journey-1")
            journal = Journal(root / "observations.sqlite3")
            try:
                for target, estimate, low, high in (("geofence", 10.0, 8.0, 12.0), ("curb", 13.0, 11.0, 15.0)):
                    issued = now.astimezone(dt.timezone.utc)
                    outlook = OutlookResult(
                        service_date=service_date, service_timezone="America/Chicago", direction="fromSchool",
                        journey_id="journey-1", target_event=target, issued_at=issued, evidence_at=issued,
                        outlook_kind="point_forecast", estimate_minutes=estimate,
                        predicted_arrival_at=issued + dt.timedelta(minutes=estimate),
                        predicted_arrival_low_at=issued + dt.timedelta(minutes=low),
                        predicted_arrival_high_at=issued + dt.timedelta(minutes=high),
                        method="historical_route", evidence_status="current", status_reason="selected",
                        confidence_percent=None, interval_state="provisional", calibration={"state": "not_released", "version": None, "nominalCoveragePercent": None, "cohort": None},
                        candidate_estimates=(), exclusion_reasons=(), provenance={
                            "traffic": {
                                "state": "unavailable", "disposition": "unavailable",
                                "reasonCodes": ["traffic_not_collected"],
                            }
                        },
                        trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": f"sched:journey-1:{target}:1"},
                        source_outlook_id=None, evidence_reused=False, retrospective=False,
                    )
                    decision = IssueDecision(True, True, primary_cause="scheduled", causes=("scheduled",), opportunity_key=f"sched:journey-1:{target}:1")
                    journal.record_outlook(outlook, decision)
            finally:
                journal.close()
            data = status(root)
            state = data["fromSchool"]
            self.assertEqual(state["latestCurrentOutlook"]["targetEvent"], "geofence")
            self.assertEqual(state["latestCurrentGeofenceOutlook"]["targetEvent"], "geofence")
            self.assertEqual(state["latestCurrentCurbOutlook"]["targetEvent"], "curb")
            self.assertEqual(state["latestCurrentCurbOutlook"]["predictedArrivalLowAt"], (now.astimezone(dt.timezone.utc) + dt.timedelta(minutes=11)).isoformat())

    def test_dashboard_curb_retrieval_suppresses_terminal_stale_eta(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = dt.datetime.now(ZoneInfo("America/Chicago")).replace(microsecond=0)
            service_date = now.date().isoformat()
            run = CollectorRunState(root / "fromSchool-state.json", service_date=service_date, direction="fromSchool", assignment_target_hash="target")
            run.start(journey_id="journey-1")
            journal = Journal(root / "observations.sqlite3")
            try:
                issued = now.astimezone(dt.timezone.utc)
                curb = OutlookResult(
                    service_date=service_date, service_timezone="America/Chicago", direction="fromSchool",
                    journey_id="journey-1", target_event="curb", issued_at=issued, evidence_at=issued,
                    outlook_kind="point_forecast", estimate_minutes=13.0,
                    predicted_arrival_at=issued + dt.timedelta(minutes=13),
                    predicted_arrival_low_at=issued + dt.timedelta(minutes=11),
                    predicted_arrival_high_at=issued + dt.timedelta(minutes=15),
                    method="historical_route", evidence_status="current", status_reason="selected",
                    confidence_percent=None, interval_state="provisional", calibration={"state": "not_released", "version": None, "nominalCoveragePercent": None, "cohort": None},
                    candidate_estimates=(), exclusion_reasons=(), provenance={"traffic": {"state": "unavailable", "disposition": "unavailable", "reasonCodes": ["traffic_not_collected"]}},
                    trigger={"primary": "scheduled", "causes": ["scheduled"], "opportunityKey": "sched:journey-1:curb:1"},
                    source_outlook_id=None, evidence_reused=False, retrospective=False,
                )
                journal.record_outlook(curb, IssueDecision(True, True, primary_cause="scheduled", causes=("scheduled",), opportunity_key="sched:journey-1:curb:1"))
                journal.record_event("collection_ended", occurred_at=(issued + dt.timedelta(minutes=1)).isoformat(), journey_id="journey-1", service_date=service_date, direction="fromSchool")
            finally:
                journal.close()
            state = status(root)["fromSchool"]
            self.assertEqual(state["latestCurrentCurbOutlook"]["currentState"], "expired")
            self.assertEqual(state["latestCurrentCurbOutlook"]["statusReason"], "terminal_lifecycle")

    def test_dashboard_uses_only_canonical_outlook_contract(self):
        app = (Path(__file__).parents[1] / "dashboard_assets" / "app.js").read_text(encoding="utf-8")
        self.assertIn("latestCurrentOutlook", app)
        self.assertIn("bounds_only", app)
        self.assertIn("declared schedule", app)
        self.assertNotIn("latestCurrentForecast", app)
        self.assertNotIn("latestForecast", app)

    def test_dashboard_redacts_coordinates_and_private_chain_state(self):
        outlook = _public_outlook({
            "schemaVersion": 3,
            "targetEvent": "geofence",
            "method": "historical_route",
            "confidencePercent": 12,
            "provenance": {
                "traffic": {
                    "requestShape": "leg_route",
                    "coverageState": "partial",
                    "sourceLatitude": 40.1,
                    "sourceLongitude": -104.1,
                    "representedLegs": ["private-stop"],
                },
                "remainingJourney": {
                    "coveredLegs": ["private-stop"],
                    "uncoveredLegs": ["private-target"],
                    "trafficCoverage": "partial",
                },
            },
            "candidateEstimates": [{"name": "history", "disposition": "selected", "provenanceRef": "private"}],
        })
        self.assertEqual(outlook["confidencePercent"], None)
        self.assertNotIn("sourceLatitude", outlook["provenance"]["traffic"])
        self.assertNotIn("representedLegs", outlook["provenance"]["traffic"])
        self.assertEqual(outlook["provenance"]["remainingJourney"]["coveredLegCount"], 1)
        self.assertEqual(outlook["provenance"]["remainingJourney"]["historicalFillLegCount"], 1)
        self.assertNotIn("provenanceRef", outlook["candidateEstimates"][0])

    def test_dashboard_public_run_projects_only_sanitized_telemetry_health(self):
        run = _public_run({
            "phase": "tracking",
            "telemetryHealth": {
                "state": "stale_gps",
                "observedFixAgeSeconds": 1620,
                "freshGpsReceiptAgeSeconds": 1620,
                "lastApiResponseAgeSeconds": 2,
                "busLatitude": 40.1,
                "busLongitude": -104.1,
                "bus_id": "private-vehicle",
                "debugToken": "private-token",
            },
        })
        self.assertEqual(run["telemetryHealth"], {
            "state": "stale_gps",
            "observedFixAgeSeconds": 1620,
            "freshGpsReceiptAgeSeconds": 1620,
            "lastApiResponseAgeSeconds": 2,
        })

    def test_dashboard_computes_telemetry_health_from_run_state_at_read_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = dt.datetime.now(ZoneInfo("America/Chicago")).replace(microsecond=0)
            state = CollectorRunState(
                root / "toSchool-state.json",
                now=lambda: now.astimezone(dt.timezone.utc).isoformat(),
            )
            state.start(
                service_date=now.date().isoformat(), direction="toSchool",
                assignment_target_hash="private-target", resume=False,
            )
            state.record_api_response(
                has_live=False,
                observed_fix_at=(now - dt.timedelta(minutes=27)).isoformat(),
                telemetry_state="stale",
            )
            journal = Journal(root / "observations.sqlite3")
            journal.close()

            run = status(root)["toSchool"]["run"]

        self.assertEqual(run["telemetryHealth"]["state"], "stale_gps")
        self.assertGreaterEqual(run["telemetryHealth"]["observedFixAgeSeconds"], 27 * 60)
        self.assertLess(run["telemetryHealth"]["lastApiResponseAgeSeconds"], 5)

    def test_dashboard_refresh_clears_failed_and_out_of_order_outlooks(self):
        script = r'''
const fs=require('fs'),vm=require('vm');
class El { constructor(){this.textContent='';this.value='';this.hidden=false;this.children=[];this.style={}} replaceChildren(){this.children=[]} append(x){this.children.push(x)} before(){} }
const ids=['date','clock','direction','service','arrival','target','evidence','leave','travel','phone','health','candidates','outcomes','scores','record','event','uncertainty','message'];
const els=Object.fromEntries(ids.map(id=>[id,new El()])); els.direction.value='fromSchool';els.travel.value='6';els.event.value='curb';
const document={getElementById:id=>els[id],createElement:()=>new El()}; let interval, timers=[]; let now=Date.parse('2026-09-11T20:00:00Z');
class FakeDate extends Date { constructor(...args){super(...(args.length?args:[now]))} static now(){return now} }
let outlook=()=>({schemaVersion:3,outlookKind:'point_forecast',currentState:'current',issuedAt:new Date(now).toISOString(),predictedArrivalAt:new Date(now+360000).toISOString(),targetEvent:'geofence',method:'historical_route',evidenceStatus:'current',statusReason:'selected',confidencePercent:null,candidateEstimates:[{name:'bus',estimateMinutes:6,disposition:'selected'}],exclusionReasons:[],provenance:{gps:{ageSeconds:30}}});
let curbOutlook=()=>({...outlook(),targetEvent:'curb',predictedArrivalAt:new Date(now+420000).toISOString(),predictedArrivalLowAt:new Date(now+300000).toISOString(),predictedArrivalHighAt:new Date(now+540000).toISOString()});
const response=()=>({ok:true,json:async()=>({date:'2026-09-11',scores:{byMethod:{}},phone_url:'',toSchool:{calendar:{status:'normal'},run:null,latestCurrentOutlook:null,latestCurrentGeofenceOutlook:null,latestCurrentCurbOutlook:null,latestGpsFix:null,latestReceivedObservation:null,outcomes:[]},fromSchool:{calendar:{status:'unknown'},run:null,latestCurrentOutlook:outlook(),latestCurrentGeofenceOutlook:outlook(),latestCurrentCurbOutlook:curbOutlook(),latestGpsFix:null,latestReceivedObservation:null,outcomes:[]}})});
let fetchImpl=()=>Promise.resolve(response()); const context={document,location:{hash:'',pathname:'/'},sessionStorage:{setItem(){},getItem(){return 'synthetic'}},history:{replaceState(){}},fetch:(...a)=>fetchImpl(...a),AbortController:class{abort(){}},setTimeout:(f)=>{timers.push(f);return timers.length},clearTimeout(){},setInterval:f=>{interval=f},Intl,Date:FakeDate,console}; vm.createContext(context); vm.runInContext(fs.readFileSync('dashboard_assets/app.js','utf8'),context);
const settle=()=>new Promise(r=>setImmediate(r));
(async()=>{
 await settle(); await settle(); if(els.arrival.textContent==='No current arrival outlook'||!els.candidates.children.length||!els.leave.textContent.includes('Provisional leave-by'))throw Error('curb outlook did not render leave-by: '+els.arrival.textContent+' / '+els.leave.textContent+' / '+els.candidates.children.length);
 fetchImpl=()=>Promise.reject(new Error('offline')); await context.refresh(); await settle(); if(els.arrival.textContent!=='No current arrival outlook'||els.candidates.children.length)throw Error('failure did not clear live outlook');
 fetchImpl=()=>Promise.resolve(response()); await context.refresh(); await settle(); interval();
 let firstResolve; fetchImpl=()=>new Promise(r=>{firstResolve=r}); const older=context.refresh(); fetchImpl=()=>Promise.resolve(response()); const newer=context.refresh(); await newer; await settle(); const current=els.arrival.textContent; firstResolve(response()); await older; await settle(); if(els.arrival.textContent!==current)throw Error('older response restored expired estimate');
})().catch(e=>{console.error(e.message);process.exit(1)});
'''
        completed = subprocess.run(["node", "-e", script], check=False, capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_private_link_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(access_token(root), access_token(root))
            self.assertEqual((root / "dashboard-token").stat().st_mode & 0o777, 0o600)

    def test_generated_departure_command_includes_arrival_requirement(self):
        payload = collector_plist(name="morning", project_dir=Path("/synthetic"), data_dir=Path("/synthetic/data"), email="synthetic@example.invalid", student="synthetic", schedule=(6, 20), until_departure=True)
        args = tracker.parse_args(payload["ProgramArguments"][5:])
        self.assertTrue(args.until_departure)
        self.assertTrue(args.until_arrival)

    def test_dashboard_saves_human_outcome_and_retains_correction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # A fixed clock on yesterday's service date is always in the past, so
            # the result cannot depend on the wall clock near local midnight.
            today = (dt.datetime.now(ZoneInfo("America/Chicago")) - dt.timedelta(days=1)).date().isoformat()
            run = CollectorRunState(root / "fromSchool-state.json", service_date=today, direction="fromSchool", assignment_target_hash="target")
            run.start(journey_id="journey-1")
            Handler = make_handler(root, "127.0.0.1", 8779, "synthetic")
            result = []
            start_clock, next_clock = "07:05", "07:06"
            for clock in (start_clock, next_clock):
                request = object.__new__(Handler)
                body = json.dumps({"direction": "fromSchool", "targetEvent": "curb", "serviceDate": today, "actualAt": clock, "uncertaintyMinutes": 1}).encode()
                request.path = "/api/outcome"
                request.headers = {"Host": "127.0.0.1:8779", "X-Stoptime-Local": "1", "Content-Length": str(len(body))}
                request.rfile = io.BytesIO(body)
                request.reply = lambda code, value: result.append((code, value))
                request.do_POST()
            self.assertEqual([r[0] for r in result], [200, 200])
            self.assertTrue(result[0][1]["matched"])
            journal = Journal(root / "observations.sqlite3")
            try:
                outcomes = journal.outcomes("fromSchool")
                self.assertEqual(outcomes[0]["journey_id"], "journey-1")
                self.assertEqual(outcomes[1]["correction_of"], outcomes[0]["id"])
            finally:
                journal.close()

    def test_dashboard_records_unmatched_outcome_when_identity_is_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Handler = make_handler(root, "127.0.0.1", 8779, "synthetic")
            today = (dt.datetime.now(ZoneInfo("America/Chicago")) - dt.timedelta(days=1)).date().isoformat()
            actual_clock = "07:05"
            body = json.dumps({"direction": "fromSchool", "targetEvent": "curb", "serviceDate": today, "actualAt": actual_clock, "uncertaintyMinutes": 1}).encode()
            request = object.__new__(Handler)
            request.path = "/api/outcome"
            request.headers = {"Host": "127.0.0.1:8779", "X-Stoptime-Local": "1", "Content-Length": str(len(body))}
            request.rfile = io.BytesIO(body)
            result = []
            request.reply = lambda code, value: result.append((code, value))
            request.do_POST()
            self.assertEqual(result[0][0], 200)
            self.assertFalse(result[0][1]["matched"])
            journal = Journal(root / "observations.sqlite3")
            try:
                outcome = journal.outcomes("fromSchool")[0]
                self.assertIsNone(outcome["journey_id"])
                self.assertEqual(outcome["unmatched_reason"], "current_journey_unavailable")
            finally:
                journal.close()

    def _post_curb_after_run(self, root, today, gps_journeys):
        journal = Journal(root / "observations.sqlite3")
        try:
            for journey in gps_journeys:
                journal.record_outcome(
                    dt.datetime.combine(dt.date.fromisoformat(today), dt.time(0, 0), tzinfo=ZoneInfo("America/Chicago")).isoformat(), service_date=today, direction="fromSchool",
                    target_event="geofence", source="gps", journey_id=journey,
                    identity_evidence_state="matched", uncertainty_minutes=1,
                )
        finally:
            journal.close()
        Handler = make_handler(root, "127.0.0.1", 8779, "synthetic")
        body = json.dumps({"direction": "fromSchool", "targetEvent": "curb", "serviceDate": today, "actualAt": "00:01", "uncertaintyMinutes": 1}).encode()
        request = object.__new__(Handler)
        request.path = "/api/outcome"
        request.headers = {"Host": "127.0.0.1:8779", "X-Stoptime-Local": "1", "Content-Length": str(len(body))}
        request.rfile = io.BytesIO(body)
        result = []
        request.reply = lambda code, value: result.append((code, value))
        request.do_POST()
        self.assertEqual(result[0][0], 200)
        return result[0][1]

    def test_curb_entry_after_run_links_to_single_matched_gps_journey(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            today = (dt.datetime.now(ZoneInfo("America/Chicago")) - dt.timedelta(days=1)).date()
            journal = Journal(root / "observations.sqlite3")
            try:
                for back in (3, 2):
                    day = (today - dt.timedelta(days=back)).isoformat()
                    for event, source, clock in (("geofence", "gps", "07:00"), ("curb", "user", "07:05")):
                        journal.record_outcome(
                            f"{day}T{clock}:00-05:00", service_date=day, direction="fromSchool",
                            target_event=event, source=source, journey_id=f"journey-{back}",
                            identity_evidence_state="matched", uncertainty_minutes=1,
                        )
            finally:
                journal.close()
            reply = self._post_curb_after_run(root, today.isoformat(), ["journey-today"])
            self.assertTrue(reply["matched"])
            journal = Journal(root / "observations.sqlite3")
            try:
                curb = [o for o in journal.outcomes("fromSchool") if o["source"] == "user" and o["service_date"] == today.isoformat()]
                self.assertEqual(curb[0]["journey_id"], "journey-today")
                adjustment = journal.curb_adjustment("fromSchool", (today + dt.timedelta(days=1)).isoformat())
                self.assertEqual(adjustment["days"], 3)
            finally:
                journal.close()

    def test_curb_entry_after_run_stays_unlinked_when_day_is_ambiguous_or_empty(self):
        for journeys in (["journey-a", "journey-b"], []):
            with self.subTest(journeys=journeys), tempfile.TemporaryDirectory() as directory:
                today = (dt.datetime.now(ZoneInfo("America/Chicago")) - dt.timedelta(days=1)).date().isoformat()
                reply = self._post_curb_after_run(Path(directory), today, journeys)
                self.assertFalse(reply["matched"])
                self.assertEqual(reply["unmatchedReason"], "current_journey_unavailable")

    def test_curb_entry_after_run_stays_unlinked_when_latest_observation_is_mismatched(self):
        mismatched = {"journey_id": "journey-other", "identity_evidence_state": "mismatch", "telemetry_state": "current"}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Journal, "latest_received_observation", return_value=mismatched):
            today = (dt.datetime.now(ZoneInfo("America/Chicago")) - dt.timedelta(days=1)).date().isoformat()
            reply = self._post_curb_after_run(Path(directory), today, ["journey-today"])
            self.assertFalse(reply["matched"])


if __name__ == "__main__":
    unittest.main()
