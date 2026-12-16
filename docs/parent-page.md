# Shared arrival page

Operator guide for the shared, read-only parent page and its optional per-device
web-push alerts. Developers: see [parent_web/README.md](../parent_web/README.md)
for code, local preview, tests, the Worker, migrations and the publisher
contract. First-time hosting and Worker deploys: see
[parent_web/CLOUDFLARE.md](../parent_web/CLOUDFLARE.md).

The page uses the same emitted journal outlooks as `--current-eta`. It never
calculates an ETA, reads the data source, reads CSV trajectories, or enables traffic.
The owner dashboard and its observation controls remain private.

## What parents see

- Estimated arrival for the selected direction: a point clock and a window, the
  original update time, and the evidence used. Historical or assumed-departure
  forecasts are labeled "Preliminary estimate"; conditional windows always label
  departure as unconfirmed.
- "Last estimate" when updates pause or evidence ages: the page keeps the original
  issue time, arrival point and range for the same exact trip and service day.
  A passed prediction says arrival is unconfirmed; the page never asserts arrival
  from the clock alone and never moves an ETA forward.
- Arrived, no service, a changed assignment/target and a new service day remain
  authoritative over a retained estimate.
- Only a verified calendar decision can display no service. Missing data never
  means no school, no service, or no bus, and schedules are never shown as
  estimates.
- Arrived requires a completed run with a matching, corrected and adjudicated
  near-stop arrival outcome; it does not confirm a passenger pickup or drop-off.
  Timing allowances have not yet been checked against the next live trip.
- A failed refresh keeps the last estimate with its original clocks and shows
  "Reconnecting" until one succeeds; browser clocks still expire it. The page
  refreshes itself every 30 seconds.

## Access

Parents sign in with a shared viewer code (seven-day session); it is a group
credential, not individual identity verification.
Retrieve the code from `parent-access-code.local.txt` and share it separately
from the URL. No code or token belongs in a URL. To change the code, use the
private one-use link described in
[parent_web/README.md](../parent_web/README.md#change-code-link).

## What is published

The Python publisher emits a literal allowlist: arrival clocks/window, coarse
state, original update clock, hypothetical departure clock when applicable, and
enum values describing the evidence used. Optional notification events contain
only an opaque event ID, a generic event kind, the source/scheduled clock and a
short expiry; the two fixed-time reminders also carry the same allowlisted ETA
fields the page uses. No child, school, city, address, coordinates, map,
vehicle/route identifier, journey/assignment hash, arbitrary provider text or
history is published. Field-level schema and validation:
[parent_web/README.md](../parent_web/README.md#publisher-contract).

## Freshness

Each direction requires today's verified exact identity. A current run heartbeat
expires after 90 seconds. The read-only journal applies its existing evidence,
identity and lifecycle gates; the parent projection further caps current position
evidence at 180 seconds, the collector's own fresh-fix limit, and issued
estimates at 180 seconds (600 seconds for preliminary or forecast-age
estimates), so a slow provider feed the collector still accepts cannot by
itself turn a fresh estimate into "Last estimate". Expiry clocks derive from the original
evidence, never upload time. The Worker clears estimates if uploads stop for 90
seconds, evidence expires, or the service day changes.

Refresh timing keeps an estimate from lapsing between updates. The collector
requests Google traffic one poll before the response reaches its age limit
(about every 145 seconds at the 180-second `leg-traffic-v1` interval), and
planning, which reaches traffic once per five-minute slot, stamps its forecast
valid until the next slot. The publisher labels each estimate by its own
evidence limit, but the published `expiresAt` adds 60 seconds, one publish plus
one page refresh, so a replacement that arrived on time is not shown as "Last
estimate" while it is in transit. The allowance never extends a validity
window, provider departure, arrival edge, or the 600-second issue horizon.
These values live together in `stoptime/forecasting.py`. A retryable data-source
request failure is treated as a missing fix rather than adverse evidence, so it
keeps the last estimate instead of falling back to the schedule.

## Publishing

The hosted page and snapshot survive an offline computer, but fresh data depends on
your collectors. The publisher
starts at login through its own KeepAlive LaunchAgent (macOS), reads every 30 seconds, and
makes no additional data-source or Google requests. It relays the collector's
already-emitted sanitized notification events and writes only their local
delivery-acknowledgment metadata. It does not wake the computer or change
sleep/network/security settings.

```sh
python3 -m stoptime.parent                                            # print safe local projection
python3 -m stoptime.parent --publish-config parent-publish.local.json # publish once
python3 -m stoptime.parent --publish-config parent-publish.local.json --install  # install LaunchAgent
```

Install only after hosted publishing has been verified. The publisher
configuration has exactly `endpoint` and `publisherSecret` keys and mode 0600. It
refuses redirects, sends only to its locally configured HTTPS endpoint, and logs
no HTTP failures or request details. Other hosts are denied unless allowed as
described in [CLOUDFLARE.md](../parent_web/CLOUDFLARE.md#exact-origin-trust-and-cutover).

The collector and projector use Python's standard library (3.9+) and SQLite.
The host uses macOS Keychain, LaunchAgents and bounded `caffeinate` sleep
protection; it must stay powered, awake, connected and logged in. Run exactly
one publisher: a second host publishing to the same Worker overwrites live
snapshots.

A Linux/Home Assistant host would need a supported Python process/container,
durable private storage, a supervisor, HTTPS connectivity, and a separately
approved secure credential store replacing macOS Keychain; passwords must not move
into configuration, environment variables, command arguments or logs.

## Set up a household with a setup link

A setup link lets a parent type their portal login into a web page once, without
sending a password through chat or email. The login is encrypted in the parent's
browser and only your collector computer can decrypt it. This is for setting up
another household's collector; for your own, saving the password with the
command line is simpler.

You need a hosted family page (see [CLOUDFLARE.md](../parent_web/CLOUDFLARE.md))
with the latest migrations applied, a publisher configuration file
(`parent-publish.local.json`), a data source that can sign in
([Connect your portal](connect-your-portal.md)), and `openssl`.

1. Create the link on the collector computer. The state folder must be owner-only
   and outside the code folder.

   ```sh
   python3 -m stoptime.enroll --publish-config parent-publish.local.json --state-dir ~/stoptime-enrollment --issue
   ```

   This makes a 4096-bit key pair, keeps the private key in the state folder and
   writes the link to `enrollment-link.txt` there. It prints no token. The link
   lasts 24 hours and allows five tries. Issuing a new one replaces the old
   link; add `--replace` if an earlier link has not expired.
2. Send the link to the parent yourself, privately. Anyone who has it can submit
   a login until it expires.
3. Start the watcher. It asks the page every 15 seconds whether the parent has
   submitted, decrypts the login and checks it by signing in through your data
   source (`--data-source module:Class`, or the configured one).

   ```sh
   python3 -m stoptime.enroll --publish-config parent-publish.local.json --state-dir ~/stoptime-enrollment \
     --watch --password-file ~/stoptime-credentials/password
   ```

4. The parent opens the link, enters the portal email, password and, if the
   account has more than one student, the child's first name, and presses
   Connect. The page shows one of: connected, the login was not accepted, the
   account has no student with access, the name matched no student or several,
   or a temporary problem. A service outage is reported as a temporary problem,
   not as a wrong password. After a failure the parent can try again until the
   five tries are used.
5. On success the watcher writes the password to the owner-only file you named,
   writes the email and a student selector to `enrollment-result.json`, deletes
   the private key and tells the page it is connected. Use that email,
   selector and password file with `--email`, `--student` and `--password-file`
   when you list trips and watch a trip (see
   [running without macOS](running-without-macos.md) for scheduling with a
   password file). `--install-collectors` on macOS reads the password from the
   Keychain and does not accept a password file, and nothing here copies the file
   into the Keychain. `--status` prints the local state at any time.

The hosting service stores only the encrypted bytes. No password is printed,
logged or put in a URL. If the link expires, the watcher deletes the private key
and exits with code 3; issue a new link. Exit code 4 from `--issue` means an
unexpired link already exists.

Without a real portal you can try the whole flow against the built-in simulated
source (`--data-source demo`): it accepts the login `parent@example.com` with the
password `demo-password` and refuses any other.

## Alerts

Each device opts in separately; preferences start off and are stored per device.
Parents open Alerts, check the alert types they want, and tap "Enable on this
device"; the permission prompt appears inside that tap. There is no automatic
enrollment. iPhone/iPad needs iOS/iPadOS 16.4+, Add to Home Screen, and opening
that app; Android Chrome uses standard Web Push; only Apple and Google push
endpoints are supported. "Test notification" uses the real delivery path (one per
device per minute), and "Turn off" unsubscribes locally even if the site cannot
remove the saved subscription immediately. Signing out alone does not
unsubscribe, and a parent must sign in and enable again after a code change.

No alert includes names, identifiers, addresses or coordinates. The page never
derives an alert from an ETA, guessed route order, or location; an ETA or
schedule never manufactures an arrival or departure notification. Morning
checkboxes stay disabled until the app publishes verified capability flags. Alerts
are not guaranteed: provider updates, weak coverage, a sleeping collector, or
phone/OS/network delivery can delay or prevent them, and a lost acknowledgment
can cause a duplicate. Website permission and preferences are independent of the
local Mac alerts.

### Observed-position alerts

The collector owns event detection in `stoptime/anchor_events.py`. Its small restart
cursor and event outbox are two additional tables in the private
`observations.sqlite3`; canonical ETA/arrival outcome tables are unchanged. Cursor
and event insertion are atomic. Event content is immutable; only delivery
acknowledgment metadata changes. Each exact service day, direction, journey,
assignment and configured anchor has a stable opaque event ID per transition. A
new assignment/anchor replaces the active scope, so pending events and inside
evidence from the previous assignment cannot leak into the replacement run. Only
the owning watch collector advances transitions; a one-shot ETA request cannot
reset its cursor or send an alert.

The afternoon anchor is the authenticated `from_school` pickup origin. The
student-target departure detector is unrelated and never supplies a school
notification. The school detector witnesses a fix within 0.06 miles of that
origin and then requires two distinct fixes outside 0.10 miles. Morning entry and
exit use 0.03/0.06 mile hysteresis around the verified preceding stop. Only
matched fresh provider fixes, no more than 90 seconds old and monotonically newer
than the last accepted source fix, advance either detector. Missing, stale,
invalid, quarantined or mismatched telemetry, and source gaps over 90 seconds,
break boundary-crossing continuity. Merely starting outside an anchor cannot
establish that the bus departed it.

Entry requires distinct outside-then-inside fixes, or two inside fixes when
collection starts at the anchor. A short initial visit with one inside fix can be
confirmed by two subsequent outside fixes; its arrival source clock remains the
witnessed inside fix. A visit missed entirely between provider updates
cannot produce an event. These are observed geofence transitions, not proof of
door opening or a child's boarding.

At normal 30-second polling, departure confirmation takes roughly 30-60 seconds
after crossing the exit radius, then the publisher can add up to 30 seconds,
before network/OS delivery. Morning entry from a witnessed approach can be seen
on the first inside fix; a start-at-stop or short visit needs subsequent distinct
fixes. The event clock is the first directly witnessed inside/outside source fix,
never the confirmation, publisher or receipt time. Every event expires 300
seconds after that source clock, long enough to outlive a slow provider feed
whose fixes arrive up to 180 seconds old; publishing cannot renew it or replay a late
arrival. The publisher retries the same pending IDs every 30 seconds until a
durable backend acknowledgment or expiry; the backend owns per-device
retry/deduplication after acknowledgment. The publisher never rebuilds
transitions from snapshots, trajectory files or ETA state.

### Morning predecessor

The morning `to_school` opposite endpoint is the later school drop-off, so it is
never a morning predecessor. The earliest learned dwell is not necessarily the
immediately preceding scheduled pickup either. Morning choices remain unavailable
until a private exact scoped route entry positively confirms the immediate
predecessor.

Reuse the optional owner-only `--route-plan` file described in
the `--route-plan` option (`python3 -m stoptime --help`). The matched morning
entry must supply its explicit ordered `origin` and/or `stops`, an explicit
`stops` list (including an empty list for a direct origin-to-target segment), and
an `alerts` object with `previousStopId` naming the final explicit origin/stop and
`immediatelyPrecedesTarget: true`. The route/run/trip and exact student target
coordinates/time must match the authenticated assignment. The selected
predecessor must be distinct from the student target. Duplicate or ambiguous stop
IDs, a missing ordered list, an earlier stop ID, or a false/missing adjacency
confirmation leave both morning choices unavailable. These alert fields are not
used by the ETA model.

Options describe configured capability, not whether the collector is running, and
survive the service-day boundary while the existing authenticated prediction
context remains within its seven-day validity and matches the latest known
assignment. If the morning prediction context has not been introduced yet, a
verified private predecessor can instead bind configuration readiness to a recent
existing morning run: add `alerts.assignmentTargetHash` only after checking that
the run's exact journey/route/run/target evidence matches the private entry. It
must equal the existing morning run's assignment hash, and that run must have a
successful API clock within seven days. The stored marker means configured
readiness only, with no invented authentication/verification clock, GPS fix,
arrival, departure or prediction context. Changed assignment, expired evidence,
missing adjacency confirmation or ambiguous configuration fails closed. This lets
parents enable an option before its next collector starts; actual transition
events still require the live detector's exact scope and matched fresh identity.

To initialize capability from saved private context without authenticating,
making provider requests, supplying a fake fix, or emitting a transition:

```sh
python3 -m stoptime.anchor_events --data-dir "$HOME/.local/share/stop-time" \
  --route-plan route-plan.local.json
```

Omit `--route-plan` if none is configured. The command prints only the three
capability booleans. It preserves an active exact-assignment/anchor cursor; a
changed configuration initializes an empty cursor that the next collector binds to
its real journey. It does not install or restart processes. The publisher's next
ordinary update relays the flags.

### Fixed-time pickup reminders

Each device can separately opt into "Morning pickup reminder" and "Afternoon
pickup reminder" (for example, 7:15 AM and 4:00 PM, twenty minutes before a
household's usual morning and afternoon stop times). Both start off. The fire
times live in the `reminders` entry of `household.local.json` (read by
`stoptime.reminders.schedule()`). They are fixed clocks in the household time
zone, including daylight-saving changes; they are not an ETA threshold and do not move when a
forecast changes. The observed alerts above keep their independent behavior.

`stoptime/reminders.py` is called at the end of the existing
`stoptime.predeparture_service.emit()` pass, after ordinary forecasts, on its
60-second heartbeat. No additional scheduler, polling process, data-source request or
Google request is introduced. It reads the same current exact-scope journal
projection as the page, including its evidence and freshness gates, and never
selects an old traffic estimate over the current canonical outlook or calculates
an ETA from the schedule. Each reminder shows the app's ETA/window, its
location/history/traffic basis and update time. A still-current historical prior
keeps its preliminary label and original issuance clock; conditional output keeps
its assumed departure. Missing or expired eligible output produces an honest
"No current ETA is available" reminder; the website never extrapolates one.

Skipped: known no-service days; confirmed-arrived directions; unknown weekend
dates (an explicit normal/early-release weekend calendar entry can enable
service); and, for the afternoon, known early-release days even if that trip's
arrival was not observed (the morning reminder remains applicable). A collector
that stops without confirming arrival can still produce an unavailable reminder.
Collection start overrides do not shift the clocks. The app does not infer weekday
holidays, so keep verified no-service dates in the private service calendar.

The first heartbeat within 90 seconds of the scheduled clock persists a single
immutable capture in the private journal. Its opaque ID is stable per local
date/direction, and its expiry is exactly 120 seconds after the scheduled clock,
not the heartbeat, upload or delivery. Later wakeups do not catch up, and restarts
do not recompute or repeat that day's capture.

Reminder readiness survives sleep and brief outages: a previously seen scheduler
stays available for opt-in for seven days. That flag does not claim live data or
timely delivery. The host must be awake, online, and running the
forecast service and publisher at these clocks. Reminders are not guaranteed
pickup alarms.

Rollout order: the hosted site accepts both the old three-key and the new
five-key capability/preference shapes, so deploy the compatible site before the
app update.

## Troubleshooting

- "Live updates are paused right now" or "have stopped": the
  collector is failing or stalled; check its LaunchAgents with `--doctor`.
- "Reconnecting": the browser could not refresh and is retrying; the last
  estimate stays with its original clocks.
- Snapshot flips or looks older than the live collector: confirm no second host
  publishes to the same Worker.
- An alert option is disabled: the app has not published its capability flag
  (morning: no confirmed predecessor).
- No reminder arrived: check the skip rules and 90-second window above, and that
  the Mac was awake with the publisher running at the scheduled clock.
