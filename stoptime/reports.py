"""Human-readable output for trip lists, envelopes, and doctor reports."""

from __future__ import annotations

import json
from typing import Any, Dict, List

from stoptime.forecasting import OutlookResult
from stoptime.history import HistoryModel
from stoptime.trips import _trip_target_stop


def outlook_envelope(outlook: OutlookResult) -> Dict[str, Any]:
    """Wrap a newly issued one-shot outlook in the canonical read envelope."""
    payload = outlook.to_dict()
    return {
        "scope": {
            "journeyId": payload.get("journeyId"),
            "serviceDate": payload.get("serviceDate"),
            "direction": payload.get("direction"),
            "targetEvent": payload.get("targetEvent"),
        },
        "currentOutlook": payload,
        "lastKnownGoogleEstimate": None,
    }


def list_trips(trips: List[Dict[str, Any]], *, json_output: bool = False) -> None:
    if json_output:
        rows = []
        for trip in trips:
            target = _trip_target_stop(trip)
            vehicle = trip.get("bus") if isinstance(trip.get("bus"), dict) else {}
            rows.append(
                {
                    "route_label": trip.get("route_label"),
                    "run_label": trip.get("run_label"),
                    "tripType": trip.get("direction"),
                    "vehicle": vehicle.get("bus_label"),
                    "targetTime": target.get("scheduled_time"),
                }
            )
        print(json.dumps(rows, separators=(",", ":")))
        return
    if not trips:
        print("No trips returned.")
        return
    print("Available trips:")
    for i, trip in enumerate(trips, 1):
        target = _trip_target_stop(trip)
        vehicle = trip.get("bus") if isinstance(trip.get("bus"), dict) else {}
        print(
            f"  {i}. route={trip.get('route_label') or '-'} "
            f"run={trip.get('run_label') or '-'} type={trip.get('type') or '-'} "
            f"vehicle={vehicle.get('bus_label') or '-'} "
            f"targetTime={target.get('time') or '-'}"
        )


def _clock_text(minutes: float) -> str:
    rounded = int(round(minutes)) % 1440
    return f"{rounded // 60:02d}:{rounded % 60:02d}"


def history_analysis_summary(history: HistoryModel) -> Dict[str, Any]:
    """Build a coordinate-free report of the locally inferred route."""

    learned_stops = history.learning.learned_stops()
    departure_profiles = history.learning.departure_profiles()
    journeys = history.journey_summaries()
    route_timing_profiles = history.route_timing_profiles()
    return {
        "completedRuns": history.completed_runs,
        "trainingPoints": history.training_points,
        "journeys": journeys,
        "routeTimingProfiles": route_timing_profiles,
        "confirmedLearnedStops": sum(
            stop.evidence_state == "confirmed" for stop in learned_stops
        ),
        "provisionalLearnedStops": sum(
            stop.evidence_state == "provisional" for stop in learned_stops
        ),
        "confirmedDepartureAnchors": sum(
            profile.evidence_state == "confirmed" for profile in departure_profiles
        ),
        "provisionalDepartureAnchors": sum(
            profile.evidence_state == "provisional" for profile in departure_profiles
        ),
        "learnedStops": [
            {
                "route_label": stop.route_code,
                "run_label": stop.run_code,
                "tripType": stop.trip_type,
                "positionBeforeTarget": stop.position_before_target,
                "evidenceState": stop.evidence_state,
                "journeys": stop.journey_count,
                "typicalMinutesBeforeTarget": round(
                    stop.median_minutes_before_target, 1
                ),
                "typicalDwellSeconds": round(stop.median_dwell_seconds, 1),
            }
            for stop in learned_stops
        ],
        "departureAnchors": [
            {
                "route_label": profile.route_code,
                "run_label": profile.run_code,
                "tripType": profile.trip_type,
                "evidenceState": profile.evidence_state,
                "journeys": profile.journey_count,
                "typicalDepartureTime": _clock_text(
                    profile.median_departure_minute
                ),
                "departureWindowStart": _clock_text(profile.low_departure_minute),
                "departureWindowEnd": _clock_text(profile.high_departure_minute),
            }
            for profile in departure_profiles
        ],
    }


def print_doctor_report(report: Dict[str, Any]) -> None:
    print(f"Overall: {report['overallState']}")
    household_config = report.get("householdConfig")
    if household_config and household_config["state"] != "ready":
        print(f"Household configuration: {household_config['state']}; {household_config['detail']}")
        return
    config = report["projectConfig"]
    print(
        f"Project configuration: {config['state']}; "
        f"owner-only={'yes' if config['ownerOnly'] else 'no'}"
    )
    data_directory = report["dataDirectory"]
    print(
        f"Private data directory: {data_directory['state']}; "
        f"owner-only={'yes' if data_directory['ownerOnly'] else 'no'}"
    )
    for name in ("morning", "afternoon"):
        collector = report["collectors"][name]
        print(
            f"{name.title()} collector: "
            f"{'loaded' if collector['loaded'] else 'not loaded'}, "
            f"state={collector['state']}, runs={collector['runs']}, "
            f"last-exit={collector['lastExitCode'] if collector['lastExitCode'] is not None else 'none'}"
        )
        run_state = collector["runState"]
        run_details = ""
        if run_state["state"] not in {"not_created", "invalid"}:
            run_details = (
                f", API-responses={run_state['apiResponses']}, "
                f"live-GPS={run_state['liveGpsResponses']}, "
                f"samples={run_state['samplesLogged']}, "
                f"retries={run_state['transientFailures']}, "
                f"traffic={run_state['trafficResponses']}/"
                f"{run_state['trafficRequests']}, "
                f"notifications={run_state['notificationsDelivered']}/"
                f"{run_state['notificationsAttempted']}"
            )
            if run_state.get("exitReason"):
                run_details += f", outcome={run_state['exitReason']}"
        print(f"{name.title()} last run: {run_state['state']}{run_details}")
        print(
            f"{name.title()} most recent scheduled run: "
            f"{collector['scheduleRun']['state']}"
        )
        liveness = collector["liveness"]
        liveness_details = ""
        if "heartbeatAgeSeconds" in liveness:
            liveness_details = (
                f", running-minutes={liveness['runningMinutes']}, "
                f"heartbeat-age-seconds={liveness['heartbeatAgeSeconds']}"
            )
        print(
            f"{name.title()} active-run health: "
            f"{liveness['state']}{liveness_details}"
        )
        history = report["histories"][name]
        print(
            f"{name.title()} history: {history['state']}; "
            f"completed-runs={history['completedRuns']}, "
            f"training-points={history['trainingPoints']}, "
            f"timing-profiles={history['confirmedRouteTimingProfiles']} confirmed/"
            f"{history['provisionalRouteTimingProfiles']} provisional, "
            f"confirmed-stops={history['confirmedLearnedStops']}"
        )
        backtest = history.get("backtest")
        if backtest and backtest.get("status") == "ready":
            print(
                f"{name.title()} backtest: "
                f"availability={backtest['predictionAvailabilityPercent']}%, "
                f"mean-error={backtest['meanAbsoluteErrorMinutes']}m, "
                f"p90-error={backtest['p90AbsoluteErrorMinutes']}m, "
                f"interval-coverage={backtest['predictionIntervalCoveragePercent']}%, "
                f"arrival-notices={'ready' if history['arrivalNoticeQualityReady'] else 'withheld'}"
            )
    traffic = report["traffic"]
    print(f"Scheduled traffic ETA: {traffic['state']}")
    for name, error_log in report["collectorErrorLogs"].items():
        print(f"{name.title()} collector error log: {error_log['state']}")
    if report["issues"]:
        print("Issues: " + ", ".join(report["issues"]))
