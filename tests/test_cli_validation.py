"""Flag cross-validation must keep rejecting the same combinations with the same messages.

The expected messages were captured from the original inline validation in
``stoptime.tracker._run`` before it moved to ``stoptime.cli.validate_args``.
"""

import household_support  # noqa: F401
import unittest

from stoptime.cli import parse_args, validate_args
from stoptime.errors import StopTimeError


REJECTED = (
        (['--interval', '5'],
         'Refusing --interval below 10s; the tracker defaults to 30s to be gentle on the data source.'),
        (['--traffic-every', '10'],
         '--traffic-every must be finite and between 60 and 86400 seconds.'),
        (['--traffic-max-age', '500'],
         '--traffic-max-age must be finite and between 60 and 180 seconds.'),
        (['--traffic-max-requests', '99'],
         '--traffic-max-requests must be between 1 and 48.'),
        (['--install-collectors', '--google-api-key-file', '/x/key'],
         'Credential-file options configure existing runtime jobs; collector installation requires its existing credential setup.'),
        (['--password-file', '/x/pw', '--forget-password'],
         '--password-file cannot be combined with password management commands.'),
        (['--google-api-key-file', '/x/key', '--save-google-api-key'],
         '--google-api-key-file cannot be combined with API-key management commands.'),
        (['--save-password', '--no-keychain'],
         '--save-password and --no-keychain cannot be used together.'),
        (['--save-google-api-key', '--forget-google-api-key'],
         'Use only one analysis, doctor, preflight, collector-install, or Google API-key management command.'),
        (['--current-eta', 'to_school', '--journal', '/x/j'],
         '--current-eta accepts only a direction and optional --json or --debug.'),
        (['--refresh-eta'],
         '--refresh-eta requires a one-shot --trip request.'),
        (['--preflight', '--notify'],
         '--preflight only accepts account/student/trip selectors, credential options, --json, and --debug.'),
        (['--preflight', '--max-minutes', '10'],
         '--preflight only accepts account/student/trip selectors, credential options, --json, and --debug.'),
        (['--save-google-api-key', '--no-keychain'],
         '--save-google-api-key and --no-keychain cannot be used together.'),
        (['--until-arrival'],
         '--until-arrival requires --watch.'),
        (['--until-departure'],
         '--until-departure requires --until-arrival.'),
        (['--watch', '--trip', 'from_school', '--until-arrival', '--max-minutes', '5', '--journal', '/x/j', '--observe-through-school'],
         '--observe-through-school is morning only.'),
        (['--observe-through-school'],
         '--observe-through-school requires --until-arrival, --max-minutes, and --journal.'),
        (['--post-arrival-log', '/x/p'],
         '--post-arrival-log requires --until-arrival.'),
        (['--post-arrival-minutes', '3'],
         '--post-arrival-minutes requires --until-arrival.'),
        (['--watch', '--until-arrival', '--log', '/x/same', '--post-arrival-log', '/x/same'],
         '--log and --post-arrival-log must point to different files.'),
        (['--watch', '--until-arrival', '--post-arrival-minutes', '99'],
         '--post-arrival-minutes must be finite and between 0 and 30.'),
        (['--list-trips', '--state-file', '/x/s'],
         '--state-file cannot be combined with --list-trips.'),
        (['--error-log', '/x/e'],
         '--error-log requires a tracking --watch command.'),
        (['--notify-before', '10'],
         '--notify-before requires both --watch and --notify.'),
        (['--watch', '--notify', '--notify-before', '-1'],
         'Arrival notice thresholds must be positive whole minutes.'),
        (['--max-minutes', '0'],
         '--max-minutes must be a positive finite number.'),
)


class ValidateArgsTests(unittest.TestCase):
    def test_each_invalid_combination_keeps_its_message(self) -> None:
        for argv, message in REJECTED:
            with self.subTest(argv=argv), self.assertRaises(StopTimeError) as caught:
                validate_args(parse_args(argv))
            self.assertEqual(str(caught.exception), message)

    def test_valid_requests_pass_and_normalize_post_arrival_minutes(self) -> None:
        tracking = parse_args(["--watch", "--trip", "to_school", "--until-arrival"])
        validate_args(tracking)
        self.assertEqual(tracking.post_arrival_minutes, 5.0)
        one_shot = parse_args(["--trip", "to_school"])
        validate_args(one_shot)
        self.assertEqual(one_shot.post_arrival_minutes, 0.0)


if __name__ == "__main__":
    unittest.main()
