"""An assignment change must start a wholly fresh journey state."""

import household_support  # noqa: F401
import dataclasses
import unittest

from stoptime.availability import ServiceFailureMonitor
from stoptime.cli import parse_args
from stoptime.history import HistoryModel
from stoptime.trips import trip_assignment_fingerprint
from stoptime.watch_state import JourneyState, WatchContext, new_journey_state


def _trip(vehicle: str, trip_type: str, stop_key: str) -> dict:
    return {
        "route_label": "SYNTHETIC-ROUTE",
        "run_label": "SYNTHETIC-RUN",
        "direction": trip_type,
        "bus": {"bus_id": vehicle},
        stop_key: {"latitude": 40.82, "longitude": -104.82, "time": "07:30"},
    }


class JourneyStateResetTests(unittest.TestCase):
    def test_reset_replaces_every_per_journey_field(self) -> None:
        args = parse_args(["--watch", "--trip", "from_school"])
        ctx = WatchContext(
            tk=None, args=args, run_state=None, client=None, student={}, email="",
            history_model=HistoryModel([], 0), api_failure_monitor=ServiceFailureMonitor(),
            watch_started_at=0.0, normal_service_day=True,
        )
        state = new_journey_state(ctx, _trip("old", "from_school", "family_stop"), "fromSchool", "journey-old")
        stale = object()
        for field in dataclasses.fields(JourneyState):
            setattr(state, field.name, stale)

        replacement = _trip("new", "to_school", "family_stop")
        state.reset_for_assignment(ctx, replacement, "toSchool", "journey-new")

        leftovers = [f.name for f in dataclasses.fields(JourneyState) if getattr(state, f.name) is stale]
        self.assertEqual(leftovers, [])
        self.assertEqual(state.journey_id, "journey-new")
        self.assertEqual(state.forecast_direction, "toSchool")
        self.assertEqual(state.assignment_fingerprint, trip_assignment_fingerprint(replacement))
        self.assertTrue(state.route_traffic_controller.forecast_departure)
        self.assertIsNot(state.forecast_policy, state.curb_policy)
        self.assertFalse(state.arrival_was_confirmed)
        self.assertIsNone(state.post_arrival_deadline)
        self.assertIsNone(state.school_arrived_at)
        self.assertEqual(state.transition_outcome_state, {"geofenceRecorded": False, "departureRecorded": False})
        self.assertFalse(state.collection_started or state.collection_ended)


if __name__ == "__main__":
    unittest.main()
