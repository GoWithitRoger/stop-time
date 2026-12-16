// One-command demo: local Worker, synthetic data, healthy trip, refreshed every 30 s.
// Usage: npm run demo [-- --scenario on_the_way|almost_there|arrived|morning_planning]
import { ACCESS_CODE, SCENARIOS, buildSnapshot, publishSnapshot } from "./lib.mjs";

const flag = process.argv.indexOf("--scenario");
const scenario = flag > -1 ? process.argv[flag + 1] : "on_the_way";
if (!SCENARIOS.includes(scenario)) {
  console.error(`Unknown scenario "${scenario}". Choose one of: ${SCENARIOS.join(", ")}`);
  process.exit(1);
}
const port = Number(process.env.PORT) || 8788;
process.env.PORT = String(port);
process.env.STOPTIME_DEMO = "1";
await import("../dev.mjs");
const base = `http://127.0.0.1:${port}`;

async function refresh() {
  await publishSnapshot(base, await buildSnapshot(new Date(), scenario));
}
await refresh();
console.log(`Stop Time demo (${scenario}, synthetic data, no account needed)`);
console.log(`  Open:        ${base}`);
console.log(`  Access code: ${ACCESS_CODE}`);
console.log("  Refreshes every 30 seconds. Press Ctrl+C to stop.");
setInterval(() => refresh().catch(error => console.error(error.message)), 30_000);
