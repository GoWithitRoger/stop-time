# Predeparture forecasts

The application emits the outlook; the parent publisher and hosted page only
project that immutable result. No traffic or data-source requests originate in the
publisher, page, or offline forecast service.

The afternoon historical fallback uses prior completed service days matching
route, run, target geographic/time identity, and school origin. Each day counts
once. At least three comparable days are required; a weekday-only cohort needs
five matching weekdays. Arrival is reconstructed from the historical outcome,
not elapsed time from the first logged fix. Observed origin departure requires
an inside/outside transition with no more than a two-minute sampling gap.

The point is the median arrival; the provisional window spans observed arrivals
plus two minutes on either side. This is not calibrated coverage and has no
confidence percentage. Existing conditional traffic estimates take precedence
when supported; historical fallback does not claim to use traffic.

The collector saves owner-only authenticated assignment context on startup and
trip refresh. A separate application service reads that context and local
history, issuing at most once per five minutes into the observation journal.
It caches the actual persisted outlook, preserving ID and original issuance
on retries. The context expires after seven days; no-service and early-release
calendar entries suppress the historical fallback. Missing service calendar
is explicitly unknown; weekend planning is suppressed.

Planning continues through five minutes after the latest observed comparable departure, unless actual departure or other current evidence supersedes it.
Departure, arrival, assignment changes, hard identity problems, terminal or
stale active-collector states veto planning reuse. Forecast expiry is bounded by
that planning cutoff and ten minutes from issuance. Morning planning forecasts
use a separate historical-arrival model with an optional future-traffic
adjustment.
Planning journey records remain separate from actual collector journeys and
are not presented as calibrated evaluation data.

Install after validating on your existing checkout:

    python3 -m stoptime.predeparture_service --install

The LaunchAgent runs the application emitter every minute, with five-minute
issuance gating. The existing parent publisher continues every thirty seconds.
Planning stands down while the live collector runs: if a watch collector
holds that direction's state-file lease, the service issues nothing, and it
checks again just before writing. The lease lasts the whole run, so a slow
collector cycle cannot let a history-only planning forecast replace a newer
live one (an earlier 90-second attempt window could lapse between slow
cycles). A one-shot refresh holds no lease; a prediction attempt in the last
90 seconds still stands planning down for it. The collector covers stale GPS with its own fallback.
Both require the computer to be awake. Context must first be saved by an authenticated
collector using this version. Do not seed it from arbitrary trajectory files.

The afternoon model (`predeparture-history-v3`, or
`predeparture-history-traffic-v3` with traffic; morning planning uses
`predeparture-arrival-v4` and `predeparture-arrival-traffic-v5`) keeps the full
cohort of comparable bus journeys. A direct endpoint Google road probe is compared with direct road
evidence from each eligible prior day: add today's road seconds minus that
day's road seconds to that day's observed bus arrival/remaining time. Days
without a comparable road pair retain their historical value; Google's
`staticDuration` is free-flow time and is never used as a substitute pair
(estimator v5, 2026-10-26). The point is the median of the complete
cohort, so a few road pairs never replace a much larger bus-history sample.
Learned-route and direct-probe selections use the same history-based estimator.
Ordinary route variation does not prevent collecting a direct road comparison;
bus stops and their variability remain represented by actual bus history.

One sample per completed prior day is used. Current comparisons require matched
source location, target, direct request shape, provider, and fresh evidence.
Fixed-origin road probes are eligible only for predeparture comparisons; they
never claim a GPS source. Missing or unsuitable traffic preserves the history
estimate with an explicit exclusion. Provider requests remain inside the
collector's persisted cadence/budget; ordinary ETA emissions reuse the cache.
Raw road evidence is retained separately from projected remaining time.

During observed movement, the provisional interval uses the central empirical
20th–80th percentile of traffic-adjusted remaining estimates, with a 30–60
second buffer (5% of current road time, bounded). This is a typical-range
heuristic, not a calibrated coverage probability. It does not union historical
traffic extremes back into a current-traffic-conditioned interval. The point
estimate is unchanged by this display-range refinement.

## Arrival-event consistency

The historical outcome is entry into the 0.2-mile arrival area, whereas Google
routes to the configured reference coordinate. Center-directed road seconds
must never be treated as a floor on arrival-area entry. The paired adjustment
above compares like-for-like center-directed road requests while preserving the
historical geofence event. With no matched pair, usable historical geofence
estimates remain in use and the unpaired road response is explicitly excluded.

When no usable bus-history estimate exists, the road-only fallback maps the
ordered route's first crossing of the arrival circle using its polyline, and
removes driving plus stop waits beyond that crossing. Time within the crossing
leg is approximated by distance fraction. If geometry is absent, a labeled
radius/distance approximation is used; when even that is unavailable, the
center time remains an explicitly labeled upper proxy. No mapping changes the
raw Google duration, request clocks, or recorded outcome. These estimates do
not establish physical curb or doors-open time.

## Waiting at the preceding stop

While a to-school bus is still within 0.04 miles of the fixed preceding stop
(the planning origin), the current-fix outlooks (`route_traffic_current`,
`route_history_current`) only say "latest fix plus drive". That is the earliest
plausible arrival, and its narrow interval cannot contain an arrival that
follows a long wait at the stop. During such a wait only the high edge is
widened; the point, low edge, status, reason, method, evidence status and model
version are unchanged, and the outlook carries
`intervalState: waiting_at_preceding_stop` plus a `precedingStopWait` object in
`provenance.remainingJourney`.

The rule (`later_departure_p90_plus_drive_p90_v1`) needs at least three prior
days with an observed departure from the stop. The high edge is the larger of
the unwidened high and (90th percentile of prior departure clocks later than the
latest fix) plus (90th percentile of prior departure-to-arrival minutes). When
no prior departure is later than the fix, it uses the fix plus 3 minutes as the
departure. Once the bus leaves the stop's radius, output is exactly the ordinary
current-fix outlook.

Calibration is unaffected because it reads only the point. Local "arrival within
N minutes" notices now wait for the (widened) high edge during a wait.
