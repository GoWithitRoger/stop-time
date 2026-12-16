// Shared helpers for the demo runner and the screenshot script.
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";

export const ACCESS_CODE = "synthetic-access-code";
export const PUBLISH_SECRET = "synthetic-publisher-secret-long-value-for-local-development";
export const SCENARIOS = ["on_the_way", "almost_there", "arrived", "morning_planning"];
const script = fileURLToPath(new URL("./demo_snapshot.py", import.meta.url));
const run = promisify(execFile);

export async function buildSnapshot(now, scenario, minutes, pathIndex) {
  const extra = minutes === undefined ? [] : [String(minutes), ...(pathIndex === undefined ? [] : [String(pathIndex)])];
  const { stdout } = await run("python3", [script, now.toISOString(), scenario, ...extra], { maxBuffer: 1 << 20 });
  return JSON.parse(stdout);
}

export async function publishSnapshot(baseUrl, snapshot) {
  const response = await fetch(`${baseUrl}/api/publish`, {
    method: "POST",
    headers: { Authorization: `Bearer ${PUBLISH_SECRET}`, "Content-Type": "application/json" },
    body: JSON.stringify(snapshot),
  });
  if (response.status !== 204) throw new Error(`Publish rejected with HTTP ${response.status}`);
}
