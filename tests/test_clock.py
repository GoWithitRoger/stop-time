import household_support  # noqa: F401
import unittest

from stoptime.clock import parse_clock_minutes, parse_clock_time


class ClockParsingTests(unittest.TestCase):
    def test_accepts_supported_clock_forms(self) -> None:
        cases = {
            "4:20PM": (16, 20, 0),
            "4:20 PM": (16, 20, 0),
            "4:20:30 p.m.": (16, 20, 30),
            "16:20": (16, 20, 0),
            "16:20:30": (16, 20, 30),
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                parsed = parse_clock_time(value)
                self.assertEqual(
                    (parsed.hour, parsed.minute, parsed.second),
                    expected,
                )

    def test_rejects_impossible_clock_fields(self) -> None:
        for value in (
            "99:20PM",
            "13:20PM",
            "00:20AM",
            "24:00",
            "4:60PM",
            "4:20:99PM",
        ):
            with self.subTest(value=value):
                self.assertIsNone(parse_clock_time(value))

    def test_extracts_validated_clock_from_timestamp_text(self) -> None:
        self.assertEqual(
            parse_clock_minutes("scheduled 2026-09-03 at 4:20:30 PM"),
            16 * 60 + 20.5,
        )


if __name__ == "__main__":
    unittest.main()
