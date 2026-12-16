// Regenerates the synthetic demo screenshots (375x560) with a fixed clock.
// Usage: npm run demo:screenshots
import { chromium } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { ACCESS_CODE, buildSnapshot, publishSnapshot } from "./lib.mjs";

const afternoon = new Date("2026-11-03T22:40:00Z"); // 15:40 America/Denver
const morning = new Date("2026-11-03T13:40:00Z"); // 06:40 America/Denver
const shots = [
  { name: "on-the-way", scenario: "on_the_way", now: afternoon, scheme: "light" },
  { name: "almost-there", scenario: "almost_there", now: afternoon, scheme: "light" },
  { name: "arrived", scenario: "arrived", now: afternoon, scheme: "light" },
  { name: "morning-planning", scenario: "morning_planning", now: morning, scheme: "light" },
  { name: "on-the-way-dark", scenario: "on_the_way", now: afternoon, scheme: "dark" },
];
const outDir = fileURLToPath(new URL("./screenshots/", import.meta.url));
await mkdir(outDir, { recursive: true });

let clock = afternoon.getTime();
Date.now = () => clock;
const port = 8792;
process.env.PORT = String(port);
process.env.STOPTIME_DEMO = "1";
const { server } = await import("../dev.mjs");
const base = `http://127.0.0.1:${port}`;

const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE || undefined;
const browser = await chromium.launch(executablePath ? { executablePath } : {});
try {
  for (const shot of shots) {
    clock = shot.now.getTime();
    await publishSnapshot(base, await buildSnapshot(shot.now, shot.scenario));
    const context = await browser.newContext({
      viewport: { width: 375, height: 560 }, deviceScaleFactor: 2,
      colorScheme: shot.scheme, timezoneId: "America/Denver", locale: "en-US", baseURL: base,
    });
    const page = await context.newPage();
    await page.clock.setFixedTime(shot.now);
    await page.goto("/");
    await page.locator("#access-code").fill(ACCESS_CODE);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#arrival-view").waitFor({ state: "visible" });
    await page.locator("#estimate-heading").waitFor({ state: "visible" });
    await page.waitForTimeout(400);
    await page.screenshot({ path: `${outDir}${shot.name}.png` });
    console.log(`Wrote demo/screenshots/${shot.name}.png`);
    await context.close();
  }
} finally {
  await browser.close();
  server.close();
}
