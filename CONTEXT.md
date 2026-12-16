# Bus Arrival Intelligence

This context describes how repeated vehicle observations from a data source become a private, route-aware estimate of arrival at one authorized student's stop.

## Language

**Trip Direction**:
The operational direction of a trip: `toSchool` or `fromSchool`. Direction is canonical; morning and afternoon are only common scheduling patterns.
_Avoid_: Morning route, afternoon route

**Journey**:
The ordered observations for one vehicle trip on one service day and in one trip direction.
_Avoid_: Session, trace, run log

**Observation**:
One timestamped vehicle position and its associated trip, GPS-age, distance, traffic, and prediction values.
_Avoid_: Ping, point

**Family Stop**:
The authorized student's pickup or drop-off location that is the prediction target for the selected trip direction.
_Avoid_: Destination, home

**School Anchor**:
The school location associated with the beginning or end of a journey.
_Avoid_: Depot, origin

**Departure Anchor**:
A recurring initial dwell in completed `fromSchool` Journeys that also matches the trip's own origin-stop coordinates. It can represent the School Anchor only when the user's route context supports that interpretation.
_Avoid_: School, official origin

**Learned Stop**:
A recurring dwell cluster observed in multiple journeys at a consistent ordered position before the Family Stop. It is an inference and is not claimed to be an official scheduled stop.
_Avoid_: Bus stop, waypoint

**Evidence State**:
The maturity of a Learned Stop or Route Baseline based on observations from distinct Journeys: insufficient, provisional, or confirmed. Evidence State governs whether an inference may inform predictions or anomalies.
_Avoid_: Confidence score

**Route Variant**:
A distinct ordered path used for the same route, run, and Trip Direction. Predictions must not combine variants until observations establish that their remaining-time behavior is compatible.
_Avoid_: Detour

**Dwell**:
A contiguous period in a Journey during which the vehicle remains inside a small geographic radius long enough to represent a stop rather than ordinary GPS noise.
_Avoid_: Delay, pause

**Route Progress**:
The vehicle's ordered position along the learned Journey pattern, expressed relative to anchors and Learned Stops rather than straight-line distance alone.
_Avoid_: Distance remaining

**Route Progress Delay**:
The signed clock-time difference between the current Observation and matching positions in prior Journeys. Positive values mean the bus reached this route stage later than usual; they do not by themselves identify the cause.
_Avoid_: Traffic delay

**Arrival Event**:
The first credible arrival at the Family Stop, established by proximity plus time or progression evidence rather than one isolated GPS sample.
_Avoid_: Closest point

**Physical Handoff**:
A human-confirmed pickup or drop-off event, with an observed time and any stated
uncertainty. Curb arrival and a bus leaving the geofence do not alone establish
that a particular passenger boarded or alighted. The post-arrival observation
tail supplies separate location evidence for learning curb timing.
_Avoid_: Second arrival, official stop

**Geofence Departure Event**:
The first post-arrival sample that completes two fresh, distinct fixes outside
the Family Stop's 0.2-mile arrival radius. It is an operational proxy for the
bus leaving the geofenced stop, not an official district departure timestamp.
_Avoid_: Official departure, trip completion

**Curb Arrival**:
The bus reaching the physical boarding/alighting location, recorded independently
of the broader Family Stop geofence. Earlier paired observations may support a
provisional geofence-to-curb timing adjustment.

**Forecast Record**:
An immutable estimate and interval issued at a particular time, associated with
its model version, service date, direction, and target event. A later observation
can score it but cannot change what was predicted.

**Service Day**:
A dated calendar decision about expected school transport. Verified no-service
days suppress collection; unknown dates continue collection with uncertainty
visible. Early-release dates require a separate known bus collection start.

**Arrival Prediction**:
An estimated arrival time at the Family Stop accompanied by an uncertainty range and the evidence source used.
_Avoid_: Exact ETA

**Prediction Interval**:
The learned low-to-high range for an Arrival Prediction. Its usefulness is measured by how often held-out observations' actual remaining times fall inside it.
_Avoid_: Guaranteed window

**Journey Backtest**:
A walk-forward model-quality check that predicts each eligible completed Journey using only earlier Journeys from the same route, run, and Trip Direction. This prevents both the Journey being scored and future route knowledge from leaking into its prediction.
_Avoid_: Training accuracy

**Route Baseline**:
The multi-Journey distribution of departure, stop order, dwell duration, segment travel time, and arrival for one Trip Direction.
_Avoid_: Average route

**Route Anomaly**:
A sustained deviation from the Route Baseline, such as late departure, abnormal dwell, off-route travel, or unusual segment time, reported only when evidence is sufficient.
_Avoid_: Delay

**Alert State**:
A Route Anomaly that persisted across enough fresh Observations to cross its evidence gate. An Alert State remains active until recovery also persists.
_Avoid_: Notification, warning ping

**GPS Staleness**:
A telemetry condition in which the most recent vehicle position is too old to support current route or timing conclusions. It is not itself a Route Anomaly.
_Avoid_: Bus stopped

**Service Availability**:
Whether the data source can currently answer requests. Retryable network, rate-limit, and server failures are tracked separately from a valid response that contains no live GPS fix.
_Avoid_: No bus
