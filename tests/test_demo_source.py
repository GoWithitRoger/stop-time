import household_support  # noqa: F401
import datetime as dt
import unittest

from stoptime import demo_source
from stoptime.data_source import IdentityCheckedSource
from stoptime.errors import StopTimeError
from stoptime.sample import build_sample
from stoptime.trips import choose_student, choose_trip, haversine_miles


class FakeClock:
    def __init__(self, start=1_800_000_000.0):
        self.now = start

    def __call__(self):
        return self.now


def make(speed=1.0):
    clock = FakeClock()
    source = demo_source.DemoSource(speed=speed, clock=clock)
    source.sign_in()
    return source, clock


class DemoSourceTests(unittest.TestCase):
    def test_needs_no_account_and_offers_one_student_with_granted_access(self):
        source, _ = make()
        self.assertFalse(source.requires_login)
        student = choose_student(source.get_students(), None)
        self.assertEqual(student["access"], "granted")

    def test_both_directions_are_offered_with_the_family_stop_as_target(self):
        source, _ = make()
        trips = source.get_trips(source.get_students()[0])
        self.assertEqual({trip["direction"] for trip in trips}, {"from_school", "to_school"})
        afternoon = choose_trip(trips, "from_school")
        self.assertEqual(afternoon["family_stop"]["latitude"], demo_source.FAMILY_STOP[0])

    def test_bus_starts_at_school_and_ends_at_the_family_stop(self):
        source, clock = make()
        student = source.get_students()[0]
        trip = choose_trip(source.get_trips(student), "from_school")
        start = source.get_live_bus(student, trip)
        self.assertAlmostEqual(start["latitude"], demo_source.SCHOOL[0])
        clock.now += (demo_source.SCHOOL_WAIT_MINUTES + demo_source.RIDE_MINUTES + 1) * 60
        end = source.get_live_bus(student, trip)
        self.assertAlmostEqual(end["latitude"], demo_source.FAMILY_STOP[0])
        self.assertAlmostEqual(end["longitude"], demo_source.FAMILY_STOP[1])

    def test_bus_only_moves_closer_to_the_stop(self):
        source, clock = make()
        student = source.get_students()[0]
        trip = choose_trip(source.get_trips(student), "from_school")
        distances = []
        for _ in range(16):
            clock.now += 60
            fix = source.get_live_bus(student, trip)
            distances.append(haversine_miles(
                fix["latitude"], fix["longitude"], *demo_source.FAMILY_STOP))
        self.assertEqual(distances, sorted(distances, reverse=True))

    def test_speed_shortens_the_ride(self):
        fast, clock = make(speed=10.0)
        student = fast.get_students()[0]
        trip = choose_trip(fast.get_trips(student), "from_school")
        clock.now += 2 * 60  # 20 simulated minutes
        fix = fast.get_live_bus(student, trip)
        self.assertAlmostEqual(fix["latitude"], demo_source.FAMILY_STOP[0])

    def test_invalid_speed_is_refused(self):
        for speed in (0, -1, 100, "fast"):
            with self.subTest(speed=speed):
                with self.assertRaises(StopTimeError):
                    demo_source.DemoSource(speed=speed)

    def test_fix_is_fresh_and_identifies_the_assigned_bus(self):
        source, clock = make()
        checked = IdentityCheckedSource(source)
        student = checked.get_students()[0]
        trip = choose_trip(checked.get_trips(student), "from_school")
        live = checked.get_live_bus(student, trip)
        self.assertEqual(live["_vehicle_identity"]["state"], "matched")
        sample = build_sample(trip, live)
        self.assertEqual(sample["identityEvidenceState"], "matched")
        fix_time = dt.datetime.fromisoformat(live["reported_at"])
        self.assertEqual(fix_time.timestamp(), clock.now - 5)


if __name__ == "__main__":
    unittest.main()
