"""Run the real collector on a simulated route for several days and show an estimate.

    python3 -m stoptime.demo_run

Needs no account, no household file and no network, and never touches your own
data folder: everything is written to a temporary folder that is removed at the
end (use ``--directory`` to keep it).

What it does:

1. Replays several invented past school days. Each day is a full run of the
   real collector (``python3 -m stoptime --watch ...``) against the simulated
   bus. The days differ: the bus leaves school late on some, waits longer at
   its earlier stops on others, and one day is an outlier.
2. Runs "today" the same way. By now the collector has learned the route from
   the past days, so it issues estimates with ranges while the bus is on its
   way, and the journal scores them against the moment the bus really arrives.
3. Prints the estimate and range 15, 10 and 5 minutes before arrival, the
   actual arrival and the error.

The collector runs on a virtual clock (``stoptime.demo_clock``), so its 30-second
waits cost no real time and the whole demo takes a few seconds. The days are
random but fixed by ``--seed``, and their dates are fixed too, so the same
seed prints the same output on every run.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import json
import os
import random
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from stoptime import demo_source
from stoptime.demo_clock import virtual_time
from stoptime.demo_source import DayProfile

DEFAULT_DAYS = 9
DEFAULT_SEED = 7
LEAD_MINUTES = (15, 10, 5)
RUN_START = dt.time(15, 30)  # the afternoon run begins here, local time
# The replay never reads the real calendar: "today" is a fixed invented weekday
# (a Thursday in a past autumn term) and the past days are the school days
# (Monday to Friday) before it, so the output is the same on every run.
DEMO_TODAY = dt.date(2026, 10, 29)
SCHEDULED_RIDE_MINUTES = demo_source.SCHOOL_WAIT_MINUTES + demo_source.RIDE_MINUTES
HOUSEHOLD = {
    "collectionStart": {"toSchool": "06:20", "fromSchool": "15:15"},
    "reminders": {"toSchool": "07:15", "fromSchool": "16:00"},
    "predepartureCutoff": "05:15",
    "agentLabelPrefix": "com.example.stop-time-demo",
    "publishOrigins": ["https://stop-time-demo.example.workers.dev"],
    "contact": {"name": "Demo", "email": "demo@example.com"},
}


def local_timezone_name() -> str:
    """Best-effort IANA name of this computer's time zone."""
    try:
        target = os.path.realpath("/etc/localtime")
        marker = "zoneinfo/"
        if marker in target:
            return target.split(marker, 1)[1]
    except OSError:
        pass
    return os.environ.get("TZ") or "UTC"


def make_profiles(days: int, seed: int) -> List[DayProfile]:
    """Invented service days: ``days`` past days (oldest first), then today.

    Past days vary in departure delay, dwell at the two earlier stops and
    driving pace. One past day is an outlier (a long delay and a long wait).
    Today is drawn like an ordinary day, never as the outlier.
    """
    rng = random.Random(seed)

    def ordinary() -> DayProfile:
        return DayProfile(
            departure_delay_minutes=rng.choice([0.0, 0.0, 0.5, 1.0, 1.0, 1.5, 2.0, 3.0]),
            dwell_seconds=(rng.uniform(40, 90), rng.uniform(40, 90)),
            drive_factor=rng.uniform(0.95, 1.08),
        )

    profiles = [ordinary() for _ in range(days + 1)]
    if days >= 3:
        outlier = rng.randrange(1, days)  # not the oldest day, never today
        base = profiles[outlier]
        profiles[outlier] = DayProfile(
            departure_delay_minutes=base.departure_delay_minutes + 7.0,
            dwell_seconds=(base.dwell_seconds[0] + 150.0, base.dwell_seconds[1]),
            drive_factor=1.15,
        )
    return profiles


def school_days_before(today: dt.date, count: int) -> List[dt.date]:
    """The ``count`` weekdays before ``today``, oldest first."""
    found: List[dt.date] = []
    day = today
    while len(found) < count:
        day -= dt.timedelta(days=1)
        if day.weekday() < 5:
            found.append(day)
    return found[::-1]


def _parse(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value)


def score_estimates(journal: Path, service_date: str) -> Optional[Dict[str, Any]]:
    """Read one day's actual arrival and the estimates the collector issued for it.

    For each lead time, takes the last estimate issued at least that many
    minutes before the actual arrival (within two minutes of it) and compares
    its predicted arrival and range with the actual arrival. Times are
    timezone-aware ``datetime`` values. Returns ``None`` when the day has no
    confirmed arrival.
    """
    with contextlib.closing(sqlite3.connect(journal)) as connection:
        outcome = connection.execute(
            "select actual_at from outcomes where service_date = ? order by actual_at limit 1",
            (service_date,),
        ).fetchone()
        if outcome is None:
            return None
        rows = connection.execute(
            "select issued_at, estimate_minutes, lower_minutes, upper_minutes, "
            "predicted_arrival_at, interval_state from forecasts "
            "where service_date = ? and record_kind = 'forecast' "
            "and estimate_minutes is not null and predicted_arrival_at is not null "
            "order by issued_at",
            (service_date,),
        ).fetchall()
    actual = _parse(outcome[0])
    leads: Dict[int, Dict[str, Any]] = {}
    for lead in LEAD_MINUTES:
        cutoff = actual - dt.timedelta(minutes=lead)
        chosen = None
        for issued_at, estimate, low, high, predicted, interval_state in rows:
            issued = _parse(issued_at)
            if issued <= cutoff and (cutoff - issued) <= dt.timedelta(minutes=2):
                chosen = (issued, estimate, low, high, predicted, interval_state)
        if chosen is None:
            continue
        issued, _estimate, low, high, predicted, interval_state = chosen
        arrival = _parse(predicted)
        range_start = issued + dt.timedelta(minutes=float(low))
        range_end = issued + dt.timedelta(minutes=float(high))
        leads[lead] = {
            "issued_at": issued,
            "estimated_arrival": arrival,
            "range_start": range_start,
            "range_end": range_end,
            "error_minutes": (arrival - actual).total_seconds() / 60.0,
            "covered": range_start <= actual <= range_end,
            "interval_state": interval_state,
        }
    return {"actual_arrival": actual, "estimates_issued": len(rows), "leads": leads}


def _clock_text(moment: dt.datetime) -> str:
    return moment.astimezone().strftime("%I:%M:%S %p").lstrip("0")


def format_summary(days_learned: int, today: DayProfile, result: Optional[Dict[str, Any]]) -> str:
    lines = [f"Days learned before today: {days_learned}"]
    lines.append(
        f"Bus left school {today.departure_delay_minutes:.1f} minutes after its schedule today."
    )
    if result is None or not result["leads"]:
        lines.append("No estimate was issued for today.")
        return "\n".join(lines)
    lines.append(f"Estimates issued today: {result['estimates_issued']}")
    lines.append("")
    lines.append(f"{'Before arrival':<16}{'Estimated arrival':<20}{'Range':<28}Error")
    for lead in LEAD_MINUTES:
        item = result["leads"].get(lead)
        if item is None:
            lines.append(f"{lead:>2} minutes       (no estimate at this point)")
            continue
        error = item["error_minutes"]
        inside = "inside range" if item["covered"] else "outside range"
        window = f"{_clock_text(item['range_start'])} to {_clock_text(item['range_end'])}"
        lines.append(
            f"{lead:>2} minutes{'':<6}{_clock_text(item['estimated_arrival']):<20}{window:<28}"
            f"{error:+.1f} min, {inside}"
        )
    lines.append("")
    lines.append(f"Actual arrival: {_clock_text(result['actual_arrival'])}")
    lines.append("Error is the estimated arrival minus the actual arrival (plus means late).")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help=f"Past service days to learn from (default {DEFAULT_DAYS}).")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED,
                        help="Seed for the invented days (default 7); the same seed gives the same result.")
    parser.add_argument("--directory", type=Path, help="Keep the journal here instead of a temporary folder.")
    args = parser.parse_args(argv)
    if not 1 <= args.days <= 60:
        parser.error("--days must be between 1 and 60.")

    with tempfile.TemporaryDirectory(prefix="stop-time-demo-") as scratch:
        folder = Path(args.directory).expanduser() if args.directory else Path(scratch)
        folder.mkdir(parents=True, exist_ok=True)
        household = folder / "household.demo.json"
        household.write_text(
            json.dumps({"timezone": local_timezone_name(), **HOUSEHOLD}), encoding="utf-8"
        )
        os.environ["STOPTIME_HOUSEHOLD_FILE"] = str(household)

        # Imported after the environment is set: the household is read lazily.
        from stoptime import tracker
        from stoptime.history import HistoryModel
        from stoptime.parent import snapshot

        journal = folder / "observations.sqlite3"
        history = folder / "history.csv"
        profiles = make_profiles(args.days, args.seed)
        today_start = dt.datetime.combine(DEMO_TODAY, RUN_START).astimezone()
        past_days = school_days_before(DEMO_TODAY, args.days)

        def run_day(day_start: dt.datetime, profile: DayProfile) -> int:
            demo_source.set_day_profile(profile)
            output = io.StringIO()
            with virtual_time(day_start):
                with contextlib.redirect_stdout(output):
                    return int(tracker.main([
                        "--data-source", "demo", "--student", "Sam", "--trip", "from_school",
                        "--watch", "--until-arrival", "--post-arrival-minutes", "0.5",
                        "--interval", "30", "--max-minutes", "45",
                        "--journal", str(journal), "--state-file", str(folder / "fromSchool-state.json"),
                        "--log", str(history), "--json",
                    ]) or 0)

        print("Stop Time demo: the real collector on a simulated route (invented data).")
        print("The collector runs on a virtual clock, so waiting costs no real time.")
        print()
        print(f"Replaying {args.days} past school days...")
        failures = 0
        for index, profile in enumerate(profiles[:-1]):
            day_start = dt.datetime.combine(past_days[index], RUN_START).astimezone()
            code = run_day(day_start, profile)
            failures += 1 if code else 0
            result = score_estimates(journal, day_start.date().isoformat())
            if not result or 10 not in result["leads"]:
                note = "no estimate yet"
            else:
                note = f"estimate 10 min out was {result['leads'][10]['error_minutes']:+.1f} min off"
            print(f"  {day_start.date().isoformat()}  left {profile.departure_delay_minutes:3.1f} min late  "
                  f"({note})")

        days_learned = HistoryModel.from_csv(history).completed_runs if history.exists() else 0
        print()
        print("Running today...")
        today = profiles[-1]
        code = run_day(today_start, today)
        failures += 1 if code else 0
        result = score_estimates(journal, today_start.date().isoformat())
        with virtual_time(today_start + dt.timedelta(minutes=SCHEDULED_RIDE_MINUTES + 10)):
            state = snapshot(folder)["trips"]["fromSchool"]
        print()
        print(format_summary(days_learned, today, result))
        print(f"Family page state after arrival: {state['state']}")
        return 1 if failures or result is None else 0


if __name__ == "__main__":
    raise SystemExit(main())
