"""Synthetic road-center to first 0.2-mile geofence-entry mapping tests."""

import household_support  # noqa: F401
import copy
import datetime as dt
import math
import unittest
from dataclasses import replace

from stoptime.route_traffic import (
    GEOFENCE_RADIUS_METERS,
    RouteLegEvidence,
    RouteTrafficEvidence,
    RouteWaypoint,
    compute_route_traffic,
    derive_geofence_mapping,
)


def polyline(points):
    result = []
    previous = (0, 0)
    for latitude, longitude in points:
        current = (round(latitude * 100000), round(longitude * 100000))
        for difference in (current[0] - previous[0], current[1] - previous[1]):
            value = difference << 1 if difference >= 0 else ~(difference << 1)
            while value >= 0x20:
                result.append(chr((0x20 | (value & 0x1f)) + 63))
                value >>= 5
            result.append(chr(value + 63))
        previous = current
    return "".join(result)


class GeofenceTrafficMappingTests(unittest.TestCase):
    def evidence(self, paths, *, distances=None, durations=None, target=(0, 0)):
        now = dt.datetime(2026, 9, 30, 7, tzinfo=dt.timezone.utc)
        count = len(paths)
        ids = tuple("waypoint-{}".format(index) for index in range(count + 1))
        distances = distances or [1000] * count
        durations = durations or [300] * count
        coords = [(0, -.01)] * count + [target]
        legs = tuple(RouteLegEvidence(
            "{}->{}".format(ids[index], ids[index + 1]), ids[index], ids[index + 1],
            durations[index], distances[index],
            polyline(path) if isinstance(path, (list, tuple)) else path,
        ) for index, path in enumerate(paths))
        return RouteTrafficEvidence(
            "journey", "target-scope", "route", "fixed_stop", None,
            now, now + dt.timedelta(seconds=1), now + dt.timedelta(minutes=5),
            now + dt.timedelta(minutes=5), True, ids, tuple(coords), legs,
            sum(durations), sum(distances),
        )

    def expected_points(self, evidence):
        return tuple(RouteWaypoint(waypoint_id, latitude, longitude)
                     for waypoint_id, (latitude, longitude)
                     in zip(evidence.waypoint_ids, evidence.waypoint_coordinates))

    def test_straight_entry_preserves_provider_evidence_and_clocks(self):
        evidence = self.evidence([[(0, -.01), (0, 0)]], distances=[1112], durations=[240])
        mapping = evidence.geofence_mapping
        degree_distance = 6371008.8 * math.radians(.01)
        expected = 1 - GEOFENCE_RADIUS_METERS / degree_distance
        self.assertEqual(mapping.leg_index, 0)
        self.assertEqual(mapping.method, "polyline_circle_intersection")
        self.assertAlmostEqual(mapping.leg_distance_fraction, expected, places=7)
        self.assertAlmostEqual(mapping.suffix_driving_seconds(evidence.legs), 240 * (1 - expected), places=5)
        self.assertEqual(mapping.suffix_dwell_waypoint_ids(evidence.waypoint_ids), ())
        self.assertEqual(evidence.duration_seconds, 240)
        self.assertEqual(evidence.distance_meters, 1112)
        self.assertEqual(evidence.legs[0].duration_seconds, 240)
        self.assertEqual(evidence.legs[0].distance_meters, 1112)
        self.assertEqual(evidence.fetched_at - evidence.requested_at, dt.timedelta(seconds=1))
        self.assertEqual(evidence.provider_departure_at, evidence.departure_hypothesis_at)

    def test_first_entry_in_earlier_leg_wins_even_after_exit_and_later_entry(self):
        evidence = self.evidence([
            [(0, -.01), (0, 0), (0, .01)],
            [(0, .01), (0, 0)],
        ], durations=[400, 200])
        mapping = evidence.geofence_mapping
        expected = (1 - GEOFENCE_RADIUS_METERS / (6371008.8 * math.radians(.01))) / 2
        self.assertEqual(mapping.leg_index, 0)
        self.assertAlmostEqual(mapping.leg_distance_fraction, expected, places=7)
        self.assertAlmostEqual(mapping.suffix_driving_seconds(evidence.legs), 400 * (1 - expected) + 200, places=5)
        self.assertEqual(mapping.suffix_dwell_waypoint_ids(evidence.waypoint_ids), ("waypoint-1",))

    def test_segment_crossing_with_both_vertices_outside_is_detected(self):
        evidence = self.evidence([[(0, -.01), (0, .01)]])
        mapping = evidence.geofence_mapping
        expected = .5 - GEOFENCE_RADIUS_METERS / (2 * 6371008.8 * math.radians(.01))
        self.assertAlmostEqual(mapping.leg_distance_fraction, expected, places=7)

    def test_fraction_accumulates_all_segments_of_the_containing_leg(self):
        evidence = self.evidence([[(0, -.02), (0, -.01), (0, -.004), (0, 0)]])
        expected = 1 - GEOFENCE_RADIUS_METERS / (6371008.8 * math.radians(.02))
        self.assertAlmostEqual(evidence.geofence_mapping.leg_distance_fraction, expected, places=7)

    def test_starts_inside_is_entry_at_zero_and_removes_all_downstream_dwells(self):
        evidence = self.evidence([
            [(0, -.001), (0, -.01)],
            [(0, -.01), (0, 0)],
        ])
        mapping = evidence.geofence_mapping
        self.assertEqual(mapping.leg_index, 0)
        self.assertEqual(mapping.leg_distance_fraction, 0)
        self.assertEqual(mapping.suffix_driving_seconds(evidence.legs), evidence.duration_seconds)
        self.assertEqual(mapping.suffix_dwell_waypoint_ids(evidence.waypoint_ids), ("waypoint-1",))

    def test_missing_or_unusable_earlier_geometry_cannot_claim_later_first_entry(self):
        for missing in (None, "?", "bad", "\x00\x00", [(0, -.01)]):
            with self.subTest(missing=missing):
                evidence = self.evidence([missing, [(0, -.01), (0, 0)]])
                self.assertIsNone(evidence.geofence_mapping)
                self.assertIsNone(derive_geofence_mapping(evidence))
                self.assertGreater(evidence.duration_seconds, 0)
        # Missing later geometry cannot undo a first entry already established.
        early = self.evidence([[(0, -.01), (0, 0)], None])
        self.assertEqual(early.geofence_mapping.leg_index, 0)

    def test_usable_geometry_with_no_intersection_does_not_invent_entry(self):
        evidence = self.evidence([[(.01, -.01), (.01, .01)]])
        self.assertIsNone(evidence.geofence_mapping)

    def test_distance_radius_approximation_is_explicit_opt_in_and_can_span_legs(self):
        evidence = self.evidence([None, None], distances=[1000, 100], durations=[300, 60])
        self.assertIsNone(evidence.geofence_mapping)
        mapping = derive_geofence_mapping(evidence, allow_distance_approximation=True)
        self.assertEqual(mapping.method, "ordered_distance_radius_approximation")
        self.assertEqual(mapping.leg_index, 0)
        self.assertAlmostEqual(mapping.leg_distance_fraction, (1100 - GEOFENCE_RADIUS_METERS) / 1000)
        self.assertAlmostEqual(mapping.suffix_driving_seconds(evidence.legs), 300 * GEOFENCE_RADIUS_METERS / 1000 + 30)
        self.assertIsNone(evidence.geofence_mapping)
        self.assertEqual(mapping.suffix_dwell_waypoint_ids(evidence.waypoint_ids), ("waypoint-1",))
        # A short route does not claim a circle intersection, even at fraction zero.
        short = self.evidence([None], distances=[100])
        approximate = derive_geofence_mapping(short, allow_distance_approximation=True)
        self.assertEqual(approximate.leg_distance_fraction, 0)
        self.assertEqual(approximate.method, "ordered_distance_radius_approximation")
        short_with_zero_leg = self.evidence([None, None], distances=[0, 100], durations=[30, 60])
        approximate = derive_geofence_mapping(short_with_zero_leg, allow_distance_approximation=True)
        self.assertEqual(approximate.leg_index, 0)
        self.assertEqual(approximate.suffix_driving_seconds(short_with_zero_leg.legs), 90)

    def test_zero_length_and_invalid_leg_geometry_are_safe(self):
        outside = [(0, -.01), (0, -.01)]
        evidence = self.evidence([outside, [(0, -.01), (0, 0)]], distances=[0, 1000], durations=[0, 300])
        self.assertEqual(evidence.geofence_mapping.leg_index, 1)
        inside = self.evidence([[(0, 0), (0, 0)]], distances=[0], durations=[0])
        self.assertEqual(inside.geofence_mapping.leg_distance_fraction, 0)
        unknown = self.evidence([outside], distances=[1000])
        self.assertIsNone(unknown.geofence_mapping)
        no_distance = self.evidence([None], distances=[0], durations=[0])
        self.assertIsNone(derive_geofence_mapping(no_distance, allow_distance_approximation=True))
        for invalid in (-1, math.nan, math.inf, True):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    RouteLegEvidence("a->b", "a", "b", invalid, 1000)
                with self.assertRaises(ValueError):
                    RouteLegEvidence("a->b", "a", "b", 300, invalid)

    def test_dateline_crossing_uses_spherical_geometry(self):
        evidence = self.evidence([[(0, 179.99), (0, -179.99)]], target=(0, 180))
        expected = .5 - GEOFENCE_RADIUS_METERS / (2 * 6371008.8 * math.radians(.01))
        self.assertAlmostEqual(evidence.geofence_mapping.leg_distance_fraction, expected, places=7)

    def test_high_latitude_meridian_and_near_circle_miss(self):
        for latitude in (55, 89.99, -89.98):
            with self.subTest(latitude=latitude):
                evidence = self.evidence([[(latitude - .01, 20), (latitude, 20)]], target=(latitude, 20))
                expected = 1 - GEOFENCE_RADIUS_METERS / (6371008.8 * math.radians(.01))
                self.assertAlmostEqual(evidence.geofence_mapping.leg_distance_fraction, expected, places=7)
        # All vertices and the intervening arc stay just outside the circle.
        outside = self.evidence([[(.003, -.01), (.003, .01)]])
        self.assertIsNone(outside.geofence_mapping)

    def test_mapping_roundtrip_persists_no_coordinates_or_polylines(self):
        evidence = self.evidence([[(0, -.01), (0, 0)]])
        state = evidence.to_state()
        self.assertEqual(state["geofence_mapping"], evidence.geofence_mapping.to_state())
        self.assertNotIn("waypoint_coordinates", state)
        self.assertNotIn("encoded_polyline", state)
        self.assertNotIn("encoded_polyline", state["legs"][0])
        restored = RouteTrafficEvidence.from_state(state, self.expected_points(evidence))
        self.assertEqual(restored.geofence_mapping, evidence.geofence_mapping)
        self.assertIsNone(restored.legs[0].encoded_polyline)
        self.assertEqual(restored.duration_seconds, evidence.duration_seconds)
        self.assertEqual(restored.requested_at, evidence.requested_at)
        self.assertEqual(derive_geofence_mapping(restored), evidence.geofence_mapping)
        approximate = derive_geofence_mapping(self.evidence([None]), allow_distance_approximation=True)
        replaced = replace(evidence, geofence_mapping=approximate)
        self.assertEqual(RouteTrafficEvidence.from_state(replaced.to_state(), self.expected_points(evidence)).geofence_mapping,
                         approximate)

    def test_legacy_restart_has_no_mapping_and_retains_valid_evidence(self):
        evidence = self.evidence([[(0, -.01), (0, 0)]])
        state = evidence.to_state()
        del state["geofence_mapping"]
        restored = RouteTrafficEvidence.from_state(state, self.expected_points(evidence))
        self.assertIsNone(restored.geofence_mapping)
        self.assertEqual(restored.duration_seconds, evidence.duration_seconds)
        self.assertNotIn("geofence_mapping", restored.to_state())

    def test_restart_rejects_wrong_radius_version_index_fraction_and_method(self):
        evidence = self.evidence([[(0, -.01), (0, 0)]])
        state = evidence.to_state()
        invalid_fields = {
            "radius_meters": (0, 300, 321.8687, math.nan, math.inf, True, "321.8688"),
            "version": (0, 2, True, 1.0, "1"),
            "leg_index": (-1, 1, 26, math.nan, True, 0.0),
            "leg_distance_fraction": (-.1, 1.1, math.nan, math.inf, True, ".5"),
            "method": ("distance", "", [], None),
        }
        for field, invalid_values in invalid_fields.items():
            for invalid in invalid_values:
                with self.subTest(field=field, invalid=invalid):
                    tampered = copy.deepcopy(state)
                    tampered["geofence_mapping"][field] = invalid
                    with self.assertRaises(ValueError):
                        RouteTrafficEvidence.from_state(tampered, self.expected_points(evidence))
        for invalid in (None, {}, dict(state["geofence_mapping"], extra=1)):
            tampered = copy.deepcopy(state)
            tampered["geofence_mapping"] = invalid
            with self.assertRaises(ValueError):
                RouteTrafficEvidence.from_state(tampered, self.expected_points(evidence))
        changed_target = list(self.expected_points(evidence))
        changed_target[-1] = replace(changed_target[-1], longitude=.01)
        with self.assertRaises(ValueError):
            RouteTrafficEvidence.from_state(state, changed_target)

    def test_fresh_provider_adapter_derives_mapping_without_additional_requests(self):
        now = dt.datetime(2026, 9, 30, 7, tzinfo=dt.timezone.utc)
        points = (RouteWaypoint("origin", 0, -.01), RouteWaypoint("target", 0, 0))
        calls = []

        def request(*args, **kwargs):
            calls.append((args, kwargs))
            return {"routes": [{"duration": "240s", "distanceMeters": 1112, "legs": [
                {"duration": "240s", "distanceMeters": 1112,
                 "polyline": {"encodedPolyline": polyline([(0, -.01), (0, 0)])}},
            ]}]}

        evidence = compute_route_traffic(api_key="synthetic", waypoints=points, journey_id="journey",
                                         target_id="target-scope", route_id="route", requested_at=now,
                                         departure_hypothesis_at=now, request_json=request, clock=lambda: now)
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(evidence.geofence_mapping)
        self.assertEqual(evidence.duration_seconds, 240)
        self.assertEqual(evidence.provider_departure_at, now)


if __name__ == "__main__":
    unittest.main()
