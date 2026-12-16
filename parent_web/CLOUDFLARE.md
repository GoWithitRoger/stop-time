# Hosting and deploying the parent page

One-time hosting setup, secrets and Worker deploys. Code, tests, migration
contents and the push/publisher contract are in [README.md](README.md); operator
behavior is in [docs/parent-page.md](../docs/parent-page.md).

## Current hosting

The page runs as the Cloudflare Worker `bus-arrival` at
`https://<your-worker>.workers.dev`, with only the `DB` D1 binding
(`SNAPSHOT_STORAGE="d1"`, no R2). Your collector host publishes there; the
Worker's origin must be listed in `publishOrigins` in `household.local.json`.

Runtime secrets (`ACCESS_CODE_HASH`, `PUBLISH_SECRET`) live in the Worker's
settings, never in source; keep existing values when redeploying. Push needs
`PUSH_ENABLED=true` and `PUSH_SUBJECT=https://<your-worker>.workers.dev/`;
no VAPID secret is created or uploaded ([Push keys](README.md#push-keys)).

### Redeploying code

Deploy from a clean `main` after `npm test` passes, outside your collection
windows. When a collector release adds or changes snapshot fields, deploy this
Worker first: the Worker accepts older snapshots, but an older Worker rejects
unknown fields, which stops every upload.

```sh
npx wrangler deploy --config wrangler.cloudflare.local.jsonc
```

Then confirm the live `/styles.css`, `/app.js` and `/index.html` match
`public/`, `/api/status` returns 401 unauthenticated, and the collector host's
`parent-publisher-state.json` shows an accepted upload after the deploy.

The rest of this page is the setup record for that account and Worker. Use it
to rebuild the Worker or move it to a new origin.

## Owner-controlled Cloudflare account

## Before changing anything

1. Verify the account, Workers plan, available resources and exact `workers.dev`
   hostname through the owner's authorized account. Do not guess IDs or hosts.
2. Confirm credential/OAuth grants and secret provisioning through the secure
   flow. Never paste credentials into chat, source control or command arguments.
3. This Cloudflare profile uses Workers Free and D1 only. It requires no R2
   bucket or R2 subscription; do not enable R2 or upgrade a plan for this pilot.
   D1 already stores access and push state, and now also stores the small latest
   sanitized snapshot. No DNS changes are needed for a `workers.dev` pilot.
4. Keep the old site and publisher configuration recoverable. Do not switch the
   installed collector before the new server passes the checks below.

## Separate deployment configuration

Copy `wrangler.cloudflare.example.jsonc` to the ignored
`wrangler.cloudflare.local.jsonc`. Replace each `REPLACE_*` value with the
verified Worker, account and D1 database identifiers.
The example is deliberately not deployable as supplied. It contains no secrets.
Keep this config separate from Sites' `.openai/hosting.json`.

The existing build bundles the public files into `dist/server/index.js`.
Deploy that Worker directly; adding a separate assets directory would bypass
its headers unless routing is deliberately reworked. No static-asset binding,
new runtime dependencies, cron, queue, R2 bucket, or AI integration is required.
`SNAPSHOT_STORAGE="d1"` selects the optional database snapshot table. The absent
setting continues to use R2, so existing Sites behavior is unchanged. Unknown
settings or missing bindings/migrations never silently switch storage backends.

Create only the approved resources. For a fresh D1 database, configure
`migrations_dir: "drizzle"`, inspect the pending migrations, then apply all five
in order (contents: [README.md](README.md#migrations)) with the explicitly selected config and remote database:

```sh
npx wrangler d1 migrations list DB --remote --config wrangler.cloudflare.local.jsonc
npx wrangler d1 migrations apply DB --remote --config wrangler.cloudflare.local.jsonc
```

The D1 snapshot is validated through the same path as R2, and a guarded upsert
prevents an older concurrent publication from overwriting a newer one.
Do not apply fresh-schema migrations to an unrelated or existing production DB.

Required runtime secrets are `PUBLISH_SECRET` and `ACCESS_CODE_HASH`. Provision
through the approved secure flow; neither belongs in Wrangler vars or a tracked
file. A reset may have made `viewer_access.code_hash` authoritative on the old
site, so copying the old deployment fallback can restore an obsolete code.
Decide explicitly whether to preserve the active code using a secure migration
or have the owner establish a new one. Do not export the whole database: old
push subscriptions, reset tokens and signing keys are not needed on a new origin.
A new publisher credential must be installed securely on both server and relay.

Start with `PUSH_ENABLED=false`. Set `PUSH_SUBJECT` to the exact verified HTTPS
origin followed by `/`. Keep `PUSH_DELIVERY_BATCH_SIZE="4"` on Free.
Enable push only after initialization and new-origin enrollment are approved.
The first authenticated publication with push enabled generates the server-side
VAPID key in the new D1 DB ([Push keys](README.md#push-keys)).

## Exact-origin trust and cutover

`stoptime/parent.py` (publisher behavior: [docs/parent-page.md](../docs/parent-page.md#publishing)) accepts only origins listed in
`publishOrigins` in `household.local.json`. To move hosts, add only the verified
new origin, without a path or trailing slash; never permit all of `workers.dev`
or accept a trust declaration from the credential file or provider data.
The endpoint must still be `/api/publish`, with no userinfo, query, fragment,
non-HTTPS scheme or nonstandard port. Redirects remain forbidden.

After verification, update the installed owner's mode-0600 publisher file
through the secure flow. Do not run a second independent collector or make
extra provider requests for migration. If a short parallel publish is desired,
plan event acknowledgement and duplicate-alert effects before implementing it;
the relay uses one endpoint and one acknowledgement outbox.

Changing the origin requires users to sign in again. Browser cookies, PWA
installation, service workers and push permissions are origin-scoped. Each
parent must explicitly opt into alerts on the new site. Do not copy old device
subscriptions or enroll them automatically. Old site users will see its last
estimate become stale after cutover unless a separately approved bridge exists.

## Runtime checks before announcing readiness

Run `npm test`, `npm run build`, and the relevant Python publisher tests.
Then verify the deployed candidate on the actual account:

- Unauthenticated status is 401; login uses a Secure, HttpOnly, SameSite cookie
- Root, login, API and service-worker responses retain no-store/security headers
- All D1 tables and columns exist; the deployment has no R2 binding/subscription
- An approved synthetic authenticated publish is acknowledged and readable after
  sign-in; invalid, out-of-order and unauthorized publishes remain rejected
- A real canonical collector publish arrives at the new origin without changing
  timestamps, ETA projections, privacy filtering, outbox or provider polling
- With explicit parent opt-in, a test notification works and opt-out works
- A five-event publish and subsequent empty-event publishes drain the queue
  within its existing 120-second TTL; rejected or expired sends stay safe
- Inspect deployed CPU, request and D1 usage/errors under realistic volume

The bounded batch protects a worst-case synthetic publication budget: at most 21
D1 statements for access/key initialization, cleanup, five new events and pending
selection, plus five per delivered notification. Four deliveries give 41, D1
snapshot read/write add two (43), plus four outbound pushes: 47 operations, under
50. The R2 profile uses 41 D1 statements, two R2 operations and four pushes. This
budget is an in-memory regression test, not a measurement of Cloudflare's
runtime.

Cloudflare Free currently lists 100,000 Worker requests/day, 10 ms CPU/request and
50 D1 queries/invocation. Web Push encryption/signing CPU usage remains
unverified, and a smaller batch can delay larger recipient groups beyond the
event TTL: measure the intended device and event counts. Do not promise reliable
delivery for 128 devices on the four-delivery profile.

This profile avoids R2 billing entirely. Check that the account remains on
Workers Free and within the current D1/request/storage quotas. Each publication
writes the small snapshot row, and each signed-in status poll reads it plus
access state. Promise no unlimited capacity, quota-failure immunity or zero cost; no paid
upgrade is authorized by this guide.

If checks fail, keep or restore the original endpoint and investigate before
sharing a replacement URL. Do not delete the existing site, database or bucket.

Official references (checked 2026-10-02):
- [Wrangler configuration](https://developers.cloudflare.com/workers/wrangler/configuration/)
- [D1 migration commands](https://developers.cloudflare.com/d1/wrangler-commands/)
- [Workers limits](https://developers.cloudflare.com/workers/platform/limits/)
- [D1 limits](https://developers.cloudflare.com/d1/platform/limits/)
- [D1 pricing](https://developers.cloudflare.com/d1/platform/pricing/)
