# Parent page: developer guide

Code, local preview, tests, architecture and contracts for the Worker behind the
shared arrival page. Operator behavior (what parents see, alert and reminder
rules, publishing, troubleshooting) is in
[docs/parent-page.md](../docs/parent-page.md). Hosting setup, secrets and Worker
deploys are in [CLOUDFLARE.md](CLOUDFLARE.md).

## Code layout

- `worker.mjs`: HTTP routing, authentication and storage orchestration.
- `snapshot.mjs`: the public payload allowlist, validation and reader-state
  projection. Callers import the contract directly; no legacy re-export.
- `push.mjs`: push subscription, enqueue, delivery and revocation.
- `public/`: static assets (`app.js`, `alerts.js`, `reminders.js`, `sw.js`,
  `change-code.*`, `index.html`, styles, manifest). `reminders.js` is the strict
  reminder validator/formatter shared by the page, server and service worker.
- `build.mjs`: esbuild bundle to `dist/server/index.js`, resolving ESM imports and
  embedding static assets.
- `drizzle/`: migrations. `dev.mjs`: local preview. `tests/`: tests and fixtures.

The Worker serves `/api/status`, `/api/session`, `/api/publish`, `/api/push/*`,
`/api/access-reset-link` and `/api/access-reset`.

## Local preview

```sh
node parent_web/dev.mjs      # or: cd parent_web && npm run dev
```

Serves http://127.0.0.1:8788 with the synthetic access code
`synthetic-access-code`, empty in-memory storage and a development publisher
credential that never ships in the hosted Worker. It binds only an in-memory
`BUCKET`, so push (which needs `DB`) is unavailable in preview.
`tests/synthetic_eta.py <ISO time> <case>` produces publisher input from the real
Python Journal/projection path for scenarios such as `passed`, `source_paused`,
`wrong_day`, `no_service`, `cancelled`, `confirmed_arrival`, `missing_traffic`,
`wrong_route`, `hard_identity`, `target_changed` and `insufficient_latest`. Read
the file for the full case list.

## Tests

Use Node 22.13+ (`node:sqlite` is used only for in-memory synthetic tests).

```sh
npm ci
npm run lint          # correctness lint: undefined names, unreachable code, duplicates;
                      # separate Worker/Node/browser/service-worker globals; not type checking
npm test              # node --test tests/*.test.mjs
npm run build
npx playwright install chromium   # once
npm run test:browser  # builds, then Playwright
```

Tests use synthetic keys, endpoints and fake delivery; no real device or push is
involved. Browser tests run the built Worker against migrated in-memory SQLite
through a D1-compatible binding, with publisher input from the Python projection
of synthetic fixtures; Chromium signs in, renders the estimate, and exercises
signout, delayed responses and a narrow viewport. Set
`PLAYWRIGHT_CHROMIUM_EXECUTABLE` to use a preinstalled Chromium (it must be
allowed local sockets). The D1 shim validates SQL and application contracts, not
the Cloudflare runtime or push delivery; provider ingestion and estimation have
separate Python tests.

## Architecture

- Storage: one replaceable latest snapshot (R2 `BUCKET` by default; D1 when
  `SNAPSHOT_STORAGE="d1"`) plus D1 `DB` for access, push devices, preferences,
  events and deliveries. Runtime SQL is prepared statements only; Drizzle is
  dev-only.
- The status page polls every 30 seconds. The service worker has no fetch/cache
  handler: this is an installable PWA, not an offline arrival-data cache.
- Reloading gets updated assets, and returning to the foreground requests a
  service-worker update. There is no forced reload, so an unsaved settings form or
  entered code is never discarded. An older installed worker that gets an
  unfamiliar reminder kind shows its neutral fallback until it updates.

### Migrations

Applied in order: `0000_push_alerts.sql`, `0001_viewer_access_reset.sql`,
`0002_scheduled_reminders.sql` (two constant-zero preference columns and nullable
ETA event metadata; no change to keys, codes or opt-ins) and
`0003_latest_snapshot.sql` (one private table, used only by the optional D1
snapshot backend) and `0004_setup_enrollment.sql` (one singleton table for the
one-time account setup). Deployed migrations are immutable: append new ones, and when
changing schema run `npx drizzle-kit generate --name <change>`. Applying them to a
database is covered in [CLOUDFLARE.md](CLOUDFLARE.md).

### Push keys

With `PUSH_ENABLED=true`, the first successfully authenticated `/api/publish`
creates one P-256 signing key in the private server-only `push_keys` D1 row. Only
that route can initialize it; concurrent initialization keeps one row. The private
PKCS8 key goes straight to D1, is never returned by an API, logged or sent to a
browser, and signed-in config requests select only the public key. D1 is
encrypted at rest but trusted database administrators retain access; this is not
a hardware-backed vault. Do not expose the private tables through any admin UI.
`PUSH_ENABLED` missing/false leaves push unavailable without affecting ETA;
D1/migration failure returns a recoverable unavailable response.

## Publisher contract

Snapshot-only bodies still receive HTTP 204. Bodies with events use:

```json
{
  "snapshot": "the existing schemaVersion=1 object",
  "events": [
    {
      "id": "64 lowercase hexadecimal opaque SHA256 characters",
      "kind": "afternoon_school_departure",
      "observedAt": "UTC ISO source observation timestamp",
      "expiresAt": "UTC ISO, at most 300 seconds after observedAt (120 for reminder events)"
    }
  ]
}
```

- Upload limit 8 KiB. Maximum five events per envelope; unknown fields, duplicate
  IDs, overlong TTLs, and observations over ten seconds in the future are
  rejected. Events must match an available kind.
- An ETA-bearing trip may include optional `trafficCheckedAt`, the original
  sanitized UTC provider fetch time, only when traffic was actually used; it
  qualifies older traffic in the freshness line.
- The snapshot may contain `alertAvailability` with boolean keys
  `afternoon_school_departure`, `morning_previous_stop_arrival` and
  `morning_previous_stop_departure`; a newer publisher adds
  `morning_scheduled_reminder` and `afternoon_scheduled_reminder` (five keys).
  Three-key publishers remain valid; absent reminder flags mean unavailable.
- The three source events keep the exact four-field schema. A reminder event adds
  exactly one `eta` object: `state`, `basis`, `updatedAt`, `expiresAt`, `arrival`,
  `assumedDepartureAt`. The app copies it from its canonical snapshot projection.
  Reminder `observedAt` is the scheduled timestamp; the captured forecast
  timestamps stay unchanged even if the first heartbeat is later.
- ETA states are `live`, `conditional`, `preliminary`, `unavailable`, with their
  canonical basis pairs. Arrival is null or exactly `pointAt`, `lowAt`, `highAt`,
  `target` (`near_stop`) and boolean `provisional`; bounds are paired and
  ordered. An unavailable forecast has basis `none` and null
  clocks/arrival/assumption.
- Server and service-worker checks reject unknown fields, invalid timestamps, bad
  state/basis pairs, out-of-range clocks, unpaired or reversed windows, and
  overly old or future captures. Preliminary updates may be up to 600 seconds old
  if the canonical forecast is unexpired. A late heartbeat may generate the
  forecast up to 120 seconds after the scheduled timestamp; expiry is bounded to
  validated `updatedAt` plus 600 seconds. Original ETA expiry is checked again at
  send and display, so a reminder delivered with an expired forecast shows only
  honest unavailable wording.
- Preferences: both reminder preferences default false when an old device or
  three-field browser enrolls. A three-field save updates only the original
  choices and keeps existing reminder selections. New browsers handle an old
  three-key server config without sending unsupported additions, and new
  reminders stay disabled until the app advertises both capabilities.
- Response: HTTP 200 `{ "acceptedEventIds": [...] }` acknowledges durable server
  receipt, not device delivery. Expired valid IDs are acknowledged and discarded.
  Missing push configuration acknowledges no new IDs, so the publisher retries
  until its own expiry. IDs must stay identical across retries. A durably accepted
  event is copied only to subscriptions that had opted in for that kind at the
  observation time; saving choices resets the device's opt-in epoch, so a
  re-enrollment cannot receive an older queued event. Later ordinary snapshot
  publishes drain pending deliveries even when the event outbox is empty.

## Delivery and revocation

A unique event/device ledger and atomic 15-second claim lease prevent concurrent
fan-out duplicates. Success is recorded after the push service accepts the
request. Transient failures retry on a later publisher invocation, at most three
attempts, at least fifteen seconds apart, only before expiry. HTTP 404/410 removes
the endpoint and its deliveries; permanent client errors stop retrying. Up to 128
devices enroll; up to 64 pending deliveries drain per publish, six at a time with
a two-second network timeout. `PUSH_DELIVERY_BATCH_SIZE` (integer string 1-64;
absent means 64, invalid means 4) lowers the drain; see
[CLOUDFLARE.md](CLOUDFLARE.md) for the value to use on Cloudflare Free. Delivery
is not exactly-once: a lost HTTP acknowledgment can cause a duplicate.

Payloads use RFC 8291 `aes128gcm` encryption and RFC 8292 VAPID through Web
Crypto, with no runtime dependency, and a TTL no longer than the remaining
event window (at most 300 seconds, 120 for reminders). Duplicates share a notification tag and
`renotify:false`. Safari requires a visible notification per push, so a rare
already-expired message shows a neutral expired-alert notice, and malformed
payloads get a fixed safe notice. Notification clicks always open the site root,
never a payload URL.

## Change-code link

The parent page has no owner controls. The trusted publisher may send
`POST /api/access-reset-link` with its publisher bearer; success returns only
`{ "url": "...", "expiresAt": "..." }` with the URL `/change-code#<one-use-token>`.
Issue one only when the owner asks, and send it privately to the owner.

The server generates a 32-byte random token and stores only its SHA-256 hash in
the singleton access row. A new issuance replaces the prior token; each expires 20
minutes after issuance. Issuing or visiting the link changes nothing. The isolated
form strips the fragment from history, keeps the token only in memory, has
matching `Bus arrival` username metadata and two empty `new-password` fields, and
discloses before submit that everyone will be signed out and must re-enable
alerts. The owner enters and confirms 16-256 characters; case and spaces are kept,
with no composition rules. No assistant should fill or submit these fields.

Only the final same-origin JSON `POST /api/access-reset` changes the code. It
validates a matching unexpired token before comparing codes, then a guarded D1
transaction deletes all enrolled devices (cascading pending deliveries) and saves
only the new hash while consuming the token. Mismatch, unchanged code, invalid
input, expiry and storage rollback do not consume a valid link; replay or
concurrent use returns `invalid_link`. Database failure fails closed rather than
restoring an old deployment hash. A reload loses the in-memory token; reopen the
link if it is still valid.

Sessions and devices use the active code hash as their generation. Until a reset,
`ACCESS_CODE_HASH` is the fallback; afterward the server-only
`viewer_access.code_hash` is authoritative and changing the original fallback does
not replace it. The signing key is unchanged. Push SQL reads the generation at
execution time and again just before sending, so stale publisher work cannot
restore old opt-ins or delete new ones. Already accepted push-service messages
cannot be recalled; their short TTL bounds the window. The first deployment of
generation checking requires one new sign-in for old cookies.

## Account setup link

The trusted publisher may send `POST /api/setup-link` with its bearer and
`{ "publicKey": "<base64 SPKI>" }` (RSA-OAEP, SHA-256, modulus of at least 3072
bits). Success returns `{ "url": "...", "expiresAt": "..." }` with the URL
`/setup#<one-use-token>`; the link lasts 24 hours and replaces any earlier one.
The token is 32 random bytes and only its SHA-256 hash is stored, in the
singleton `setup_enrollment` row.

The `/setup` page (`setup.html`, `setup.js`, no viewer session needed) reads the
token from the fragment, strips it from history, fetches the public key and
encrypts `{"v":1,"email","password","student"}` in the browser (at most 446
bytes). The Worker stores only ciphertext, never holds the private key, and
cannot decrypt. Routes, all `POST` JSON: `/api/setup/key`, `/api/setup/submit`
and `/api/setup/status` (Origin check plus token); `/api/setup/claim` and
`/api/setup/result` (publisher bearer). Statuses are `waiting`, `submitted`,
`checking`, `connected` and the failures `wrong_login`, `no_approved_student`,
`student_not_matched`, `try_later`. Five submissions are allowed per link. Claim
returns the ciphertext once and nulls it in the same guarded update; a
`checking` row older than five minutes counts as `try_later`; expired rows lose
their ciphertext on any access; `connected` blocks `key` and `submit` but
`status` keeps answering until expiry. The collector side is
`python3 -m stoptime.enroll`; see "Set up a household with a setup link" in
[docs/parent-page.md](../docs/parent-page.md).

## Security properties

- Sign-in: shared code of at least 16 characters (random viewer code has 80 bits
  of entropy), compared in constant time against `ACCESS_CODE_HASH`. Success sets
  a signed `__Host-arrival` cookie: HttpOnly, Secure, SameSite=Strict, seven days.
  Failed attempts are bounded per Worker instance (five failures block for ten
  minutes). `/api/status` without a valid cookie is 401. No code or token is ever
  in a URL, log, echo or browser storage.
- Updates require the independent `PUBLISH_SECRET` bearer; the viewer code cannot
  publish. The Worker validates the exact snapshot schema and rejects extra
  fields.
- Every response, including static assets, sends `Cache-Control: no-store`
  (`securityHeaders` in `worker.mjs`). Shell and API
  responses send `X-Robots-Tag: noindex, nofollow, noarchive` (a deterrent, not
  authorization) and `Referrer-Policy: same-origin` so native same-origin login
  forms keep their Origin header. The change-code page keeps its own `no-referrer`
  policy; no third-party assets are used.
- Outgoing push requests forbid redirects and accept only strict HTTPS Apple and
  Google push hosts. Subscriber endpoints are never listed to clients.
