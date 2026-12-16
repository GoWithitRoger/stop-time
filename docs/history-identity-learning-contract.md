# Identity eligibility for route history

The CSV is raw private evidence. `HistoryModel.from_csv` decides which completed
Journeys may train route baselines; it does not rewrite or discard raw rows.
The provider client and collector record identity evidence, but a fresh source
fix alone does not verify that it belongs to the assigned vehicle.

For a modern row, `identityEvidenceState` must be `matched`. A missing, blank,
unknown, or mismatched value is untrusted. A true or malformed
`quarantined`, `assignmentChanged`, `targetChanged`, or `invalidTelemetry` marker
is also untrusted. Any such row excludes its whole Journey from route learning,
including otherwise matched rows on either side. An explicit journey ID carries
the exclusion across route or target changes; legacy rows use the existing
service-day, route, direction, run, and target grouping. This prevents a bad
middle row from joining two unrelated segments into a completed Journey.

**Legacy compatibility:** older files lack the identity column; older rows in
a migrated CSV can have a blank identity value together with blank journey and
prediction state. They retain their prior learning eligibility, but their
identity is *unverified*, not matched. The CSV has no durable version marker
that can retrospectively prove those vehicles. A row with a journey or
prediction state in a migrated schema and no matched identity fails closed.
If legacy-shaped and explicitly matched rows share one Journey scope, that
Journey is excluded rather than bridging the uncertain segment.
This compatibility policy makes no claim that legacy evidence meets the modern
identity contract. A separate, reviewed migration would be needed to change
its eligibility.

## Integration and reversal

Before installing this behavior, reconcile the installed source and private
CSV schema. Recompute only aggregate
before/after eligibility on the installed data using read-only inputs, then
run the project's synthetic tests. Check
collector GPS health and an exact-scope current ETA separately after release;
a healthy process or successful publisher upload cannot certify a valid ETA.
Rollback replaces the code release through the supported deployment path;
the raw CSV and journal remain untouched. This change adds no provider calls,
configuration, schedule, or data migration.
