"""Local bus decision desk. No remote assets, data-source calls, or public binding."""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import math
import os
import secrets
import plistlib
import subprocess
import sys
import tempfile
import threading
import time
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from stoptime.household import household
from stoptime.household import zone
from stoptime.school_calendar import calendar_decision_from_file
from stoptime.journal import Journal
from stoptime.run_state import read_run_state
from stoptime.telemetry import collector_telemetry_health

CANONICAL_DIRECTIONS = ("toSchool", "fromSchool")
CALENDAR_DIRECTIONS = {"toSchool": "morning", "fromSchool": "afternoon"}
TARGET_EVENT = "geofence"
ACTIVE_PHASES = {"starting", "tracking"}


def access_token(data_dir: Path) -> str:
    path = data_dir / "dashboard-token"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "r") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
                raise OSError("unsafe dashboard token file")
            token = handle.read(128).strip()
            if len(token) < 32:
                raise ValueError("invalid dashboard token")
            return token
    token = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w") as handle:
        handle.write(token + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return token

PROJECT_DIR = Path(__file__).resolve().parent.parent
ASSET_DIR = PROJECT_DIR / "dashboard_assets"
PAGE = (ASSET_DIR / "index.html").read_text(encoding="utf-8")


def _run_state(data_dir: Path, direction: str):
    """Read the exact active run identity used to select a current outlook."""
    # State filenames predate the canonical direction vocabulary.  Reading the
    # old filename is a narrow storage-boundary concern; its contents still
    # have to validate as a current canonical run state.
    names = (f"{direction}-state.json", f"{CALENDAR_DIRECTIONS[direction]}-state.json")
    for name in names:
        state = read_run_state(data_dir / name)
        if state is not None:
            return state
    return None


def _service_day_identity(journal: Journal, direction: str, service_date: str):
    """Link a late observation entry to the day's journey when matched GPS outcomes name exactly one.

    Only for outcome entry after the run ends; display keeps ``_current_identity``.
    An explicitly untrusted latest observation still blocks linking.
    """
    latest = journal.latest_received_observation(direction, service_date=service_date)
    if latest and (
        str(latest.get("identity_evidence_state") or "").casefold() in {"invalid", "mismatch", "mismatched", "quarantined"}
        or str(latest.get("telemetry_state") or "").casefold() in {"invalid", "quarantined"}
    ):
        return None
    effective, _ = journal._effective_outcomes()
    journeys = {
        o["journey_id"] for o in effective
        if o.get("source") == "gps"
        and o.get("identity_evidence_state") == "matched"
        and o.get("journey_id")
        and o.get("direction") == direction
        and o.get("service_date") == service_date
    }
    return {"journeyId": journeys.pop(), "run": None} if len(journeys) == 1 else None


def _current_identity(journal: Journal, data_dir: Path, direction: str, service_date: str):
    """Return an unambiguous authorized journey identity, or ``None``.

    A validated active run is authoritative.  If no run state is available,
    the newest received observation is an acceptable authority only when it
    carries a nonempty canonical journey and trusted/current telemetry.
    """
    run = _run_state(data_dir, direction)
    if (
        run
        and run.get("phase") in ACTIVE_PHASES
        and not run.get("arrivalConfirmed")
        and run.get("serviceDate") == service_date
        and run.get("direction") == direction
        and run.get("journeyId")
        and run.get("assignmentTargetHash")
    ):
        return {"journeyId": run["journeyId"], "run": run}
    observation = journal.latest_received_observation(direction, service_date=service_date)
    if not observation:
        return None
    journey = observation.get("journey_id")
    state = str(observation.get("telemetry_state") or "").casefold()
    identity = str(observation.get("identity_evidence_state") or "").casefold()
    if (
        not journey
        or observation.get("direction") != direction
        or state not in {"", "fresh", "current"}
        or identity in {"invalid", "mismatch", "mismatched", "missing", "quarantined"}
        or observation.get("arrival_confirmed")
    ):
        return None
    return {"journeyId": journey, "run": None}


def _public_telemetry(item):
    if not item:
        return None
    provenance = item.get("provenance") or {}

    def redact(value):
        if isinstance(value, dict):
            return {
                key: (None if key in {"sourceLatitude", "sourceLongitude"} else redact(child))
                for key, child in value.items()
            }
        if isinstance(value, list):
            return [redact(child) for child in value]
        return value

    route_state = (provenance.get("route") or {}).get("state") if isinstance(provenance, dict) else None
    lifecycle = provenance.get("lifecycle") or {} if isinstance(provenance, dict) else {}
    route = provenance.get("route") or {} if isinstance(provenance, dict) else {}
    provenance = _public_provenance(provenance)
    return {
        "schemaVersion": int(item.get("schema_version") or 3),
        "recordKind": "telemetry",
        "serviceDate": item.get("service_date"),
        "serviceTimezone": (provenance or {}).get("serviceTimezone", zone().key),
        "direction": item.get("direction"),
        "journeyId": item.get("journey_id"),
        "targetEvent": item.get("target_event") or TARGET_EVENT,
        "observedAt": item.get("issued_at"),
        "receivedAt": item.get("issued_at"),
        "fixAt": item.get("fix_at"),
        "telemetryState": item.get("telemetry_state"),
        "collectionPhase": item.get("collection_phase"),
        "geofenceDepartureObserved": bool(item.get("geofence_departure_observed")),
        "arrivalConfirmed": bool(item.get("arrival_confirmed")),
        "predictionState": item.get("prediction_state"),
        "predictionBlockedReason": item.get("prediction_blocked_reason"),
        "identityEvidenceState": item.get("identity_evidence_state"),
        # Vehicle locations are owner-only evidence and never cross this API.
        "busLatitude": None,
        "busLongitude": None,
        "provenance": provenance,
        "routeEvidenceState": route_state,
        "quarantined": bool(lifecycle.get("quarantined")),
        "assignmentChanged": bool(lifecycle.get("assignmentChanged")),
        "targetChanged": bool(lifecycle.get("targetChanged")),
        "invalidTelemetry": bool(lifecycle.get("invalidTelemetry")),
        "incompatibleRoute": bool(route.get("incompatible")),
    }


_OUTLOOK_FIELDS = (
    "schemaVersion", "outlookId", "recordKind", "outlookKind", "serviceDate",
    "serviceTimezone", "direction", "journeyId", "targetEvent", "issuedAt",
    "evidenceAt", "currentState", "estimateMinutes", "predictedArrivalAt",
    "predictedArrivalLowAt", "predictedArrivalHighAt", "method", "evidenceStatus",
    "statusReason", "confidencePercent", "intervalState", "calibration",
    "candidateEstimates", "exclusionReasons", "provenance", "trigger",
    "sourceOutlookId", "evidenceReused", "retrospective",
)


def _public_provenance(value):
    """Keep canonical evidence labels while dropping coordinates and chain state.

    Journal rows are intentionally richer than the dashboard contract.  In
    particular, stop keys, represented leg ids, cache buckets, and projected
    origins are private route state; the page only needs aggregate coverage and
    the canonical evidence clocks/dispositions.
    """
    if not isinstance(value, dict):
        return {"coordinatesRedacted": True}
    result = {"coordinatesRedacted": True}
    for section, allowed in {
        "gps": ("state", "observedAt", "fixAt", "ageSeconds"),
        "history": ("routeVariantState", "comparableJourneys", "residualJourneys", "cutoffDate"),
        "route": ("state", "incompatible"),
        "baseline": ("applicability", "vehicleEvidenceUsed"),
        "target": ("event", "configuredEvent", "correctionKind", "correctionVersion", "supportJourneys", "appliedOnce"),
        "calibration": ("state", "version", "nominalCoveragePercent", "cohort"),
    }.items():
        source = value.get(section)
        if isinstance(source, dict):
            result[section] = {key: source.get(key) for key in allowed if key in source}
    traffic = value.get("traffic")
    if isinstance(traffic, dict):
        allowed = (
            "state", "provider", "method", "fetchedAt", "sourceFixAt",
            "requestDepartureAt", "durationSeconds", "requestShape", "sourceKind",
            "coverageState", "disposition", "reasonCodes", "attempts", "maxRequests",
            "remainingRequests", "lastAttemptAt", "nextAllowedAt", "consecutiveFailures",
            "coverageGapExpected",
        )
        result["traffic"] = {key: traffic.get(key) for key in allowed if key in traffic}
    remaining = value.get("remainingJourney")
    if isinstance(remaining, dict):
        # Preserve aggregate chain coverage, never stop/leg identities or
        # private projected-origin state.
        result["remainingJourney"] = {
            key: remaining.get(key)
            for key in (
                "compositionVersion", "sampleJourneys", "conditionalDwellJourneys",
                "legJourneys", "trafficCoverage", "correlation", "uncertaintyState",
            ) if key in remaining
        }
        for source_key, public_key in (("coveredLegs", "coveredLegCount"), ("uncoveredLegs", "historicalFillLegCount"), ("unsupportedComponents", "unsupportedComponentCount")):
            source = remaining.get(source_key)
            if isinstance(source, (list, tuple, set)):
                result["remainingJourney"][public_key] = len(source)
    for key in ("evidenceStatus",):
        if key in value:
            result[key] = value[key]
    return result


def _public_outlook(item):
    """Project a journal ``current_eta_result`` item without private state."""
    if not isinstance(item, dict):
        return None
    result = {key: item.get(key) for key in _OUTLOOK_FIELDS if key in item}
    result["provenance"] = _public_provenance(item.get("provenance"))
    candidates = []
    for candidate in item.get("candidateEstimates") or ():
        if not isinstance(candidate, dict):
            continue
        candidates.append({
            key: candidate.get(key)
            for key in ("name", "disposition", "kind", "estimateMinutes", "arrivalAt", "lowAt", "highAt", "reasonCodes")
            if key in candidate
        })
    result["candidateEstimates"] = candidates
    result["exclusionReasons"] = [str(reason) for reason in item.get("exclusionReasons") or () if str(reason)]
    result["confidencePercent"] = None
    return result


def _public_run(value):
    """Expose lifecycle health while excluding route/traffic chain caches."""
    if not isinstance(value, dict):
        return value
    allowed = {
        "version", "serviceDate", "direction", "assignmentTargetHash", "journeyId",
        "phase", "startedAt", "updatedAt", "lastSuccessfulApiAt", "lastLiveGpsAt",
        "apiResponses", "noLiveResponses", "liveGpsResponses", "samplesLogged",
        "transientFailures", "notificationsAttempted", "notificationsDelivered",
        "trafficRequests", "trafficResponses", "trafficConsecutiveFailures",
        "trafficNextAllowedAt", "arrivalConfirmed", "exitReason", "predictionState",
        "outlookStatusReason", "identityAnomalies", "predictionBlockedCount", "requestBudget",
    }
    result = {key: value.get(key) for key in allowed if key in value}
    health = value.get("telemetryHealth")
    if isinstance(health, dict):
        public_health = {}
        if health.get("state") in {
            "awaiting_first_response", "fresh", "stale_gps", "no_current_fix", "not_active",
        }:
            public_health["state"] = health["state"]
        for key in (
            "observedFixAgeSeconds", "freshGpsReceiptAgeSeconds", "lastApiResponseAgeSeconds",
        ):
            age = health.get(key)
            if isinstance(age, (int, float)) and not isinstance(age, bool) and math.isfinite(age):
                public_health[key] = max(0, age)
        result["telemetryHealth"] = public_health
    if isinstance(value.get("requestBudget"), dict):
        result["requestBudget"] = {
            key: value["requestBudget"].get(key)
            for key in ("attempts", "maxAttempts", "consecutiveFailures", "lastAttemptAt", "nextAllowedAt")
            if key in value["requestBudget"]
        }
    return result


def _public_outcome(item):
    """Serialize journal outcome storage columns into the outward camel-case view."""
    return {
        "id": item.get("id"),
        "observedAt": item.get("observed_at"),
        "serviceDate": item.get("service_date"),
        "direction": item.get("direction"),
        "targetEvent": item.get("target_event"),
        "actualAt": item.get("actual_at"),
        "actualLowAt": item.get("actual_low_at"),
        "actualHighAt": item.get("actual_high_at"),
        "source": item.get("source"),
        "uncertaintyMinutes": item.get("uncertainty_minutes"),
        "correctionOf": item.get("correction_of"),
        "journeyId": item.get("journey_id"),
        "predictionState": item.get("prediction_state"),
        "predictionBlockedReason": item.get("prediction_blocked_reason"),
        "identityEvidenceState": item.get("identity_evidence_state"),
        "unmatchedReason": item.get("unmatched_reason"),
    }


def status(data_dir: Path) -> dict:
    journal = Journal(data_dir / "observations.sqlite3")
    try:
        now = dt.datetime.now(zone())
        result = {"date": now.date().isoformat(), "scores": journal.score()}
        service_date = now.date().isoformat()
        for direction in CANONICAL_DIRECTIONS:
            calendar = {"status": "unknown"}
            path = data_dir / "service-calendar.json"
            if path.exists():
                calendar = calendar_decision_from_file(path, now, CALENDAR_DIRECTIONS[direction])
            identity = _current_identity(journal, data_dir, direction, service_date)
            journey_id = identity["journeyId"] if identity else None
            latest_gps = journal.latest_gps_fix(
                direction, service_date=service_date, journey_id=journey_id, target_event=TARGET_EVENT
            ) if journey_id else None
            latest_received = journal.latest_received_observation(
                direction, service_date=service_date, journey_id=journey_id, target_event=TARGET_EVENT
            ) if journey_id else None
            geofence_envelope = journal.current_eta_result(
                journey_id=journey_id,
                service_date=service_date,
                direction=direction,
                target_event=TARGET_EVENT,
                now=now,
            ) if journey_id else None
            geofence_outlook = (geofence_envelope or {}).get("currentOutlook") if geofence_envelope else None
            last_known_google = (geofence_envelope or {}).get("lastKnownGoogleEstimate") if geofence_envelope else None
            curb_envelope = journal.current_eta_result(
                journey_id=journey_id,
                service_date=service_date,
                direction=direction,
                target_event="curb",
                now=now,
            ) if journey_id else None
            curb_outlook = (curb_envelope or {}).get("currentOutlook") if curb_envelope else None
            curb_last_known_google = (curb_envelope or {}).get("lastKnownGoogleEstimate") if curb_envelope else None
            raw_run = identity["run"] if identity else _run_state(data_dir, direction)
            run_with_health = None
            if raw_run is not None:
                run_with_health = dict(raw_run)
                run_with_health["telemetryHealth"] = collector_telemetry_health(
                    raw_run, now.astimezone(dt.timezone.utc)
                )
            result[direction] = {
                "latestGpsFix": _public_telemetry(latest_gps),
                "latestReceivedObservation": _public_telemetry(latest_received),
                # Each value is the same canonical current_eta_result shape.
                # Geofence and curb are separate target events; the browser
                # never substitutes one for the other by method name.
                "latestCurrentOutlook": _public_outlook(geofence_outlook),
                "latestCurrentGeofenceOutlook": _public_outlook(geofence_outlook),
                "lastKnownGoogleEstimate": last_known_google,
                "latestCurrentCurbOutlook": _public_outlook(curb_outlook),
                "lastKnownCurbGoogleEstimate": curb_last_known_google,
                "outcomes": [_public_outcome(item) for item in journal.outcomes(direction)],
                "calendar": calendar,
                "run": _public_run(run_with_health),
                "identityAnomalies": journal.identity_anomaly_summary(),
            }
        return result
    finally:
        journal.close()


def make_handler(data_dir: Path, host: str, port: int, token: str, phone_url: str = ""):
    local = ipaddress.ip_address(host).is_loopback
    authority = f"{host}:{port}"
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, body, content_type="application/json"):
            raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(raw)

        def allowed(self):
            if self.headers.get("Host") != authority:
                return False
            origin = self.headers.get("Origin")
            if origin and origin != f"http://{authority}":
                return False
            if not local and not secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                return False
            return True

        def do_GET(self):
            static_paths = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/styles.css": ("styles.css", "text/css; charset=utf-8"),
                "/app.js": ("app.js", "application/javascript; charset=utf-8"),
            }
            if self.path in static_paths and self.headers.get("Host") == authority:
                filename, content_type = static_paths[self.path]
                try:
                    return self.reply(200, (ASSET_DIR / filename).read_text(encoding="utf-8"), content_type)
                except OSError:
                    return self.reply(503, {"error": "Dashboard assets unavailable"})
            if self.path != "/api/status" or not self.allowed():
                return self.reply(403, {"error": "Access denied"})
            try:
                data = status(data_dir)
                data["timezone"] = zone().key
                if local and phone_url:
                    data["phone_url"] = phone_url
                self.reply(200, data)
            except (ValueError, OSError):
                self.reply(503, {"error": "Local records unavailable"})

        def do_POST(self):
            if self.path != "/api/outcome" or not self.allowed() or self.headers.get("X-Stoptime-Local") != "1":
                return self.reply(403, {"error": "Access denied"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError("Invalid request size")
                data = json.loads(self.rfile.read(size))
                if data.get("direction") not in CANONICAL_DIRECTIONS or data.get("targetEvent") not in {"curb", "handoff"}:
                    raise ValueError("Invalid event or direction")
                day = dt.date.fromisoformat(data["serviceDate"])
                if day > dt.datetime.now(zone()).date():
                    raise ValueError("An observed event cannot be in the future")
                actual = dt.datetime.combine(day, dt.time.fromisoformat(data["actualAt"]), tzinfo=zone())
                if actual > dt.datetime.now(zone()):
                    raise ValueError("An observed event cannot be in the future")
                journal = Journal(data_dir / "observations.sqlite3")
                try:
                    identity = (_current_identity(journal, data_dir, data["direction"], day.isoformat())
                                or _service_day_identity(journal, data["direction"], day.isoformat()))
                    journey_id = identity["journeyId"] if identity else None
                    prior = [
                        o for o in journal.outcomes(data["direction"])
                        if o.get("service_date") == day.isoformat()
                        and o.get("target_event") == data["targetEvent"]
                        and o.get("journey_id") == journey_id
                    ] if journey_id else []
                    identifier = journal.record_outcome(
                        data["actualAt"], service_date=day.isoformat(), direction=data["direction"],
                        target_event=data["targetEvent"], uncertainty_minutes=data.get("uncertaintyMinutes", 1),
                        correction_of=prior[-1]["id"] if prior else None,
                        journey_id=journey_id,
                        unmatched_reason=None if journey_id else "current_journey_unavailable",
                    )
                finally:
                    journal.close()
                self.reply(200, {"saved": True, "id": identifier, "matched": bool(journey_id), "unmatchedReason": None if journey_id else "current_journey_unavailable"})
            except (ValueError, KeyError, TypeError):
                self.reply(400, {"error": "Use a valid date, local time, canonical direction, event, and uncertainty from 0 to 120 minutes."})
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".local/share/stop-time")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback or a specific Tailscale IPv4 address; never a public/wildcard interface")
    parser.add_argument("--port", type=int, default=8779)
    parser.add_argument("--install", action="store_true", help="Install this private dashboard as a login LaunchAgent")
    parser.add_argument("--phone-host", help="Additionally serve on this Mac's Tailscale IPv4 address")
    args = parser.parse_args()
    address = ipaddress.ip_address(args.host)
    if not address.is_loopback and address not in ipaddress.ip_network("100.64.0.0/10"):
        parser.error("Bind to loopback or a specific Tailscale address")
    if args.phone_host and ipaddress.ip_address(args.phone_host) not in ipaddress.ip_network("100.64.0.0/10"):
        parser.error("phone host must be a Tailscale IPv4 address")
    args.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.data_dir.is_symlink() or args.data_dir.stat().st_mode & 0o077:
        parser.error("data directory must be owner-only")
    if args.install:
        label = household().agent_label("dashboard")
        destination = Path.home() / "Library/LaunchAgents" / (label + ".plist")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink():
            parser.error("unsafe launch-agent path")
        payload = {"Label": label, "ProgramArguments": [sys.executable, "-m", "stoptime.dashboard", "--data-dir", str(args.data_dir), "--host", args.host, "--port", str(args.port)], "RunAtLoad": True, "KeepAlive": True, "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null", "WorkingDirectory": str(PROJECT_DIR)}
        error_path = args.data_dir / "dashboard-errors.log"
        error_fd = os.open(error_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.fchmod(error_fd, 0o600)
        os.close(error_fd)
        payload["StandardErrorPath"] = str(error_path)
        if args.phone_host:
            payload["ProgramArguments"] += ["--phone-host", args.phone_host]
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(plistlib.dumps(payload))
            temporary = handle.name
        os.replace(temporary, destination)
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True, check=False)
        subprocess.run(["launchctl", "bootstrap", domain, str(destination)], check=True)
        print("Installed the private arrival dashboard.")
        return
    token = access_token(args.data_dir)
    phone_url = f"http://{args.phone_host}:{args.port}/#{token}" if args.phone_host else ""
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.data_dir, args.host, args.port, token, phone_url))
    if args.phone_host:
        def serve_phone():
            while True:
                try:
                    phone_server = ThreadingHTTPServer((args.phone_host, args.port), make_handler(args.data_dir, args.phone_host, args.port, token))
                    phone_server.serve_forever()
                except OSError:
                    time.sleep(30)
        threading.Thread(target=serve_phone, daemon=True).start()
    link = phone_url or (f"http://{args.host}:{args.port}/" + ("#" + token if not address.is_loopback else ""))
    link_path = args.data_dir / "dashboard-link.txt"
    fd = os.open(link_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(link + "\n")
    print(f"Arrival desk running on {args.host}:{args.port}; private link saved locally.", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
