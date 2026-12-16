# Collector behavior: arrival, learning, alerts, and resilience

This describes what `python3 -m stoptime --watch` does with the history, arrival,
notification, and state options. The commands that use these options are in the
[README](../README.md); vocabulary (Journey,
Learned Stop, Route Variant, Arrival Event) is defined in
[`CONTEXT.md`](../CONTEXT.md).

## Arrival and departure confirmation

Without `--until-departure`, `--until-arrival` requires two distinct, fresh GPS fixes at the selected stop
before starting its bounded post-arrival capture. By default it then collects
five more minutes (`--post-arrival-minutes N`) so the physical curb handoff can
be studied separately from the source's own stop target. Pass
`--post-arrival-log PATH` to store those tail samples in a separate CSV; they
are not appended to the ETA history supplied by `--log`. Tail JSON/CSV rows
include `collectionPhase=post_arrival_tail`; the first two fresh fixes outside
the 0.2-mile stop radius mark `geofenceDepartureObserved=true` on the second
fix. That is an operational departure signal for learning the physical handoff,
not an official district event. A scheduled trip cannot confirm arrival more
than 30 minutes early, preventing a nearby parked
or passing bus from creating a false completed journey. If the source omits or
malforms the stop time, the tracker must first observe the bus more than 0.5
miles away before proximity can confirm an arrival. `--max-minutes` provides a
backstop if the trip is cancelled, telemetry disappears, or the tracker starts
outside the route window. The collector caps its sleeps and retry waits at
this deadline; an in-flight HTTPS request may still run until its network
timeout. These options make the same command safe to launch from a scheduler.
Historical journey reconstruction applies the same
schedule and observed-approach rules, so early nearby fixes cannot reappear
later as a completed training journey.

With `--until-departure` (the scheduled collectors' setting), the run retains
at least five minutes after arrival, then continues until two minutes after
observed geofence departure, up to a 20-minute tail, inside the overall
120-minute bound. If departure is never observed, arrival can be confirmed but
departure remains unknown.

GPS geofence arrival, GPS departure, curb arrival, and human-confirmed handoff
remain distinct events. Late curb and handoff entries recorded on the dashboard
link to the day's single GPS-matched journey.

## Local notifications

`--notify` shows one local macOS notification when a persistent anomaly first
becomes active. It does not send email, text messages, or data to a notification
service. `--notify-before MINUTES` requests arrival-soon notices, but these are
currently withheld as not calibrated for the route ETA estimator. The
local journal retains issued outlooks and observed outcomes for accuracy
scoring. Tracking and learning continue normally while route ETA notices are
withheld. Phone push notifications are not installed on the collector; the
parent page has its own per-device alerts ([`parent-page.md`](parent-page.md)).

Arrival notices use the Mac's local clock and include the learned arrival time
and prediction window when available. Delay alerts include the approximate
minutes later than schedule or the usual route stage. Notification text remains
identity-free: it does not name the student, school, route, vehicle, or stop.

## Scheduled stop-time parsing

The no-live-GPS monitor accepts both 24-hour stop times and the 12-hour forms
the source returns, including `3:45PM`, `3:45 PM`, and values with seconds or periods.
Three consecutive missing-fix observations within 30 minutes of that scheduled
clock are required before it raises the anomaly. Malformed hour, minute, or
second fields are rejected rather than normalized into a different time.
Tracking, alerting, trip selection, and historical reconstruction all use the
same strict clock parser, preventing format support from drifting between
live and learned behavior.

## Historical model and causal view

The model compares the current GPS position and time of day with the closest
point from each completed run on the same route from a strictly earlier service
date. A manual restart after arrival therefore cannot treat a duplicate of
today's journey, or future-dated imported data, as historical evidence. The same
causal view governs learned stops, departure anchors, route-baseline counts, and
anomaly gates. Live evidence also uses a rolling 90-day horizon so an old
semester cannot silently dominate a current route when the source reuses its route
and run identifiers; the full ledger remains available to the offline analyzer.
The remaining-journey estimator uses Google road time for a supported route
when available. Compatible historical GPS matches supply total remaining-time
samples when usable current road evidence is unavailable. Those samples already
include historical waits; the estimator does not add them again, and since
estimator v5 it does not add forecast-minus-`staticDuration` either. An
exact, repeatedly observed morning route can also supply historical road
durations for a fixed-origin scenario when GPS and traffic are unavailable.
Before an observed departure, a fixed-origin traffic scenario includes the
supported scheduled or learned departure clock and remains explicitly
conditional. The CSV and learned data remain local; coordinates go to Google
only when `--traffic-eta` is explicitly enabled.

Historical training counts each GPS update timestamp only once per journey.
Repeated 30-second polls of an unchanged fix cannot inflate training points.
Which completed journeys may train at all is decided by the identity
eligibility rules in
[`history-identity-learning-contract.md`](history-identity-learning-contract.md).

## Learned stops, anchors, and route variants

The analyzer identifies recurring dwell locations in route order. These
are reported as **learned stops**, not official bus stops: three distinct
journeys make a location provisional and five make it confirmed. A confirmed
learned stop can be used as route-progress evidence (for example, “learned stop
#1 before target”). Repeated polling of the same GPS fix and GPS data more than
two minutes old are excluded so they cannot manufacture a stop or ETA. Only
fresh telemetry from the currently assigned vehicle is written to route-history
CSV files; stale, malformed, and mismatched status records remain visible in
ephemeral output for diagnosis but are not retained as route samples.

At the default 30-second collection cadence, a Learned Stop requires at least
two distinct fixes spanning 20 seconds inside a tight 0.04-mile cluster. The
tight radius rejects ordinary slow movement that the earlier 0.1-mile rule
could mistake for a stop, while the shorter duration allows normal brief bus
stops to accumulate cross-journey evidence instead of requiring a full minute.

Route learning separates route label and run label, so observations from a
different direction or assignment are not silently combined. The model
additionally separates the authorized Family Stop identity, even if
The source reuses the same route and run labels after a stop change. Historical ETA,
Learned Stops, School Anchor timing, and anomaly evidence from the former stop
cannot train or qualify notices for the new stop.

For `fromSchool` history, a recurring initial dwell that also matches the source's
origin-stop coordinates can become a learned departure anchor. The tracker then
reports its normal departure window and can observe the live transition from
`at_departure_anchor` to `departed_anchor`. Merely starting a log at the same
mid-route traffic light on several days cannot create a departure anchor.

Repeated live fixes also disambiguate routes that pass the same location more
than once. If one position could mean materially different route stages, the
model withholds the ETA until a recent movement establishes which stage the bus
is on.

The model separately detects unresolved route variants. It requires both a
material split in historical remaining time and spatial divergence in the
subsequent paths; slow traffic on the same path is not labeled a route variant.
While the live bus is still on a shared segment, the tracker reports the wider
arrival window but withholds the point ETA, schedule-delay conclusions, and
arrival-soon notices. Once the observed path selects a variant, ordinary point
prediction resumes using the matching journeys.

## Telemetry acceptance

Live telemetry is accepted for ETA and arrival evidence only when its vehicle
identifier matches the selected assignment, its coordinates are valid, and its
GPS timestamp is current. A nonempty but stale, malformed, or mismatched API
status does not feed motion ETA, traffic requests, route learning, or arrival
confirmation and counts toward missing-live-GPS health instead.

Trip metadata is refreshed every ten minutes because the source can change the
assigned vehicle or route for the day. When any assignment, endpoint stop, or
scheduled-time identity changes, the tracker treats it as a hard evidence
boundary: it clears motion and traffic caches and restarts arrival, route-alert,
no-GPS, and arrival-notice confirmation. A near-stop fix from the old vehicle
therefore cannot confirm arrival or trigger a notice for its replacement.

## Route alerts

Once a route has at least five completed journeys, the live monitor can surface
persistent local alerts for:

- a sustained position outside the learned route;
- travel time substantially above the learned range (including current traffic
  when `--traffic-eta` is enabled);
- route progress more than five minutes later than matching historical journeys,
  even when no scheduled stop time or traffic provider is available;
- remaining at the departure anchor beyond its learned window; and
- a dwell substantially longer than normal at a confirmed learned stop.
- no live GPS after three consecutive checks within 30 minutes of the
  scheduled stop time.
- Data-source unavailability after three consecutive retryable failures.

Alerts require multiple fresh GPS fixes and clear only after recovery persists.
`alertCodes` contains all active conditions; `newAlertCodes` contains only
conditions that became active on that sample, making it suitable for a later
notification integration without sending repeated messages. This version
reports alerts in the terminal/JSON. Scheduled collection is silent; local
notifications are available only as an explicit manual CLI opt-in with
`--notify` (and optional `--notify-before`).

## Network resilience in watch mode

In watch mode, network failures, rate limits, and retryable source server errors
do not terminate the collector. The tracker retries at a bounded 10–30 second
interval, safely refreshes or reacquires expired tokens, and remains subject to
`--max-minutes`. Three consecutive failures can activate the local API
availability alert. One-shot commands still return an error immediately so
interactive mistakes are not hidden.

Some sources fail intermittently on the live-position read after a run of
valid responses. A data source decides which of its failures are temporary:
it raises `DataSourceError` with no status (or a retryable one such as 503) for
those, and with a non-retryable status (such as 401 or 403) for a real account
or request problem. Watch mode retries only the retryable ones, so one
temporary response cannot end a route collection. See
[connect-your-portal.md](connect-your-portal.md).

## Run state, exit codes, and the process lease

Scheduled collectors use `--state-file` to maintain an atomic,
coordinate-free run journal. It records only lifecycle times and counts for API
responses, live-GPS responses, logged samples, retries, arrival confirmation,
traffic requests and usable responses, local-notification attempts and
successful deliveries, and exit reason. Its
bounded-run outcomes distinguish startup/API timeout, no
fresh live GPS, fresh tracking without confirmed arrival, ordinary fixed-time
completion, and confirmed arrival. This lets the health check distinguish a job
that has never run from one that ran but did not successfully complete its
route. Startup timeout, no-live-GPS, and unconfirmed-arrival outcomes return
codes 2, 3, and 4 respectively; successful fixed-time or confirmed-arrival runs
return zero. The state file is owner-only and never contains account, student,
route, vehicle, address, or coordinate data. Completed/interrupted/failed run
summaries are archived under `runs/` before the next run replaces the live
state file.

The doctor reports a notification-delivery issue for legacy collectors that
still attempt local alerts and have failed deliveries, so migration and
background permission problems are not silent. Silent scheduled collectors do
not turn historical notification counts into an active issue.
For traffic-enabled collectors, it also reports a degraded traffic state when a
run attempted Google Routes calls but received no usable ETA. These operational
counts do not include coordinates or API-key material.

A collector with `--state-file` also holds a private nonblocking process lease
for its entire run. If another scheduled or manual instance tries to use that
same state path, it exits before changing the run journal, history, or arrival
notice state. This prevents overlapping collectors from duplicating alerts or
interleaving one journey's lifecycle data. Stateful watch jobs also handle
launchd's termination signal: they atomically mark the run `interrupted`,
restore the prior signal handler, release the lease, and exit with code 143
instead of leaving a stale `tracking` journal behind.

A stateful watch job that hits an unexpected error marks the run
`fatal_error`, writes the traceback to its error log, waits 30 seconds, and
starts again in the same process. The restarted run resumes the same journey
and its original deadline from the state file. After five restarts in one
process the error is raised and the job exits non-zero. Ordinary outcomes,
including exit codes 2, 3 and 4, and configuration or sign-in errors never
restart. A curb outlook the journal rejects is logged as `curb outlook not
recorded` and collection continues, because the geofence outlook is already
saved.

## Stalled poll cycles

A watch collector with an error log also keeps `<name>-stalls.log` beside it
(owner-only, kept across runs, rotated to `.1` past 1 MB). A poll cycle is
overdue once it outlasts the polling interval by 90 seconds (120 seconds at the
default interval). While a cycle is overdue, every thread's Python stack is
dumped to the log once per limit, from a C thread that still runs when the main
thread is stuck. When the cycle finally ends, one JSON line records wall time,
CPU time, major page faults, block inputs, context switches, and load average.
Long wall time with little CPU and many major faults means the process was
waiting on the machine (paging), not busy in collector code.

A healthy run leaves the file empty or unchanged, so any new content is worth
reading. The watch only records: it never restarts or interrupts the
collector, because a restart discards journey state and must page the process
back in under the same pressure. It is not a doctor issue and does not affect
deploy health checks. If the log cannot be written, the watch turns itself off
and collection continues.

## CSV locking and file safety

CSV readers take a shared lock and writers take an exclusive lock. This keeps
the history structurally valid if a scheduled collector, the analyzer, and a
manual tracker happen to use the same file at once. Each appended row is flushed
to stable storage before the coordinate-free run journal counts it as logged.
If an interrupted write leaves a final CSV record without its terminating
newline, the next writer discards only that incomplete tail under the same lock
before loading the model or appending another sample. Completed records remain
untouched.
Before reading or writing, the tracker also verifies both the path entry and the
opened descriptor are the same regular file. Symlinks, FIFOs, devices, and
path-swap races are rejected before permissions or route data are changed.
