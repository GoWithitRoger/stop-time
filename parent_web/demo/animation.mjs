// Regenerates docs/media/demo.gif and docs/media/demo-dark.gif: the family page on a
// phone-sized screen, stepping one made-up afternoon trip from "on the way" to "almost there"
// to "arrived" in both light and dark themes.
// Usage: npm run demo:gif      (needs Chromium from `npx playwright install chromium` and ffmpeg)
// All data is synthetic: it comes from demo_snapshot.py through the real snapshot producer.
import { chromium } from "@playwright/test";
import { execFile } from "node:child_process";
import { copyFile, mkdir, mkdtemp, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { ACCESS_CODE, buildSnapshot, publishSnapshot } from "./lib.mjs";

const run = promisify(execFile);
const ffmpeg = process.env.FFMPEG || "ffmpeg";
const WIDTH = 600; // output width in pixels (Retina 2x at width="300" in README)
const MAX_BYTES = 3 * 1024 * 1024;

// The estimate for this trip drifts from 3:52 to 3:53 PM as the bus moves.
// `ahead` is the minutes until the estimated arrival; `hold` is seconds on screen.
const arrivalBase = Date.parse("2026-11-03T22:52:00Z"); // 15:52 America/Denver
const stages = [
  { scenario: "on_the_way", arrival: 0, ahead: 14, index: 3, hold: 1.4 },
  { scenario: "on_the_way", arrival: 0, ahead: 11, index: 7, hold: 1.2 },
  { scenario: "on_the_way", arrival: 1, ahead: 8, index: 11, hold: 1.2 },
  { scenario: "on_the_way", arrival: 1, ahead: 5, index: 15, hold: 1.2 },
  { scenario: "almost_there", arrival: 1, ahead: 2, hold: 1.8 },
  { scenario: "arrived", arrival: 1, ahead: 0, hold: 3.0 },
];
const variants = [
  { scheme: "light", file: "demo.gif" },
  { scheme: "dark", file: "demo-dark.gif" },
];

const mediaDir = fileURLToPath(new URL("../../docs/media/", import.meta.url));
await mkdir(mediaDir, { recursive: true });
const work = await mkdtemp(join(tmpdir(), "stoptime-gif-"));

let clock = arrivalBase;
Date.now = () => clock;
const port = 8793;
process.env.PORT = String(port);
process.env.STOPTIME_DEMO = "1";
const { server } = await import("../dev.mjs");
const base = `http://127.0.0.1:${port}`;

const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE || undefined;
const browser = await chromium.launch(executablePath ? { executablePath } : {});
try {
  // Build deterministic snapshots once so light and dark GIFs show identical trips.
  const snapshots = [];
  for (const stage of stages) {
    const arrival = arrivalBase + stage.arrival * 60_000;
    const now = new Date(arrival - stage.ahead * 60_000);
    snapshots.push({ stage, now, data: await buildSnapshot(now, stage.scenario, stage.ahead, stage.index) });
  }
  const FPS = 10;
  for (const variant of variants) {
    const subwork = join(work, variant.scheme);
    await mkdir(subwork, { recursive: true });
    const context = await browser.newContext({
      viewport: { width: 375, height: 500 }, deviceScaleFactor: 2,
      colorScheme: variant.scheme, timezoneId: "America/Denver", locale: "en-US", baseURL: base,
    });
    const page = await context.newPage();
    let sequence = 0;
    for (const [i, { stage, now, data }] of snapshots.entries()) {
      clock = now.getTime();
      await publishSnapshot(base, data);
      await page.clock.setFixedTime(now);
      if (i === 0) {
        await page.goto("/");
        await page.locator("#access-code").fill(ACCESS_CODE);
        await page.getByRole("button", { name: "Continue", exact: true }).click();
      } else {
        await page.reload();
      }
      await page.locator("#arrival-view").waitFor({ state: "visible" });
      await page.locator("#estimate-heading").waitFor({ state: "visible" });
      await page.waitForTimeout(500);
      const frame = join(subwork, `frame-${i}.png`);
      await page.screenshot({ path: frame });
      // Hold the frame by repeating it, so every output frame is a real picture of the page.
      for (let copy = 0; copy < Math.round(stage.hold * FPS); copy += 1) {
        await copyFile(frame, join(subwork, `seq-${String(sequence++).padStart(4, "0")}.png`));
      }
      console.log(`Captured ${variant.scheme} frame ${i + 1}/${stages.length} (${stage.scenario}, ${stage.ahead} min)`);
    }
    await context.close();
    const outFile = join(mediaDir, variant.file);
    const filter = `scale=${WIDTH}:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=96:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle`;
    await run(ffmpeg, ["-y", "-v", "error", "-framerate", String(FPS), "-i", join(subwork, "seq-%04d.png"), "-vf", filter, "-loop", "0", outFile]);
    const { size } = await stat(outFile);
    console.log(`Wrote docs/media/${variant.file} (${(size / 1024).toFixed(0)} KiB, ${WIDTH}px wide)`);
    if (size > MAX_BYTES) throw new Error(`${variant.file} is over the 3 MB limit`);
  }
} finally {
  await browser.close();
  server.close();
  await rm(work, { recursive: true, force: true });
}
