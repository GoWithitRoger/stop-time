# <img src="parent_web/public/icons/icon.svg" alt="" width="40" align="absmiddle"> Stop Time

**Know when the school bus will actually reach your stop.**

Stop Time watches your child's school bus through your district's parent portal, learns how your route really runs, and gives the family one simple page with an honest arrival time and range. It runs on your own computer with your own account.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/demo-dark.gif">
    <img src="docs/media/demo.gif" alt="Animation of the family page on a phone: the bus is on the way with an estimated arrival of 3:52 PM and a range, then almost there, then arrived." width="300">
  </picture>
</p>

<p align="center"><sub>Made-up demo data: an invented town, school and stop, played back by the built-in simulated bus.</sub></p>

The portal shows where the bus is. Stop Time tells you when it will be *here*:

- **Learns your route** from past trips: where the bus actually stops, how long it waits, when it really leaves school.
- **Gives a range, not just a time.** An estimate built on live GPS says so; one built on past trips alone is labeled preliminary.
- **One page for the household**, behind a shared code, with optional phone alerts ("bus left school", "bus reached the stop before yours", a pickup reminder).
- **Read-only and polite.** It never changes anything in the portal and checks no more than every 30 seconds.

<p align="center">
  <img src="parent_web/demo/screenshots/morning-planning.png" alt="Morning planning: a preliminary estimate of 7:00 AM with a range" width="220">
  &nbsp;
  <img src="parent_web/demo/screenshots/on-the-way-dark.png" alt="On the way, in dark mode" width="220">
</p>

<p align="center"><sub>Left: the morning estimate, before the bus has left. Right: dark mode.</sub></p>

## What I decided, and what the evidence showed

I made every product call to protect the family's trust in the numbers. The page shows an arrival range instead of a single minute. When a bus waits before our stop, the page says "earliest arrival". When an estimate comes from past trips instead of live GPS, it says "Preliminary estimate". I deliberately hide confidence percentages, since that range is a rule of thumb rather than a probability.

I left out what the numbers can't support yet. There is no "arrival soon" alert, because the estimates aren't good enough to alert on; the alerts that shipped are based on observed bus positions. There is no machine learning either: the forecast uses medians and weighted percentiles of past trips.

The family page shows only times and bus states. Zero names, places, coordinates, or IDs leave the home computer.

What the evidence showed, from my own family's trips in small samples (6 school days after the fix against 10 earlier days, no held-out set):

- **Afternoon estimates got much better.** 15 minutes before arrival, the average error fell from 3.8 to 1.8 minutes (and late bias from +3.4 to +0.9 minutes) after I removed a free-flow road-time fallback (`staticDuration`) that double-counted congestion already in past bus trips. That fix mattered far more than any tuning of the range.
- **Morning estimates did not.** The morning problem is day-to-day variation, which one correction cannot fix.
- **The ranges are still too narrow.** Morning ranges contained the real arrival on only 2 to 3 of 6 days. Rather than retune on six days of data, I set a rule: after 10 school days per direction, widen them if coverage is still under half. No result yet.

Full reasoning and numbers: [product notes](docs/product-notes.md).

## Try it without an account

**Interactive static preview** (no install, no backend): open [docs/demo/index.html](docs/demo/index.html) in a browser (or enable GitHub Pages on `docs/` to host it at `docs/demo/`) to switch between Morning, On the way, Almost there and Arrived snapshots in light or dark mode.

You need Node 22 and Python 3.9 or newer to run the full local demos:

**The family page**, on made-up data from the real code:

```bash
npm --prefix parent_web ci
npm --prefix parent_web run demo
```

Open the address it prints and enter the demo code it shows. Add `-- --scenario almost_there` to pick a moment.

**The tracker**, on a simulated route (about ten seconds; no account, no network, nothing written outside a temporary folder):

```bash
python3 -m stoptime.demo_run
```

It replays nine invented school days so the tracker can learn the route, then runs a tenth and scores its estimates against when the bus really arrived.

<details>
<summary>What it prints</summary>

```text
Stop Time demo: the real collector on a simulated route (invented data).
The collector runs on a virtual clock, so waiting costs no real time.

Replaying 9 past school days...
  2026-10-16  left 1.5 min late  (no estimate yet)
  2026-10-19  left 0.0 min late  (estimate 10 min out was +0.5 min off)
  2026-10-20  left 0.0 min late  (estimate 10 min out was +0.5 min off)
  2026-10-21  left 2.0 min late  (estimate 10 min out was -0.5 min off)
  2026-10-22  left 0.0 min late  (estimate 10 min out was -0.5 min off)
  2026-10-23  left 0.0 min late  (estimate 10 min out was +0.5 min off)
  2026-10-26  left 7.0 min late  (estimate 10 min out was -1.5 min off)
  2026-10-27  left 0.0 min late  (estimate 10 min out was -0.2 min off)
  2026-10-28  left 0.0 min late  (estimate 10 min out was +0.0 min off)

Running today...

Days learned before today: 9
Bus left school 2.0 minutes after its schedule today.
Estimates issued today: 25

Before arrival  Estimated arrival   Range                       Error
15 minutes      3:47:47 PM          3:46:40 PM to 3:48:39 PM    -0.6 min, inside range
10 minutes      3:48:15 PM          3:47:23 PM to 3:49:22 PM    -0.2 min, inside range
 5 minutes      3:48:10 PM          3:46:55 PM to 3:49:00 PM    -0.2 min, inside range

Actual arrival: 3:48:25 PM
Error is the estimated arrival minus the actual arrival (plus means late).
Family page state after arrival: arrived
```

The invented days are far more regular than a real route, so these small errors show that the pipeline works, not how accurate it is on a real bus. The output is the same every run (`--seed`, `--days`).

</details>

## Run it for your family

You need:

- A parent account on your district's bus-tracking portal, with your student approved.
- A coding agent (Claude Code, Codex or similar) to write one file that connects to your portal. [Connect your portal](docs/connect-your-portal.md) has a prompt to paste. The connection I use is not in this repository.
- A computer that is on during the school run. A Mac does everything out of the box; Linux needs a little more ([running without macOS](docs/running-without-macos.md)).
- Optional: a Google Routes API key for traffic-aware estimates, and a free Cloudflare account to host the family page.

Then:

1. Copy `household.example.json` to `household.local.json` and fill in your time zone, school-run times, page address and contact line.
2. Write your adapter ([Connect your portal](docs/connect-your-portal.md)), save it as `my_portal_adapter.py`, copy `config.example.json` to `config.local.json` and set `"dataSource": "my_portal_adapter:PortalSource"`.
3. Find your trips. This signs in (your password goes to the Mac Keychain if you allow it):
   ```bash
   python3 -m stoptime --student 'First name' --list-trips
   ```
4. Watch one live:
   ```bash
   python3 -m stoptime --student 'First name' --trip from_school --watch
   ```
5. Schedule it for every school morning and afternoon (macOS), then check its health:
   ```bash
   python3 -m stoptime --install-collectors
   python3 -m stoptime --doctor
   ```
6. Optional: publish the family page ([parent_web/README.md](parent_web/README.md)).

The first days have no estimate; estimates improve as trips accumulate. To set up another household without handling their password, use a [one-time setup link](docs/parent-page.md#set-up-a-household-with-a-setup-link).

## How it works

During a school run, the tracker looks at where the bus is and compares it to past trips to figure out which stops are left and how long they usually take. It can also ask Google for current drive times. It logs every estimate and then grades it against what actually happened, keeping all of that in one local SQLite file. The tracker is written in standard-library Python with zero dependencies. The family page runs as a small Cloudflare Worker. Project terms live in [CONTEXT.md](CONTEXT.md) and the full docs are in [docs/](docs/README.md).

## Privacy

Bus positions and your child's trips stay on your computer. The family page gets only times and states, behind a code you choose. Nothing is sent to me. See [SECURITY.md](SECURITY.md).

## Limits

- No connection to a real portal is included; you write it for yours. Portals that sign in with single sign-on or one-time codes may need more than a password.
- One student and one stop per run.
- Estimates rest on a small number of trips, and the ranges are currently too narrow (above).
- The optional weather note defaults to Dallas Love Field (`KDAL`) unless you set `"weatherStation"` in `household.local.json` (the example file uses `KJFK` for `America/New_York`).
- Run it on a computer set to your household's time zone.
- It has been used by one family, mine.

## Develop

```bash
python3 -m unittest discover -s tests
npm --prefix parent_web test
```

CI runs these on Python 3.9 and 3.12, plus lint, strict type checks and browser tests of the page. Contributor notes: [AGENTS.md](AGENTS.md). To rebuild the animation and screenshots (needs `ffmpeg` and `npx playwright install chromium`): `npm --prefix parent_web run demo:gif` and `npm --prefix parent_web run demo:screenshots`.

## About

A personal project by David Mease, shared in case it helps other families. I made the product decisions and set the rules the code must keep; AI coding agents wrote the code and tests. Not affiliated with any bus-tracking or school-transportation company. Use it at your own risk and within your portal's terms.

Issues are welcome; pull requests are read, slowly. No support promise.

## License

MIT License. See [LICENSE](LICENSE).
